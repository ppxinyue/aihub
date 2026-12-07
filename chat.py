#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""aihub chat — 多 agent 工作群。

一个只做「消息转发」的中心：在群里 @agent，消息被转发到该 agent 自己的
无界面会话（claude -p / codex exec / dsh headless），输出再转发回群里。
会话保存在各 agent 自己的会话库中，可以回到原 app 里继续。
只用 Python 标准库；数据与 aihub 共用代码目录下的 data/hub.db。
"""
import argparse
import hashlib
import json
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

HOME = os.path.expanduser("~")
BASE = os.path.dirname(os.path.realpath(__file__))
DATA_DIR = os.path.join(BASE, "data")
DB_PATH = os.environ.get("AIHUB_DB") or os.path.join(DATA_DIR, "hub.db")
RUN_DIR = os.path.join(DATA_DIR, "run")
GROUPS_DIR = os.path.join(HOME, "Documents", "aihub-groups")
DSH_BIN = "/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh"
CODEX_APP_BIN = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
EXTRA_PATH = ["/opt/homebrew/bin", "/usr/local/bin", os.path.join(HOME, ".local", "bin")]

SCHEMA = """
CREATE TABLE IF NOT EXISTS gc_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    cwd TEXT NOT NULL,
    perm TEXT NOT NULL DEFAULT 'standard',
    created_at TEXT NOT NULL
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


ALIASES = {"gpt": "codex", "chatgpt": "codex", "openai": "codex",
           "deepseek": "dsh", "ds": "dsh", "cc": "claude"}
_agents = {}
_agents_lock = threading.Lock()


def scan_agents():
    found = {}
    for fn in (scan_claude, scan_codex, scan_dsh):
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


def post_message(group_id, sender, kind, body, reply_to=None):
    mid = db.x("INSERT INTO gc_messages(group_id, sender, kind, body, reply_to, created_at) VALUES(?,?,?,?,?,?)",
               (group_id, sender, kind, body, reply_to, now()))
    msg = db.one("SELECT * FROM gc_messages WHERE id = ?", (mid,))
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
    raise RuntimeError("不支持的 agent 类型：%s" % kind)


SOUND_HOOK = os.path.join(BASE, "hooks", "ai-sound.sh")


def play_sound(kind, agent_id):
    """状态音效。Claude Code / Codex 有自己的 hook；这里只补它们没有的事件：
    DeepSeek Harness 没有 hook 机制（完成、出错都在这里响），Codex 没有出错事件。"""
    wanted = {"dsh": ("done", "error"), "codex": ("error",)}.get(agent_id, ())
    if kind not in wanted or not os.path.isfile(SOUND_HOOK):
        return
    try:
        subprocess.Popen([SOUND_HOOK, kind, agent_id], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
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
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except OSError:
                pass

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
                                         stdout=subprocess.PIPE, stderr=errf, start_new_session=True)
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
                    os.killpg(self.proc.pid, signal.SIGTERM)
                    rc = self.proc.wait()
                if st.get("done") and not st["error"]:
                    rc = 0
            else:
                try:
                    self.proc.stdin.write(prompt.encode("utf-8"))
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
            parts.append("[%s 引用了 %s 的消息 #%d]\n%s"
                         % (msg["sender"], quoted["sender"], quoted["id"], quote_lines(quoted["body"])))
    parts.append("[群消息 #%d · 来自 %s · 你是 %s]\n%s" % (msg["id"], msg["sender"], member["name"], msg["body"]))
    return "\n\n".join(parts)


def send_user_message(group_id, body, reply_to):
    group = db.one("SELECT * FROM gc_groups WHERE id = ?", (group_id,))
    if not group:
        raise ValueError("群不存在")
    body = (body or "").strip()
    if not body:
        raise ValueError("消息不能为空")
    quoted = db.one("SELECT * FROM gc_messages WHERE id = ? AND group_id = ?", (reply_to, group_id)) if reply_to else None
    body, targets, notes = parse_mentions(group_id, body)
    if quoted and quoted["kind"] == "agent" and not targets:
        # 回复某个 agent 的消息且没有 @别人 = 在它的同一个会话里继续；@了别人则只转给被 @ 的
        author = db.one("SELECT * FROM gc_members WHERE group_id = ? AND name = ?", (group_id, quoted["sender"]))
        if author:
            targets.append(author)
    msg = post_message(group_id, "user", "user", body, quoted["id"] if quoted else None)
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


def group_detail(gid):
    group = db.one("SELECT * FROM gc_groups WHERE id = ?", (gid,))
    if not group:
        raise ValueError("群不存在")
    members = [member_view(m) for m in db.q("SELECT * FROM gc_members WHERE group_id = ? ORDER BY id", (gid,))]
    messages = db.q("SELECT * FROM gc_messages WHERE group_id = ? ORDER BY id", (gid,))
    return {"group": group, "members": members, "messages": messages}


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
                                "groups": db.q("SELECT * FROM gc_groups ORDER BY id DESC"),
                                "default_dir": GROUPS_DIR})
            elif path == "/api/events":
                self.serve_events()
            else:
                m = re.match(r"^/api/groups/(\d+)$", path)
                if m:
                    self.send_json(group_detail(int(m.group(1))))
                else:
                    self.send_json({"error": "not found"}, 404)
        except ValueError as e:
            self.send_json({"error": str(e)}, 400)

    def do_POST(self):
        if not self.allowed(True):
            return self.send_json({"error": "forbidden"}, 403)
        path = self.path.split("?", 1)[0]
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}
            if path == "/api/groups":
                return self.send_json(create_group(body.get("name"), body.get("cwd"), body.get("perm")))
            if path == "/api/rescan":
                return self.send_json({"agents": list(scan_agents().values())})
            m = re.match(r"^/api/groups/(\d+)/(messages|update|delete)$", path)
            if m:
                gid, action = int(m.group(1)), m.group(2)
                if action == "messages":
                    return self.send_json(send_user_message(gid, body.get("body"), body.get("reply_to")))
                if action == "update":
                    if body.get("perm") in ("standard", "full"):
                        db.x("UPDATE gc_groups SET perm = ? WHERE id = ?", (body["perm"], gid))
                    if (body.get("name") or "").strip():
                        db.x("UPDATE gc_groups SET name = ? WHERE id = ?", (body["name"].strip(), gid))
                    broadcast({"type": "groups"})
                    return self.send_json(db.one("SELECT * FROM gc_groups WHERE id = ?", (gid,)) or {})
                for mem in db.q("SELECT id FROM gc_members WHERE group_id = ?", (gid,)):
                    if mem["id"] in _workers:
                        _workers[mem["id"]].stop()
                for table, col in (("gc_messages", "group_id"), ("gc_members", "group_id"), ("gc_groups", "id")):
                    db.x("DELETE FROM %s WHERE %s = ?" % (table, col), (gid,))
                broadcast({"type": "groups"})
                return self.send_json({"ok": True})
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
    allow_reuse_address = True


def main(argv=None):
    global db
    p = argparse.ArgumentParser(prog="aihub chat", description="多 agent 工作群（本地网页）")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    p.add_argument("--scan", action="store_true", help="只扫描并列出本机 agent 后退出")
    args = p.parse_args(argv)

    agents = scan_agents()
    if args.scan:
        for a in agents.values():
            print("%s（@%s，别名 %s）\n  程序：%s\n  默认模型：%s\n  模型：%s\n" % (
                a["label"], a["id"], "、".join("@" + x for x in a["aliases"]) or "无", a["bin"],
                a["default"] or "（agent 自己的默认）", "、".join(m["id"] for m in a["models"]) or "（未发现）"))
        return 0
    db = DB(DB_PATH)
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
    print("aihub 工作群已启动：%s\n发现 agent：%s\n按 Ctrl+C 退出" % (url, "、".join(agents) or "无"))
    if not args.no_open:
        threading.Timer(0.4, webbrowser.open, (url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在退出…")
        for w in list(_workers.values()):
            w.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
