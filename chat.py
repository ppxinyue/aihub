#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""aihub chat — 多 agent 工作群。

一个只做「消息转发」的中心：在群里 @agent，消息被转发到该 agent 自己的
无界面会话（claude -p / codex app-server / dsh headless / agy -p），输出再转发回群里。
会话保存在各 agent 自己的会话库中，可以回到原 app 里继续。
只用 Python 标准库；数据与 aihub 共用代码目录下的 data/hub.db。
"""
import argparse
import hashlib
import json
import mimetypes
import os
import queue
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import uuid
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import onboard  # noqa: E402  安装与接入（同目录）

HOME = os.path.expanduser("~")
BASE = os.path.dirname(os.path.realpath(__file__))
DATA_DIR = os.path.join(BASE, "data")
DB_PATH = os.environ.get("AIHUB_DB") or os.path.join(DATA_DIR, "hub.db")
RUN_DIR = os.path.join(DATA_DIR, "run")
GROUPS_DIR = os.path.join(HOME, "Documents", "aihub-groups")
DSH_BIN = "/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh"
CODEX_APP_BIN = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
UPLOAD_DIR = ".aihub-uploads"  # 群里上传的图片/文件存到「群工作目录/这个子目录」，这样沙箱里的 agent 也读得到
MAX_UPLOAD = 200 * 1024 * 1024
MAX_ATTACHMENTS = 20
INLINE_IMAGES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                 ".gif": "image/gif", ".webp": "image/webp"}  # 只有这些会在页面里直接显示
WINDOWS = os.name == "nt"
if WINDOWS:  # 各 agent 的命令行在 Windows 上常见的安装位置（npm 全局目录、原生安装器、aihub 自己的命令）
    EXTRA_PATH = [os.path.join(HOME, ".local", "bin"),
                  os.path.join(os.environ.get("APPDATA") or os.path.join(HOME, "AppData", "Roaming"), "npm"),
                  os.path.join(os.environ.get("LOCALAPPDATA") or os.path.join(HOME, "AppData", "Local"), "aihub", "bin")]
else:
    EXTRA_PATH = ["/opt/homebrew/bin", "/usr/local/bin", os.path.join(HOME, ".local", "bin")]
# 子进程单独成组，停止时能连同它启动的子进程一起结束
if WINDOWS:
    NEW_GROUP = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "CREATE_NO_WINDOW", 0)}
else:
    NEW_GROUP = {"start_new_session": True}


def kill_tree(proc):
    """结束一个子进程和它的所有后代。"""
    try:
        if WINDOWS:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        else:
            os.killpg(proc.pid, signal.SIGTERM)
    except (OSError, subprocess.SubprocessError):
        pass

SCHEMA = """
CREATE TABLE IF NOT EXISTS gc_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    cwd TEXT NOT NULL,
    perm TEXT NOT NULL DEFAULT 'standard',
    created_at TEXT NOT NULL,
    pinned_at TEXT
);
CREATE TABLE IF NOT EXISTS gc_members (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    agent TEXT NOT NULL,
    model TEXT,
    session_id TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (group_id, name)
);
CREATE TABLE IF NOT EXISTS gc_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    sender TEXT NOT NULL,
    kind TEXT NOT NULL,
    body TEXT NOT NULL,
    reply_to INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS gc_messages_group ON gc_messages (group_id, id);
CREATE TABLE IF NOT EXISTS gc_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS gc_todo_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    todo_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    text TEXT NOT NULL,
    old_text TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS gc_todos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    done INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class DB:
    def __init__(self, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.lock = threading.RLock()
        self.c = sqlite3.connect(path, check_same_thread=False, timeout=15)
        self.c.row_factory = sqlite3.Row
        self.c.execute("PRAGMA journal_mode=WAL")
        self.c.executescript(SCHEMA)
        cols = [r["name"] for r in self.c.execute("PRAGMA table_info(gc_messages)")]
        if "attachments" not in cols:  # 旧库升级：附件列表（JSON）
            with self.c:
                self.c.execute("ALTER TABLE gc_messages ADD COLUMN attachments TEXT")
        gcols = [r["name"] for r in self.c.execute("PRAGMA table_info(gc_groups)")]
        if "pinned_at" not in gcols:  # 旧库升级：工作群置顶时间
            with self.c:
                self.c.execute("ALTER TABLE gc_groups ADD COLUMN pinned_at TEXT")
        for col in ("archived_at", "hidden_at"):  # 旧库升级：归档 / 隐藏时间
            if col not in gcols:
                with self.c:
                    self.c.execute("ALTER TABLE gc_groups ADD COLUMN %s TEXT" % col)

    def q(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.c.execute(sql, args)]

    def one(self, sql, args=()):
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def x(self, sql, args=()):
        with self.lock, self.c:
            return self.c.execute(sql, args).lastrowid


db = None  # 在 main() 中初始化


# ───────────────────────── 扫描本机 agent ─────────────────────────
def which(name, *fallbacks):
    path = os.environ.get("PATH", "") + os.pathsep + os.pathsep.join(EXTRA_PATH)
    found = shutil.which(name, path=path)
    if found:
        return found
    for f in fallbacks:
        if os.path.isfile(f) and os.access(f, os.X_OK):
            return f
    return None


def read_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return ""


def read_json(path):
    try:
        return json.loads(read_text(path) or "null")
    except ValueError:
        return None


def uniq_models(ids):
    seen, out = set(), []
    for i in ids:
        if i and i not in seen:
            seen.add(i)
            out.append({"id": i, "name": i.split("/")[-1]})
    return out


def scan_claude():
    binary = which("claude", os.path.join(HOME, ".claude", "local", "claude"))
    if not binary:
        return None
    s = read_json(os.path.join(HOME, ".claude", "settings.json")) or {}
    env = s.get("env") or {}
    default = env.get("ANTHROPIC_MODEL") or s.get("model")
    ids = [default, env.get("ANTHROPIC_CUSTOM_MODEL_OPTION"), env.get("ANTHROPIC_SMALL_FAST_MODEL"),
           env.get("ANTHROPIC_DEFAULT_OPUS_MODEL"), env.get("ANTHROPIC_DEFAULT_SONNET_MODEL"),
           env.get("ANTHROPIC_DEFAULT_HAIKU_MODEL"), "opus", "sonnet", "haiku"]
    return {"id": "claude", "label": "Claude Code", "bin": binary, "default": default,
            "models": uniq_models(ids), "free_model": True}


def scan_codex():
    binary = which("codex", CODEX_APP_BIN)
    if not binary:
        return None
    home = os.environ.get("CODEX_HOME") or os.path.join(HOME, ".codex")
    cfg = read_text(os.path.join(home, "config.toml"))
    top = cfg.split("\n[", 1)[0]  # 只看顶层键
    m = re.search(r'(?m)^model\s*=\s*"([^"]+)"', top)
    default = m.group(1) if m else None
    listed, rest = [], []
    m = re.search(r'(?m)^model_catalog_json\s*=\s*"([^"]+)"', top)
    files = [os.path.join(home, m.group(1))] if m else []
    files.append(os.path.join(home, "models_cache.json"))
    for f in files:
        d = read_json(f)
        for item in (d or {}).get("models") or [] if isinstance(d, dict) else []:
            if isinstance(item, dict) and item.get("slug"):
                (listed if item.get("visibility") == "list" else rest).append(item["slug"])
        if listed or rest:
            break
    return {"id": "codex", "label": "Codex (ChatGPT)", "bin": binary, "default": default,
            "models": uniq_models([default] + listed + rest), "free_model": True}


def scan_dsh():
    binary = DSH_BIN if os.path.isfile(DSH_BIN) else which("dsh")
    if not binary:
        return None
    home = os.environ.get("DSH_HOME") or os.path.join(HOME, ".dsh")
    text = read_text(os.path.join(home, "profiles", "headless", "cordis.patch.yml"))
    models, pi, provider, prov_ind = [], None, None, None
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        ind = len(line) - len(line.lstrip())
        if s == "providers:":
            pi, provider, prov_ind = ind, None, None
            continue
        if pi is None:
            continue
        if ind <= pi:
            pi = None
        elif s.endswith(":") and not s.startswith("-") and (prov_ind is None or ind == prov_ind):
            provider, prov_ind = s[:-1].strip("\"'"), ind
        elif provider:
            m = re.match(r"-\s+id:\s*(\S+)", s)
            if m:
                mid = m.group(1).strip("\"'")
                models.append({"id": mid, "name": mid.split("/")[-1], "provider": provider})
    default = None
    for prof in ("headless", "desktop"):
        t = read_text(os.path.join(home, "profiles", prof, "cordis.patch.yml"))
        m = re.search(r"- id: agent-default-model\b[\s\S]{0,300}?\n\s+model:\s*(\S+)", t)
        if m:
            default = m.group(1).strip("\"'")
            break
    return {"id": "dsh", "label": "DeepSeek Harness", "bin": binary, "default": default,
            "models": models, "free_model": False}


def scan_agy():
    """Google Antigravity 的命令行 agy（与桌面端共用登录和 ~/.gemini/config 下的 MCP、规则配置）。"""
    binary = which("agy", os.path.join(HOME, ".local", "bin", "agy"))
    if not binary:
        return None
    s = read_json(os.path.join(HOME, ".gemini", "antigravity-cli", "settings.json"))
    default = (s.get("model") if isinstance(s, dict) else None) or None
    models = []
    try:  # `agy models` 每行：<模型 id>\t<显示名>；需要已登录，失败就留空（仍可用 @agy:模型id 指定）
        r = subprocess.run([binary, "models"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=20, env=child_env())
        for line in r.stdout.decode("utf-8", "replace").splitlines():
            mid, _, label = line.partition("\t")
            if label.strip() and re.match(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$", mid.strip()):
                models.append({"id": mid.strip(), "name": label.strip()})
    except (OSError, subprocess.SubprocessError):
        pass
    return {"id": "agy", "label": "Antigravity", "bin": binary, "default": default,
            "models": models, "free_model": True}


ALIASES = {"gpt": "codex", "chatgpt": "codex", "openai": "codex",
           "deepseek": "dsh", "ds": "dsh", "cc": "claude",
           "antigravity": "agy", "gemini": "agy", "google": "agy"}
_agents = {}
_agents_lock = threading.Lock()


def scan_agents():
    found = {}
    for fn in (scan_claude, scan_codex, scan_dsh, scan_agy):
        try:
            a = fn()
        except Exception as e:  # 单个扫描失败不影响其他
            sys.stderr.write("scan error in %s: %s\n" % (fn.__name__, e))
            a = None
        if a:
            a["aliases"] = [k for k, v in ALIASES.items() if v == a["id"]]
            found[a["id"]] = a
    with _agents_lock:
        _agents.clear()
        _agents.update(found)
    return found


def get_agents():
    with _agents_lock:
        return dict(_agents)


def resolve_model(agent, token):
    t = token.lower()
    for m in agent["models"]:
        if m["id"].lower() == t:
            return m["id"]
    for m in agent["models"]:
        if m["id"].split("/")[-1].lower() == t:
            return m["id"]
    return None


# ───────────────────────── 事件广播（SSE）─────────────────────────
_clients = set()
_clients_lock = threading.Lock()


def broadcast(event):
    data = json.dumps(event, ensure_ascii=False)
    with _clients_lock:
        for q in list(_clients):
            q.put(data)


# ───────────────────────── 成员状态与执行 ─────────────────────────
_status = {}   # member_id -> {"state", "queued", "activity"}
_workers = {}  # member_id -> Worker
_runtime_lock = threading.Lock()


def member_view(m):
    st = _status.get(m["id"]) or {}
    v = dict(m)
    v.update(state=st.get("state", "idle"), queued=st.get("queued", 0), activity=st.get("activity", ""))
    return v


def push_member(member_id):
    m = db.one("SELECT * FROM gc_members WHERE id = ?", (member_id,))
    if m:
        broadcast({"type": "member", "group_id": m["group_id"], "member": member_view(m)})


def msg_view(m):
    """把库里的 attachments（JSON 文本）还原成列表。"""
    if m is not None:
        try:
            atts = json.loads(m.get("attachments") or "[]")
        except ValueError:
            atts = []
        m["attachments"] = atts if isinstance(atts, list) else []
    return m


def post_message(group_id, sender, kind, body, reply_to=None, attachments=None):
    mid = db.x("INSERT INTO gc_messages(group_id, sender, kind, body, reply_to, created_at, attachments) "
               "VALUES(?,?,?,?,?,?,?)",
               (group_id, sender, kind, body, reply_to, now(),
                json.dumps(attachments, ensure_ascii=False) if attachments else None))
    msg = msg_view(db.one("SELECT * FROM gc_messages WHERE id = ?", (mid,)))
    broadcast({"type": "message", "group_id": group_id, "message": msg})
    return msg


def brief(v, n=140):
    if isinstance(v, dict):
        for k in ("command", "file_path", "path", "pattern", "query", "url", "description", "prompt"):
            if isinstance(v.get(k), str) and v[k]:
                v = v[k]
                break
        else:
            v = json.dumps(v, ensure_ascii=False)
    v = " ".join(str(v).split())
    return v if len(v) <= n else v[:n] + "…"


def child_env():
    env = dict(os.environ)
    for k in list(env):  # 避免被当成嵌套在另一个 Claude Code 会话里
        if k == "CLAUDECODE" or k in ("CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT", "CLAUDE_CODE_SESSION_ID"):
            env.pop(k)
    parts = env.get("PATH", "").split(os.pathsep)
    env["PATH"] = os.pathsep.join(parts + [p for p in EXTRA_PATH if p not in parts])
    return env


def dsh_patch_file(agent, model):
    """运行时补丁：启用凭据服务（headless 默认关闭），并可指定模型。不改动用户的 profile。"""
    lines = ["- id: credentials", "  disabled: false"]
    if model:
        provider = next((m.get("provider") for m in agent["models"] if m["id"] == model), None)
        if provider:
            lines += ["- id: agent-default-model", "  config:",
                      "    provider: %s" % json.dumps(provider), "    model: %s" % json.dumps(model)]
    text = "\n".join(lines) + "\n"
    os.makedirs(RUN_DIR, exist_ok=True)
    path = os.path.join(RUN_DIR, "dsh-%s.yml" % hashlib.sha1(text.encode()).hexdigest()[:12])
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    return path


def build_command(agent, member, group, st):
    """返回启动该成员一轮对话的命令行；提示词经 stdin 传入。"""
    kind, full = agent["id"], group["perm"] == "full"
    sid, model = member["session_id"], member["model"]
    if kind == "claude":
        cmd = [agent["bin"], "-p", "--output-format", "stream-json", "--verbose",
               "--permission-mode", "bypassPermissions" if full else "acceptEdits"]
        if not full:  # 标准权限下也放行中转站自己的工具（没人能点审批）
            cmd += ["--allowedTools", "mcp__aihub"]
        if model:
            cmd += ["--model", model]
        if sid:
            cmd += ["--resume", sid]
        else:
            st["new_session_id"] = str(uuid.uuid4())
            cmd += ["--session-id", st["new_session_id"], "-n", "%s · %s" % (group["name"], member["name"])]
        return cmd
    if kind == "codex":
        # 走 app-server 协议而不是 `codex exec`：exec 建的会话来源标记为 exec，ChatGPT 桌面端的列表不显示
        return [agent["bin"], "app-server"]
    if kind == "dsh":
        cmd = [agent["bin"], "headless", "--patch", dsh_patch_file(agent, model), "--json",
               "--permission-mode", "danger-full-access" if full else "workspace-write",
               "--approval-policy", "never"]
        if sid:
            cmd += ["--session-id", sid]
        return cmd + ["-"]
    if kind == "agy":
        # 提示词以一行 NDJSON 从 stdin 传入（见 agy_input）。无界面模式下没人能点审批：
        # 标准权限 = 自动接受工作目录内的改动 + 命令在终端沙箱里直接跑 + 放行 aihub 的 MCP 工具；
        # 完全权限 = 全部放行。
        cmd = [agent["bin"], "--input-format", "stream-json", "--output-format", "stream-json"]
        if full:
            cmd += ["--dangerously-skip-permissions"]
        else:
            cmd += ["--mode", "accept-edits", "--sandbox",
                    "--settings", json.dumps({"toolPermission": "proceed-in-sandbox",
                                              "permissions": {"allow": ["mcp(aihub/*)"]}})]
        if model:
            cmd += ["--model", model]
        if sid:
            cmd += ["--conversation", sid]
        return cmd
    raise RuntimeError("不支持的 agent 类型：%s" % kind)


def agy_input(prompt):
    return json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"


SOUND_HOOK = os.path.join(BASE, "hooks", "ai-sound.sh")


def play_sound(kind, agent_id):
    """状态音效。Claude Code / Codex 有自己的 hook；这里只补它们没有的事件：
    DeepSeek Harness 和 Antigravity 没有配 hook（完成、出错都在这里响），Codex 没有出错事件。"""
    wanted = {"dsh": ("done", "error"), "agy": ("done", "error"), "codex": ("error",)}.get(agent_id, ())
    if kind not in wanted or os.environ.get("AI_SOUND") == "off" or os.path.exists(os.path.join(BASE, "hooks", "mute")):
        return
    try:
        if WINDOWS:  # 用系统提示音
            import winsound
            winsound.PlaySound("SystemHand" if kind == "error" else "SystemAsterisk",
                               winsound.SND_ALIAS | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
        elif sys.platform == "darwin" and os.path.isfile(SOUND_HOOK):
            subprocess.Popen(["/bin/bash", SOUND_HOOK, kind, agent_id], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception:
        pass


def handle_event(kind, ev, st, act):
    """把各 agent 的事件流归一成：session_id / texts / final / error / 进度提示。"""
    t = ev.get("type")
    if kind == "claude":
        if t == "system" and ev.get("subtype") == "init":
            st["session_id"] = ev.get("session_id")
        elif t == "assistant":
            for b in (ev.get("message") or {}).get("content") or []:
                if b.get("type") == "text" and (b.get("text") or "").strip():
                    st["texts"].append(b["text"])
                    act(brief(b["text"]))
                elif b.get("type") == "tool_use":
                    act("🔧 %s  %s" % (b.get("name"), brief(b.get("input") or {})))
                elif b.get("type") == "thinking":
                    act("思考中…")
        elif t == "result":
            st["final"] = ev.get("result") or ""
            if ev.get("is_error"):
                st["error"] = ev.get("result") or ev.get("subtype") or "执行出错"
    elif kind == "codex":  # app-server 的通知：{"method": ..., "params": ...}
        method, p = ev.get("method"), ev.get("params") or {}
        if method in ("item/started", "item/completed"):
            it = p.get("item") or {}
            it_type = it.get("type")
            if it_type == "agentMessage":
                if method == "item/completed" and (it.get("text") or "").strip():
                    st["texts"].append(it["text"])
                    st["final"] = it["text"]
                    act(brief(it["text"]))
            elif it_type == "reasoning":
                act("思考中…")
            elif it_type == "commandExecution":
                act("🔧 %s" % brief(it.get("command") or ""))
            elif it_type in ("mcpToolCall", "dynamicToolCall", "collabAgentToolCall"):
                act("🔧 %s" % brief(" ".join(x for x in (it.get("server"), it.get("tool")) if x)))
            elif it_type == "webSearch":
                act("🔧 搜索 %s" % brief(it.get("query") or ""))
            elif it_type == "fileChange":
                act("🔧 修改文件")
        elif method == "error" and not p.get("willRetry"):
            st["error"] = (p.get("error") or {}).get("message") or "执行出错"
        elif method == "turn/completed":
            turn = p.get("turn") or {}
            st["done"] = True
            if turn.get("status") == "failed":
                st["error"] = (turn.get("error") or {}).get("message") or st["error"] or "执行失败"
    elif kind == "dsh":
        if t == "session":
            st["session_id"] = ev.get("sessionId")
        elif t == "text" and (ev.get("text") or "").strip():
            st["texts"].append(ev["text"])
            act(brief(ev["text"]))
        elif t == "thinking":
            act("思考中…")
        elif t == "tool_call":
            act("🔧 %s  %s" % (ev.get("tool"), brief(ev.get("input") or {})))
        elif t == "final":
            st["final"] = ev.get("text") or ""
            reason = ev.get("reason") or {}
            if reason.get("kind") == "error":
                st["error"] = (reason.get("error") or {}).get("message") or "执行出错"
            elif reason.get("kind") not in (None, "completed"):
                st["error"] = "未正常结束：%s" % reason.get("kind")
    elif kind == "agy":  # agy --output-format stream-json：init → step_update… → result
        ev_name = ev.get("event")
        if ev_name == "init":
            st["session_id"] = ev.get("conversation_id")
        elif ev_name == "step_update":
            su = ev.get("step_update") or {}
            step = su.get("step_type")
            if step == "agent_response":
                delta = su.get("text_delta") or ""
                if delta:  # 文字是增量；按 step_index 攒成整段
                    if st.get("agy_step") != su.get("step_index") or not st["texts"]:
                        st["agy_step"] = su.get("step_index")
                        st["texts"].append("")
                    st["texts"][-1] += delta
                    act(brief(st["texts"][-1]))
                elif su.get("state") == "ACTIVE":
                    act("思考中…")
            elif step == "tool" and su.get("state") == "ACTIVE":
                info = su.get("tool_info") or {}
                params = info.get("parameters") or {}
                arg = next((v for v in params.values() if isinstance(v, str) and v), "") if isinstance(params, dict) else ""
                act("🔧 %s  %s" % (su.get("tool_name") or info.get("name"), brief(arg)))
        elif ev_name == "result":
            res = ev.get("result") or {}
            st["session_id"] = st["session_id"] or res.get("conversation_id") or None
            st["final"] = res.get("response") or ""
            denied = "、".join(d.get("display_name") or d.get("action") or "?"
                              for d in res.get("denied_actions") or [] if isinstance(d, dict))
            if res.get("status") != "SUCCESS":
                st["error"] = res.get("error") or "未正常结束：%s" % res.get("status")
            elif denied and not st["final"].strip():
                st["error"] = ("需要「%s」权限的操作在无界面模式下没人能批准，被自动拒绝，这一轮提前结束了。"
                               "可以把群权限改为「完全」后重试。" % denied)


class Worker(threading.Thread):
    """每个成员（= 一个原生会话）一个串行队列。"""

    def __init__(self, member_id):
        super().__init__(daemon=True)
        self.member_id = member_id
        self.jobs = queue.Queue()
        self.proc = None
        self.stopped = False

    def status(self, **kw):
        st = _status.setdefault(self.member_id, {"state": "idle", "queued": 0, "activity": ""})
        st.update(kw)
        st["queued"] = self.jobs.qsize()
        push_member(self.member_id)

    def submit(self, prompt, trigger_id):
        self.jobs.put((prompt, trigger_id))
        cur = (_status.get(self.member_id) or {}).get("state", "idle")
        self.status(state="running" if cur == "running" else "queued")

    def stop(self):
        self.stopped = True
        while True:  # 清空排队
            try:
                self.jobs.get_nowait()
            except queue.Empty:
                break
        p = self.proc
        if p and p.poll() is None:
            kill_tree(p)

    def run(self):
        while True:
            prompt, trigger_id = self.jobs.get()
            self.stopped = False
            self.status(state="running", activity="启动中…")
            try:
                self.run_one(prompt, trigger_id)
            except Exception as e:
                m = db.one("SELECT * FROM gc_members WHERE id = ?", (self.member_id,))
                if m:
                    post_message(m["group_id"], "system", "system", "%s 运行失败：%s" % (m["name"], e), trigger_id)
            self.proc = None
            self.status(state="queued" if self.jobs.qsize() else "idle", activity="")

    def run_one(self, prompt, trigger_id):
        member = db.one("SELECT * FROM gc_members WHERE id = ?", (self.member_id,))
        group = member and db.one("SELECT * FROM gc_groups WHERE id = ?", (member["group_id"],))
        if not group:
            return  # 群已被删除
        agent = get_agents().get(member["agent"])
        if not agent:
            raise RuntimeError("本机找不到 %s，请重新扫描" % member["agent"])
        os.makedirs(group["cwd"], exist_ok=True)
        st = {"texts": [], "final": None, "error": None, "session_id": None}
        cmd = build_command(agent, member, group, st)

        def act(text):
            self.status(activity=text)

        with tempfile.TemporaryFile() as errf:
            self.proc = subprocess.Popen(cmd, cwd=group["cwd"], env=child_env(), stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, stderr=errf, **NEW_GROUP)
            def save_session():
                if st["session_id"] and not member["session_id"]:
                    member["session_id"] = st["session_id"]
                    db.x("UPDATE gc_members SET session_id = ? WHERE id = ?", (st["session_id"], self.member_id))
                    push_member(self.member_id)

            if agent["id"] == "codex":
                try:
                    drive_codex(self.proc, member, group, prompt, st, act, save_session)
                except (OSError, EOFError) as e:
                    if not self.stopped:
                        st["error"] = st["error"] or "与 Codex app-server 的连接中断：%s" % e
                except RuntimeError as e:
                    st["error"] = str(e)
                finally:
                    try:
                        self.proc.stdin.close()
                    except OSError:
                        pass
                try:
                    rc = self.proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    kill_tree(self.proc)
                    rc = self.proc.wait()
                if st.get("done") and not st["error"]:
                    rc = 0
            else:
                try:
                    data = agy_input(prompt) if agent["id"] == "agy" else prompt
                    self.proc.stdin.write(data.encode("utf-8"))
                    self.proc.stdin.close()
                except OSError:
                    pass
                for raw in self.proc.stdout:
                    try:
                        ev = json.loads(raw.decode("utf-8", "replace"))
                    except ValueError:
                        continue
                    if isinstance(ev, dict):
                        handle_event(agent["id"], ev, st, act)
                        save_session()
                rc = self.proc.wait()
            errf.seek(0)
            stderr = errf.read().decode("utf-8", "replace").strip()

        gid, name = group["id"], member["name"]
        if self.stopped:
            post_message(gid, "system", "system", "已停止 %s" % name, trigger_id)
            return
        text = (st["final"] or "").strip() or "\n\n".join(st["texts"]).strip()
        if st["error"] or (rc != 0 and not text):
            detail = st["error"] or stderr[-1500:] or "进程退出码 %s" % rc
            post_message(gid, "system", "system", "%s 出错：%s" % (name, detail), trigger_id)
            play_sound("error", agent["id"])
            if not text or text == (st["error"] or "").strip():
                return
        else:
            play_sound("done", agent["id"])
        post_message(gid, name, "agent", text or "（没有文字输出）", trigger_id)


def drive_codex(proc, member, group, prompt, st, act, save_session):
    """用 app-server 的 JSON-RPC（每行一个 JSON）建/续会话并跑一轮，直到 turn/completed。"""
    counter = [0]

    def send(method, params=None, rid=None):
        msg = {"method": method}
        if params is not None:
            msg["params"] = params
        if rid is not None:
            msg["id"] = rid
        proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
        proc.stdin.flush()

    def pump(until_id=None):
        """处理服务端消息；等到指定请求的响应就返回其 result，或一轮结束时返回。"""
        for raw in proc.stdout:
            try:
                d = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            if "method" in d and "id" in d:  # 服务端向我们发起的请求（审批等）：没有人能点，一律拒绝
                if d["method"].endswith("requestApproval"):
                    reply = {"id": d["id"], "result": {"decision": "decline"}}
                else:
                    reply = {"id": d["id"], "error": {"code": -32601, "message": "unsupported in aihub chat"}}
                proc.stdin.write((json.dumps(reply) + "\n").encode("utf-8"))
                proc.stdin.flush()
            elif "method" in d:
                handle_event("codex", d, st, act)
                if st.get("done") and until_id is None:
                    return None
            elif d.get("id") == until_id and until_id is not None:
                if d.get("error"):
                    raise RuntimeError((d["error"] or {}).get("message") or "Codex 拒绝了请求")
                return d.get("result") or {}
        raise EOFError("app-server 提前退出")

    def call(method, params):
        counter[0] += 1
        send(method, params, counter[0])
        return pump(counter[0])

    call("initialize", {"clientInfo": {"name": "aihub_chat", "title": "aihub 工作群", "version": "1.0.0"}})
    send("initialized")
    opts = {"cwd": group["cwd"], "approvalPolicy": "never",
            "sandbox": "danger-full-access" if group["perm"] == "full" else "workspace-write"}
    if member["model"]:
        opts["model"] = member["model"]
    if member["session_id"]:
        opts.update(threadId=member["session_id"], excludeTurns=True)
        thread = call("thread/resume", opts)
    else:
        opts["threadSource"] = "user"
        thread = call("thread/start", opts)
        st["session_id"] = (thread.get("thread") or {}).get("id")
        save_session()
        if not member["session_id"]:
            raise RuntimeError("Codex 没有返回会话 ID")
        try:  # 给会话起个名字，方便在 ChatGPT 桌面端里找到
            call("thread/name/set", {"threadId": member["session_id"], "name": "%s · %s" % (group["name"], member["name"])})
        except RuntimeError:
            pass
    call("turn/start", {"threadId": member["session_id"], "input": [{"type": "text", "text": prompt}]})
    if not st.get("done"):
        pump()



def get_worker(member_id):
    with _runtime_lock:
        w = _workers.get(member_id)
        if not w:
            w = _workers[member_id] = Worker(member_id)
            w.start()
        return w


# ───────────────────────── 群聊逻辑：@ 解析与转发 ─────────────────────────
MENTION_RE = re.compile(r"(?<![A-Za-z0-9_@.])@([A-Za-z0-9_\-]+)(?::([^\s，。、；;,]+))?")
MODEL_TOKEN_RE = re.compile(r"[ \t]+([^\s，。、；;,@]+)")


def create_member(group_id, agent_id, model):
    rows = db.q("SELECT name FROM gc_members WHERE group_id = ? AND agent = ?", (group_id, agent_id))
    nums = [int(r["name"].rsplit("-", 1)[-1]) for r in rows if r["name"].rsplit("-", 1)[-1].isdigit()]
    name = "%s-%d" % (agent_id, max(nums or [0]) + 1)
    mid = db.x("INSERT INTO gc_members(group_id, name, agent, model, created_at) VALUES(?,?,?,?,?)",
               (group_id, name, agent_id, model, now()))
    push_member(mid)
    return db.one("SELECT * FROM gc_members WHERE id = ?", (mid,))


NAME_RE = re.compile(r"^[A-Za-z0-9_\-]{1,32}$")


def rename_member(member_id, new_name):
    """改群成员的名字。名字要能被 @ 提及（字母、数字、_、-），群内不能重名；
    成员工作中不能改（否则它这一轮的回复会落在旧名字下）。历史消息的发送者一并改掉。"""
    m = db.one("SELECT * FROM gc_members WHERE id = ?", (member_id,))
    if not m:
        raise ValueError("成员不存在")
    new = str(new_name or "").strip().lstrip("@").lower()
    if not NAME_RE.match(new):
        raise ValueError("名字只能用字母、数字、下划线和短横线，1～32 个字符")
    old = m["name"]
    if new == old:
        return member_view(m)
    if (_status.get(member_id) or {}).get("state", "idle") != "idle":
        raise ValueError("%s 正在工作，等它空闲了再改名" % old)
    if db.one("SELECT id FROM gc_members WHERE group_id = ? AND name = ?", (m["group_id"], new)):
        raise ValueError("群里已经有叫 %s 的成员了" % new)
    db.x("UPDATE gc_members SET name = ? WHERE id = ?", (new, member_id))
    db.x("UPDATE gc_messages SET sender = ? WHERE group_id = ? AND sender = ? AND kind NOT IN ('user', 'system')",
         (new, m["group_id"], old))
    post_message(m["group_id"], "system", "system", "%s 已改名为 %s" % (old, new))
    mem = db.one("SELECT * FROM gc_members WHERE id = ?", (member_id,))
    broadcast({"type": "member_renamed", "group_id": m["group_id"], "old": old, "member": member_view(mem)})
    return member_view(mem)


def parse_mentions(group_id, body):
    """@已有成员名 → 该成员的会话；@agent类型[ 模型] → 新建一个成员（新会话）。
    返回（把 @ 改写成成员名后的正文, 目标成员列表, 提示列表）。"""
    agents = get_agents()
    members = {m["name"]: m for m in db.q("SELECT * FROM gc_members WHERE group_id = ?", (group_id,))}
    out, pos, targets, notes = [], 0, [], []
    for m in MENTION_RE.finditer(body):
        if m.start() < pos:
            continue
        name, explicit, end = m.group(1).lower(), m.group(2), m.end()
        if name in members and not explicit:
            mem = members[name]
        else:
            agent = agents.get(ALIASES.get(name, name))
            if not agent:
                notes.append("没有叫 @%s 的成员或 agent，这个 @ 没有转发" % m.group(1))
                continue
            model = None
            if explicit:
                model = resolve_model(agent, explicit) or (explicit if agent["free_model"] else None)
                if not model:
                    notes.append("%s 没有模型「%s」，改用默认模型" % (agent["label"], explicit))
            else:
                mm = MODEL_TOKEN_RE.match(body, end)
                found = mm and resolve_model(agent, mm.group(1))
                if found:
                    model, end = found, mm.end()
            mem = create_member(group_id, agent["id"], model)
            members[mem["name"]] = mem
        out += [body[pos:m.start()], "@" + mem["name"]]
        pos = end
        if all(t["id"] != mem["id"] for t in targets):
            targets.append(mem)
    out.append(body[pos:])
    return "".join(out), targets, notes


def uploads_dir(group):
    return os.path.join(group["cwd"], UPLOAD_DIR)


def fmt_size(n):
    for unit in ("B", "KB", "MB"):
        if n < 1024 or unit == "MB":
            return ("%d %s" if unit == "B" else "%.1f %s") % (n, unit)
        n /= 1024.0


def attachment_info(group, stored):
    """按存盘文件名取附件信息；文件名不合法或文件不存在返回 None。"""
    if (not isinstance(stored, str) or not stored or stored.startswith(".")
            or stored != os.path.basename(stored) or "\\" in stored):
        return None
    path = os.path.join(uploads_dir(group), stored)
    if not os.path.isfile(path):
        return None
    parts = stored.split("-", 3)  # 日期-时间-随机-原文件名
    name = parts[3] if len(parts) == 4 else stored
    ext = os.path.splitext(name)[1].lower()
    return {"file": stored, "name": name, "size": os.path.getsize(path), "image": ext in INLINE_IMAGES,
            "mime": INLINE_IMAGES.get(ext) or mimetypes.guess_type(name)[0] or "application/octet-stream"}


def save_upload(group, name, stream, length):
    """把上传的内容流式写进群工作目录下的 UPLOAD_DIR，返回附件信息。"""
    name = os.path.basename((name or "").replace("\\", "/"))
    name = re.sub(r"[\x00-\x1f\x7f/\\:]+", "_", name).strip().lstrip(".")[-120:] or "file"
    d = uploads_dir(group)
    os.makedirs(d, exist_ok=True)
    ignore = os.path.join(d, ".gitignore")
    if not os.path.exists(ignore):  # 工作目录是 git 仓库时不让上传的文件混进提交
        with open(ignore, "w", encoding="utf-8") as f:
            f.write("*\n")
    stored = "%s-%s-%s" % (datetime.now().strftime("%Y%m%d-%H%M%S"), uuid.uuid4().hex[:4], name)
    tmp, left = os.path.join(d, "." + stored + ".part"), length
    try:
        with open(tmp, "wb") as f:
            while left > 0:
                chunk = stream.read(min(left, 1 << 20))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)
        if left:
            raise ValueError("上传中断，文件不完整")
        os.replace(tmp, os.path.join(d, stored))
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return attachment_info(group, stored)


def attachment_lines(group, atts):
    return "\n".join("- %s（%s，%s）：%s" % (a["name"], a["mime"], fmt_size(a["size"]),
                                           os.path.join(uploads_dir(group), a["file"])) for a in atts)


def quote_lines(text, limit=20000):
    if len(text) > limit:
        text = text[:limit] + "\n…（过长，已截断）"
    return "\n".join("> " + line for line in text.splitlines())


def build_prompt(group, member, msg, quoted, all_members):
    parts = []
    if not member["session_id"]:
        others = [m["name"] for m in all_members if m["id"] != member["id"]]
        parts.append(
            "你被拉进了一个多 agent 工作群「%s」，你在群里的名字是 %s。"
            "用户会在群里 @%s 给你派活，或者回复你的消息继续对话。"
            "你这一轮的最终回复会被原样转发回群里，群里看不到你的中间过程，所以最终回复要自包含、说清结果。"
            "工作目录：%s。%s"
            % (group["name"], member["name"], member["name"], group["cwd"],
               "群里的其他成员：%s。" % "、".join(others) if others else ""))
    if quoted:
        if quoted["sender"] == member["name"]:
            excerpt = " ".join(quoted["body"].split())
            parts.append("（%s 在回复你之前的消息 #%d：「%s」）"
                         % (msg["sender"], quoted["id"], excerpt[:200] + ("…" if len(excerpt) > 200 else "")))
        else:
            text = "[%s 引用了 %s 的消息 #%d]\n%s" % (msg["sender"], quoted["sender"], quoted["id"],
                                                 quote_lines(quoted["body"]))
            if quoted.get("attachments"):
                text += "\n被引用消息的附件（本机路径）：\n" + attachment_lines(group, quoted["attachments"])
            parts.append(text)
    text = "[群消息 #%d · 来自 %s · 你是 %s]\n%s" % (msg["id"], msg["sender"], member["name"], msg["body"])
    if msg.get("attachments"):
        text = text.rstrip("\n") + ("\n\n这条消息带了 %d 个附件，已保存在本机，请按路径直接读取（图片就用看图/读文件工具打开）：\n%s"
                                    % (len(msg["attachments"]), attachment_lines(group, msg["attachments"])))
    parts.append(text)
    return "\n\n".join(parts)


def reply_fallback_targets(group_id, quoted):
    """回复消息且正文里没写 @ 时，沿引用链找出对应的已有群成员（旧模型）。"""
    if not quoted:
        return []
    members = {m["name"].lower(): m for m in db.q("SELECT * FROM gc_members WHERE group_id = ?", (group_id,))}
    seen, cur = set(), quoted
    while cur and cur["id"] not in seen:
        seen.add(cur["id"])
        if cur["kind"] == "agent":
            mem = members.get((cur["sender"] or "").lower())
            if mem:
                return [mem]
        elif cur["kind"] == "user":
            found = []
            for m in MENTION_RE.finditer(cur["body"] or ""):
                if m.group(2):  # @agent:model 是新建写法，不是旧模型
                    continue
                mem = members.get(m.group(1).lower())
                if mem and all(t["id"] != mem["id"] for t in found):
                    found.append(mem)
            if found:
                return found
        rid = cur.get("reply_to")
        cur = msg_view(db.one("SELECT * FROM gc_messages WHERE id = ? AND group_id = ?", (rid, group_id))) if rid else None
    return []


def send_user_message(group_id, body, reply_to, attachments=None):
    group = db.one("SELECT * FROM gc_groups WHERE id = ?", (group_id,))
    if not group:
        raise ValueError("群不存在")
    body = (body or "").strip()
    if not isinstance(attachments, list):
        attachments = []
    if len(attachments) > MAX_ATTACHMENTS:
        raise ValueError("一条消息最多带 %d 个附件" % MAX_ATTACHMENTS)
    atts = [attachment_info(group, a) for a in attachments]
    if not all(atts):
        raise ValueError("有附件已不存在，请重新上传")
    if not body and not atts:
        raise ValueError("消息不能为空")
    quoted = msg_view(db.one("SELECT * FROM gc_messages WHERE id = ? AND group_id = ?", (reply_to, group_id))) if reply_to else None
    body, targets, notes = parse_mentions(group_id, body)
    if quoted and not targets:
        # 回复消息且没有 @别人 = 沿用原消息对应的已有成员（旧模型）；@了别人则只转给被 @ 的
        targets = reply_fallback_targets(group_id, quoted)
    msg = post_message(group_id, "user", "user", body, quoted["id"] if quoted else None, atts)
    if not targets and not notes:
        notes.append("这条消息没有 @任何人，也不是回复某个 agent，所以只留在群里、没有转发")
    for n in notes:
        post_message(group_id, "system", "system", n, msg["id"])
    all_members = db.q("SELECT * FROM gc_members WHERE group_id = ?", (group_id,))
    for t in targets:
        get_worker(t["id"]).submit(build_prompt(group, t, msg, quoted, all_members), msg["id"])
    return msg


def create_group(name, cwd, perm):
    name = (name or "").strip()
    if not name:
        raise ValueError("群名不能为空")
    cwd = (cwd or "").strip()
    if cwd:
        cwd = os.path.abspath(os.path.expanduser(cwd))
    else:
        cwd = os.path.join(GROUPS_DIR, re.sub(r'[\\/:*?"<>|\s]+', "-", name).strip("-.") or "group")
    os.makedirs(cwd, exist_ok=True)
    gid = db.x("INSERT INTO gc_groups(name, cwd, perm, created_at) VALUES(?,?,?,?)",
               (name, cwd, "full" if perm == "full" else "standard", now()))
    broadcast({"type": "groups"})
    return db.one("SELECT * FROM gc_groups WHERE id = ?", (gid,))


# ───────────────────────── 待办事项（侧栏，全局一份）─────────────────────────
MAX_TODO_LEN = 2000


def list_todos():
    return db.q("SELECT * FROM gc_todos ORDER BY done, id")


def log_todo(todo_id, action, text, old_text=None, stamp=None):
    """待办历史：add 新建 / edit 修改 / done 完成 / undone 取消完成 / delete 删除。"""
    db.x("INSERT INTO gc_todo_log(todo_id, action, text, old_text, created_at) VALUES(?,?,?,?,?)",
         (todo_id, action, text, old_text, stamp or now()))


def backfill_todo_log():
    """给历史功能上线前就存在的待办补上「新建 / 完成」记录（时间取自待办本身）。"""
    for t in db.q("SELECT * FROM gc_todos WHERE id NOT IN (SELECT todo_id FROM gc_todo_log) ORDER BY id"):
        log_todo(t["id"], "add", t["text"], stamp=t["created_at"])
        if t["done"]:
            log_todo(t["id"], "done", t["text"], stamp=t["updated_at"])


def todo_history(params):
    def one(k, d=""):
        return (params.get(k) or [d])[0].strip()
    where, args = [], []
    for term in one("q").split():
        like = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where.append("(text LIKE ? ESCAPE '\\' OR IFNULL(old_text, '') LIKE ? ESCAPE '\\')")
        args += [like, like]
    if one("action") in ("add", "edit", "done", "undone", "delete"):
        where.append("action = ?")
        args.append(one("action"))
    if one("since"):
        where.append("created_at >= ?")
        args.append(one("since"))
    if one("until"):
        where.append("created_at <= ?")
        args.append(one("until") + " 23:59:59")
    cond = (" WHERE " + " AND ".join(where)) if where else ""
    try:
        limit, offset = max(1, min(200, int(one("limit", "60")))), max(0, int(one("offset", "0")))
    except ValueError:
        limit, offset = 60, 0
    total = db.one("SELECT COUNT(*) AS n FROM gc_todo_log" + cond, args)["n"]
    items = db.q("SELECT * FROM gc_todo_log" + cond + " ORDER BY id DESC LIMIT ? OFFSET ?", args + [limit, offset])
    return {"items": items, "total": total}


def save_todo(todo_id, body):
    """todo_id 为 None 则新建；否则按 body 里给出的 text / done 更新。"""
    text = body.get("text")
    if text is not None:
        text = " ".join(str(text).split())[:MAX_TODO_LEN]
        if not text:
            raise ValueError("待办内容不能为空")
    if todo_id is None:
        if text is None:
            raise ValueError("待办内容不能为空")
        todo_id = db.x("INSERT INTO gc_todos(text, done, created_at, updated_at) VALUES(?,?,?,?)",
                       (text, 1 if body.get("done") else 0, now(), now()))
        log_todo(todo_id, "add", text)
    else:
        old = db.one("SELECT * FROM gc_todos WHERE id = ?", (todo_id,))
        if not old:
            raise ValueError("这条待办已经不存在了")
        if text is not None and text != old["text"]:
            db.x("UPDATE gc_todos SET text = ?, updated_at = ? WHERE id = ?", (text, now(), todo_id))
            log_todo(todo_id, "edit", text, old["text"])
        if "done" in body and bool(body["done"]) != bool(old["done"]):
            db.x("UPDATE gc_todos SET done = ?, updated_at = ? WHERE id = ?", (1 if body["done"] else 0, now(), todo_id))
            log_todo(todo_id, "done" if body["done"] else "undone", text if text is not None else old["text"])
    broadcast({"type": "todos"})
    return db.one("SELECT * FROM gc_todos WHERE id = ?", (todo_id,))


def delete_todo(todo_id):
    old = db.one("SELECT * FROM gc_todos WHERE id = ?", (todo_id,))
    if old:
        log_todo(todo_id, "delete", old["text"])
    db.x("DELETE FROM gc_todos WHERE id = ?", (todo_id,))
    broadcast({"type": "todos"})
    return {"ok": True}


def group_summaries():
    groups = db.q("SELECT * FROM gc_groups ORDER BY (archived_at IS NOT NULL), "
                  "(pinned_at IS NOT NULL) DESC, pinned_at DESC, id DESC")
    members = db.q("SELECT id, group_id, agent FROM gc_members")
    last_rows = db.q(
        "SELECT group_id, MAX(id) AS last_msg_id, "
        "MAX(CASE WHEN kind != 'user' THEN id ELSE 0 END) AS last_other_id "
        "FROM gc_messages GROUP BY group_id"
    )
    last_by_g = {r["group_id"]: r for r in last_rows}
    run_by_g, queue_by_g = {}, {}
    for m in members:
        st = (_status.get(m["id"]) or {}).get("state", "idle")
        if st == "running":
            run_by_g.setdefault(m["group_id"], []).append(m["agent"])
        elif st == "queued":
            queue_by_g[m["group_id"]] = queue_by_g.get(m["group_id"], 0) + 1
    out = []
    for g in groups:
        item = dict(g)
        ra = run_by_g.get(g["id"], [])
        lr = last_by_g.get(g["id"]) or {}
        item.update(
            running=len(ra),
            running_agents=ra,
            queued=queue_by_g.get(g["id"], 0),
            last_msg_id=lr.get("last_msg_id") or 0,
            last_other_id=lr.get("last_other_id") or 0,
        )
        out.append(item)
    return out


def group_detail(gid):
    group = db.one("SELECT * FROM gc_groups WHERE id = ?", (gid,))
    if not group:
        raise ValueError("群不存在")
    members = [member_view(m) for m in db.q("SELECT * FROM gc_members WHERE group_id = ? ORDER BY id", (gid,))]
    messages = [msg_view(m) for m in db.q("SELECT * FROM gc_messages WHERE group_id = ? ORDER BY id", (gid,))]
    return {"group": group, "members": members, "messages": messages}


def update_group(gid, body):
    """改群：名字、权限、置顶、归档、隐藏。归档的群自动取消置顶。"""
    group = db.one("SELECT * FROM gc_groups WHERE id = ?", (gid,))
    if not group:
        raise ValueError("群不存在")
    if body.get("perm") in ("standard", "full"):
        db.x("UPDATE gc_groups SET perm = ? WHERE id = ?", (body["perm"], gid))
    if "name" in body:
        name = " ".join(str(body.get("name") or "").split())[:80]
        if not name:
            raise ValueError("群名不能为空")
        db.x("UPDATE gc_groups SET name = ? WHERE id = ?", (name, gid))
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
    if "pinned" in body:
        db.x("UPDATE gc_groups SET pinned_at = ? WHERE id = ?", (stamp if body["pinned"] else None, gid))
    if "archived" in body:
        if body["archived"]:
            db.x("UPDATE gc_groups SET archived_at = ?, pinned_at = NULL WHERE id = ?", (stamp, gid))
        else:
            db.x("UPDATE gc_groups SET archived_at = NULL WHERE id = ?", (gid,))
    if "hidden" in body:
        db.x("UPDATE gc_groups SET hidden_at = ? WHERE id = ?", (stamp if body["hidden"] else None, gid))
    broadcast({"type": "groups"})
    return db.one("SELECT * FROM gc_groups WHERE id = ?", (gid,)) or {}


# ───────────────────────── 设置（存在库里，多个浏览器共用）─────────────────────────
MAX_SETTINGS_BYTES = 64 * 1024


# ───────────────────────── 本机 agent 连通与检查 ─────────────────────────
HUB_NAMES = onboard.HUB_NAMES
PING_PROMPT = "这是一次连通测试。不要调用任何工具，只回复两个字母：ok"
PING_TIMEOUT = 120
_ping_locks = {}


def run_quiet(cmd, timeout, stdin_text=None, cwd=None):
    """跑一个子进程，返回（退出码, stdout, stderr）；超时返回退出码 None。"""
    try:
        p = subprocess.Popen(cmd, cwd=cwd, env=child_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, **NEW_GROUP)
    except OSError as e:
        return -1, "", str(e)
    try:
        out, err = p.communicate((stdin_text or "").encode("utf-8"), timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(p)
        p.communicate()
        return None, "", "超过 %d 秒没有结束" % timeout
    return p.returncode, out.decode("utf-8", "replace").strip(), err.decode("utf-8", "replace").strip()


def hub_link(agent_id):
    """这个 agent 有没有接到 aihub 中转站（MCP 或命令行）。返回（是否接入, 说明）。"""
    return onboard.hub_link(agent_id)


def link_agent(agent_id):
    """把 aihub 中转站接到这个 agent 上（网页里的「接入」按钮）。"""
    agent = get_agents().get(agent_id)
    if not agent:
        raise ValueError("本机找不到 %s，请先重新扫描" % agent_id)
    try:
        detail = onboard.link(agent_id, agent["bin"])
    except (onboard.SetupError, OSError) as e:
        raise ValueError("%s 接入失败：%s" % (agent["label"], e))
    ok, how = hub_link(agent_id)
    return {"id": agent_id, "hub_ok": ok, "hub_detail": how, "detail": detail}


def is_first_run():
    """新用户：还没建过任何工作群，也没走完（或跳过）首次引导。"""
    if db.one("SELECT key FROM gc_settings WHERE key = 'onboarded'"):
        return False
    return not db.one("SELECT id FROM gc_groups LIMIT 1")


def check_agents():
    """不花模型额度的静态检查：程序在不在、版本、模型、有没有接到中转站。"""
    seen = {r["name"]: r["last_seen"] for r in db.q("SELECT name, last_seen FROM agents")} \
        if db.one("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'agents'") else {}
    out = []
    for a in get_agents().values():
        rc, ver, err = run_quiet([a["bin"], "--version"], 15)
        linked, how = hub_link(a["id"])
        hub_name = HUB_NAMES.get(a["id"], a["id"])
        out.append({
            "id": a["id"], "label": a["label"], "bin": a["bin"],
            "version": (ver.splitlines() or [""])[-1][:80] if rc == 0 else "",
            "version_error": "" if rc == 0 else (err or ver or "退出码 %s" % rc)[-200:],
            "models": len(a["models"]), "default": a["default"] or "",
            "hub_ok": linked, "hub_detail": how, "hub_name": hub_name, "hub_last_seen": seen.get(hub_name, ""),
            "members": db.one("SELECT COUNT(*) AS n FROM gc_members WHERE agent = ?", (a["id"],))["n"],
        })
    return out


def ping_agent(agent_id):
    """真的让 agent 回一句话（会用掉一点模型额度）。在临时目录里跑，不进任何工作群。"""
    agent = get_agents().get(agent_id)
    if not agent:
        raise ValueError("本机找不到 %s，请先重新扫描" % agent_id)
    lock = _ping_locks.setdefault(agent_id, threading.Lock())
    if not lock.acquire(blocking=False):
        raise ValueError("%s 的连通测试还在跑，稍等" % agent["label"])
    cwd = tempfile.mkdtemp(prefix="aihub-ping-")
    try:
        b, stdin_text = agent["bin"], PING_PROMPT
        if agent_id == "claude":
            cmd = [b, "-p", "--output-format", "text", "--no-session-persistence", "--strict-mcp-config", "--tools", ""]
        elif agent_id == "codex":
            cmd = [b, "exec", "--skip-git-repo-check", "--ephemeral", "-s", "read-only", "-"]
        elif agent_id == "dsh":
            cmd = [b, "headless", "--patch", dsh_patch_file(agent, None), "--permission-mode", "workspace-write",
                   "--approval-policy", "never", "-"]
        elif agent_id == "agy":
            cmd, stdin_text = [b, "-p", PING_PROMPT, "--output-format", "text"], None
        else:
            raise ValueError("不支持的 agent 类型：%s" % agent_id)
        t0 = datetime.now()
        rc, out, err = run_quiet(cmd, PING_TIMEOUT, stdin_text, cwd)
        secs = round((datetime.now() - t0).total_seconds(), 1)
        ok = rc == 0 and bool(out)
        reply = (out.splitlines() or [""])[-1][:200]
        error = "" if ok else ((err or out)[-600:] or ("没有任何输出" if rc == 0 else "退出码 %s" % rc))
        return {"id": agent_id, "ok": ok, "seconds": secs, "reply": reply if ok else "", "error": error, "at": now()}
    finally:
        lock.release()
        shutil.rmtree(cwd, ignore_errors=True)


def get_settings():
    out = {}
    for r in db.q("SELECT key, value FROM gc_settings"):
        try:
            out[r["key"]] = json.loads(r["value"])
        except ValueError:
            pass
    return out


def save_settings(body):
    if not isinstance(body, dict):
        raise ValueError("设置格式不对")
    for k, v in body.items():
        key = str(k)[:80]
        data = json.dumps(v, ensure_ascii=False)
        if len(data.encode("utf-8")) > MAX_SETTINGS_BYTES:
            raise ValueError("设置「%s」太大了" % key)
        db.x("INSERT INTO gc_settings(key, value, updated_at) VALUES(?,?,?) "
             "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
             (key, data, now()))
    broadcast({"type": "settings"})
    return get_settings()


# ───────────────────────── 历史记录（跨群检索消息）─────────────────────────
HISTORY_PAGE = 60


def search_history(params):
    """按关键词 / 群 / 类型 / 日期检索所有群的消息，新的在前。"""
    def first(key, default=""):
        return (params.get(key) or [default])[0]

    where, args = [], []
    q = first("q").strip()
    if q:
        where.append("(m.body LIKE ? OR m.sender LIKE ? OR g.name LIKE ?)")
        args += ["%%%s%%" % q] * 3
    gid = first("group")
    if gid.isdigit():
        where.append("m.group_id = ?")
        args.append(int(gid))
    kind = first("kind")
    if kind == "user":
        where.append("m.kind = 'user'")
    elif kind == "agent":
        where.append("m.kind NOT IN ('user', 'system')")
    elif kind == "system":
        where.append("m.kind = 'system'")
    since, until = first("since"), first("until")
    if re.match(r"^\d{4}-\d{2}-\d{2}$", since):
        where.append("m.created_at >= ?")
        args.append(since + " 00:00:00")
    if re.match(r"^\d{4}-\d{2}-\d{2}$", until):
        where.append("m.created_at <= ?")
        args.append(until + " 23:59:59")
    sql_where = ("WHERE " + " AND ".join(where)) if where else ""
    try:
        limit = min(max(int(first("limit", str(HISTORY_PAGE))), 1), 200)
        offset = max(int(first("offset", "0")), 0)
    except ValueError:
        limit, offset = HISTORY_PAGE, 0
    total = db.one("SELECT COUNT(*) AS n FROM gc_messages m JOIN gc_groups g ON g.id = m.group_id %s" % sql_where,
                   tuple(args))["n"]
    rows = db.q(
        "SELECT m.*, g.name AS group_name, g.archived_at AS group_archived "
        "FROM gc_messages m JOIN gc_groups g ON g.id = m.group_id %s "
        "ORDER BY m.id DESC LIMIT ? OFFSET ?" % sql_where, tuple(args) + (limit, offset))
    items = []
    for r in rows:
        v = msg_view(r)
        v["group_id"] = r["group_id"]
        v["group_name"] = r["group_name"]
        v["group_archived"] = bool(r["group_archived"])
        items.append(v)
    return {"items": items, "total": total, "offset": offset, "limit": limit}


# ───────────────────────── HTTP ─────────────────────────
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "aihub-chat"

    def log_message(self, *a):
        pass

    def allowed(self, write):
        # 只接受来自本页面的请求：校验 Host（防 DNS 重绑定），写操作必须带自定义头（防其他网站跨站触发）
        port = self.server.server_address[1]
        if self.headers.get("Host") not in ("127.0.0.1:%d" % port, "localhost:%d" % port):
            return False
        origin = self.headers.get("Origin")
        if origin and origin not in ("http://127.0.0.1:%d" % port, "http://localhost:%d" % port):
            return False
        return not write or self.headers.get("X-AIHub") == "1"

    def send_json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def serve_file(self, gid, stored):
        group = db.one("SELECT * FROM gc_groups WHERE id = ?", (gid,))
        info = group and attachment_info(group, stored)
        if not info:
            return self.send_json({"error": "not found"}, 404)
        self.send_response(200)
        if info["image"]:
            self.send_header("Content-Type", info["mime"])
        else:  # 其余类型一律当下载处理，不让浏览器在本页面的源下渲染上传的 HTML/SVG
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''%s" % quote(info["name"]))
        self.send_header("Content-Length", str(info["size"]))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "private, max-age=86400")
        self.end_headers()
        with open(os.path.join(uploads_dir(group), stored), "rb") as f:
            left = info["size"]  # 只发 Content-Length 声明的字节数
            while left > 0:
                chunk = f.read(min(left, 1 << 20))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)
        if left:
            self.close_connection = True

    def handle_upload(self, gid):
        """POST /api/groups/<id>/upload?name=文件名，请求体就是文件内容。"""
        self.close_connection = True  # 出错时请求体可能没读完，这条连接不再复用
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        group = db.one("SELECT * FROM gc_groups WHERE id = ?", (gid,))
        if not group:
            return self.send_json({"error": "群不存在"}, 404)
        if n <= 0:
            return self.send_json({"error": "文件是空的"}, 400)
        if n > MAX_UPLOAD:
            return self.send_json({"error": "文件太大（上限 %s）" % fmt_size(MAX_UPLOAD)}, 413)
        name = (parse_qs(self.path.partition("?")[2]).get("name") or [""])[0]
        try:
            info = save_upload(group, name, self.rfile, n)
        except ValueError as e:
            return self.send_json({"error": str(e)}, 400)
        except OSError as e:
            return self.send_json({"error": "保存失败：%s" % e}, 500)
        self.close_connection = False
        self.send_json(info)

    def do_GET(self):
        if not self.allowed(False):
            return self.send_json({"error": "forbidden"}, 403)
        path = self.path.split("?", 1)[0]
        try:
            if path == "/":
                with open(os.path.join(BASE, "chat.html"), "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            elif path == "/api/state":
                self.send_json({"agents": list(get_agents().values()),
                                "groups": group_summaries(),
                                "default_dir": GROUPS_DIR,
                                "first_run": is_first_run()})
            elif path == "/api/todos":
                self.send_json({"todos": list_todos()})
            elif path == "/api/todo-history":
                self.send_json(todo_history(parse_qs(self.path.partition("?")[2])))
            elif path == "/api/agents/check":
                self.send_json({"agents": check_agents()})
            elif path == "/api/settings":
                self.send_json({"settings": get_settings()})
            elif path == "/api/history":
                self.send_json(search_history(parse_qs(self.path.partition("?")[2])))
            elif path == "/api/events":
                self.serve_events()
            else:
                m = re.match(r"^/api/groups/(\d+)$", path)
                f = re.match(r"^/api/groups/(\d+)/files/([^/]+)$", path)
                if m:
                    self.send_json(group_detail(int(m.group(1))))
                elif f:
                    self.serve_file(int(f.group(1)), unquote(f.group(2)))
                else:
                    self.send_json({"error": "not found"}, 404)
        except ValueError as e:
            self.send_json({"error": str(e)}, 400)

    def do_POST(self):
        if not self.allowed(True):
            return self.send_json({"error": "forbidden"}, 403)
        path = self.path.split("?", 1)[0]
        m = re.match(r"^/api/groups/(\d+)/upload$", path)
        if m:
            return self.handle_upload(int(m.group(1)))
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}
            if path == "/api/groups":
                return self.send_json(create_group(body.get("name"), body.get("cwd"), body.get("perm")))
            if path == "/api/rescan":
                return self.send_json({"agents": list(scan_agents().values())})
            if path == "/api/todos":
                return self.send_json(save_todo(None, body))
            if path == "/api/settings":
                return self.send_json({"settings": save_settings(body.get("settings", body))})
            m = re.match(r"^/api/agents/([a-z]+)/ping$", path)
            if m:
                return self.send_json(ping_agent(m.group(1)))
            m = re.match(r"^/api/agents/([a-z]+)/link$", path)
            if m:
                return self.send_json(link_agent(m.group(1)))
            m = re.match(r"^/api/todos/(\d+)/(update|delete)$", path)
            if m:
                tid = int(m.group(1))
                return self.send_json(save_todo(tid, body) if m.group(2) == "update" else delete_todo(tid))
            m = re.match(r"^/api/groups/(\d+)/(messages|update|delete)$", path)
            if m:
                gid, action = int(m.group(1)), m.group(2)
                if action == "messages":
                    return self.send_json(send_user_message(gid, body.get("body"), body.get("reply_to"),
                                                                 body.get("attachments")))
                if action == "update":
                    return self.send_json(update_group(gid, body))
                for mem in db.q("SELECT id FROM gc_members WHERE group_id = ?", (gid,)):
                    if mem["id"] in _workers:
                        _workers[mem["id"]].stop()
                for table, col in (("gc_messages", "group_id"), ("gc_members", "group_id"), ("gc_groups", "id")):
                    db.x("DELETE FROM %s WHERE %s = ?" % (table, col), (gid,))
                broadcast({"type": "groups"})
                return self.send_json({"ok": True})
            m = re.match(r"^/api/members/(\d+)/rename$", path)
            if m:
                return self.send_json({"member": rename_member(int(m.group(1)), body.get("name"))})
            m = re.match(r"^/api/members/(\d+)/stop$", path)
            if m:
                w = _workers.get(int(m.group(1)))
                if w:
                    w.stop()
                return self.send_json({"ok": True})
            self.send_json({"error": "not found"}, 404)
        except ValueError as e:
            self.send_json({"error": str(e)}, 400)

    def serve_events(self):
        q = queue.Queue()
        with _clients_lock:
            _clients.add(q)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b": ok\n\n")
            self.wfile.flush()
            while True:
                try:
                    data = q.get(timeout=15)
                    self.wfile.write(("data: %s\n\n" % data).encode("utf-8"))
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
        except OSError:
            pass
        finally:
            with _clients_lock:
                _clients.discard(q)
            self.close_connection = True


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = not WINDOWS  # Windows 上这个选项会让两个进程同时占住同一个端口


PID_FILE = os.path.join(RUN_DIR, "chat.json")  # 正在运行的服务：{"pid", "url"}


def running_service():
    """如果已经有一个 aihub chat 在跑（且真的有响应），返回 {"pid", "url"}，否则 None。"""
    info = read_json(PID_FILE)
    if not isinstance(info, dict) or not info.get("url"):
        return None
    try:
        import urllib.request
        with urllib.request.urlopen(info["url"] + "api/state", timeout=3) as r:
            return info if r.status == 200 else None
    except Exception:
        return None


def start_detached(args):
    """在后台启动服务（不占着终端），等它就绪后打印网址。"""
    import time
    info = running_service()
    if info:
        print("aihub 工作群已经在运行：%s" % info["url"])
    else:
        os.makedirs(RUN_DIR, exist_ok=True)
        log = open(os.path.join(DATA_DIR, "chat.log"), "ab")
        flags = {"creationflags": 0x00000008 | subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "CREATE_NO_WINDOW", 0)} \
            if WINDOWS else {"start_new_session": True}  # 0x8 = DETACHED_PROCESS
        child = subprocess.Popen([sys.executable, "-u", os.path.realpath(__file__), "--no-open", "--port", str(args.port)],
                                 cwd=BASE, stdin=subprocess.DEVNULL, stdout=log, stderr=log, **flags)
        for _ in range(120):
            time.sleep(0.5)
            info = read_json(PID_FILE)
            if isinstance(info, dict) and info.get("pid") == child.pid and running_service():
                break
            if child.poll() is not None:
                print("后台启动失败（退出码 %s），日志见 %s" % (child.returncode, log.name), file=sys.stderr)
                return 1
        else:
            print("启动后 60 秒内没有响应，日志见 %s" % log.name, file=sys.stderr)
            return 1
        print("aihub 工作群已在后台启动：%s\n停止：aihub chat --stop" % info["url"])
    if not args.no_open:
        webbrowser.open(info["url"])
    return 0


def stop_service():
    info = running_service()
    if not info:
        print("没有发现由 aihub chat 启动、正在运行的服务")
        return 1
    try:
        if WINDOWS:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(info["pid"])], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        else:
            os.kill(int(info["pid"]), signal.SIGTERM)
        os.remove(PID_FILE)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        print("停止失败：%s" % e, file=sys.stderr)
        return 1
    print("已停止 %s（正在干活的群成员也会一起停下）" % info["url"])
    return 0


def main(argv=None):
    global db
    p = argparse.ArgumentParser(prog="aihub chat", description="多 agent 工作群（本地网页）")
    p.add_argument("--detach", action="store_true", help="在后台运行，不占着终端（日志在 data/chat.log）")
    p.add_argument("--stop", action="store_true", help="停止正在运行的服务")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    p.add_argument("--scan", action="store_true", help="只扫描并列出本机 agent 后退出")
    args = p.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # Windows 控制台的编码不一定能显示所有字符，别因此崩掉
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass

    if args.stop:
        return stop_service()
    if args.detach:
        return start_detached(args)
    agents = scan_agents()
    if args.scan:
        for a in agents.values():
            print("%s（@%s，别名 %s）\n  程序：%s\n  默认模型：%s\n  模型：%s\n" % (
                a["label"], a["id"], "、".join("@" + x for x in a["aliases"]) or "无", a["bin"],
                a["default"] or "（agent 自己的默认）", "、".join(m["id"] for m in a["models"]) or "（未发现）"))
        return 0
    db = DB(DB_PATH)
    backfill_todo_log()
    server = None
    for port in range(args.port, args.port + 10):
        try:
            server = Server(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if not server:
        print("端口 %d-%d 都被占用了" % (args.port, args.port + 9), file=sys.stderr)
        return 1
    url = "http://127.0.0.1:%d/" % server.server_address[1]
    try:
        os.makedirs(RUN_DIR, exist_ok=True)
        with open(PID_FILE, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(), "url": url}, f)
    except OSError:
        pass
    print("aihub 工作群已启动：%s\n发现 agent：%s\n按 Ctrl+C 退出" % (url, "、".join(agents) or "无"))
    if not args.no_open:
        threading.Timer(0.4, webbrowser.open, (url,)).start()
    def on_term(*_):  # aihub chat --stop / kill：和 Ctrl+C 一样收尾，把正在跑的 agent 进程也停掉
        raise KeyboardInterrupt
    try:
        signal.signal(signal.SIGTERM, on_term)
    except (ValueError, OSError):
        pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在退出…")
        for w in list(_workers.values()):
            w.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
