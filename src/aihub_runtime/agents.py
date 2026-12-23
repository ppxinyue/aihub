"""Local agent discovery, invocation and stream protocol handling."""
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager

from .paths import BASE, HOME, RUN_DIR, VERSION, WINDOWS

DSH_BIN = "/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh"
CODEX_APP_BIN = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"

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


def kill_tree(proc, *, force=False):
    """结束一个子进程和它的所有后代。"""
    try:
        if WINDOWS:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        else:
            os.killpg(proc.pid, signal.SIGKILL if force else signal.SIGTERM)
    except (OSError, subprocess.SubprocessError):
        pass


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
    return found


def resolve_model(agent, token):
    t = token.lower()
    for m in agent["models"]:
        if m["id"].lower() == t:
            return m["id"]
    for m in agent["models"]:
        if m["id"].split("/")[-1].lower() == t:
            return m["id"]
    return None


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
        fd, temporary = tempfile.mkstemp(dir=RUN_DIR, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.remove(temporary)
    return path


def build_command(agent, member, group):
    """返回启动该成员一轮对话的命令行；提示词经 stdin 传入。"""
    kind, full = agent["id"], group["perm"] == "full"
    sid, model = member["session_id"], member["model"]
    if kind == "claude":
        cmd = [agent["bin"], "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
               "--permission-mode", "bypassPermissions" if full else "acceptEdits"]
        if not full:  # 标准权限下也放行中转站自己的工具（没人能点审批）
            cmd += ["--allowedTools", "mcp__aihub"]
        if model:
            cmd += ["--model", model]
        if sid:
            cmd += ["--resume", sid]
        else:
            cmd += ["--session-id", str(uuid.uuid4()), "-n", "%s · %s" % (group["name"], member["name"])]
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


def _err_text(val, default="执行出错"):
    if isinstance(val, dict):
        msg = val.get("message") or val.get("error") or val.get("detail")
        if msg:
            return str(msg)
        return json.dumps(val, ensure_ascii=False)
    if isinstance(val, str) and val.strip():
        return val.strip()
    return default


def handle_event(kind, ev, st, act, on_stream=None):
    """把各 agent 的事件流归一成：session_id / texts / final / error / done / 进度提示 / 流式正文。"""
    def emit_stream(text):
        if on_stream and text is not None:
            on_stream(text)

    t = ev.get("type")
    if kind == "claude":
        if t == "system" and ev.get("subtype") == "init":
            st["session_id"] = ev.get("session_id")
        elif t == "stream_event":
            inner = ev.get("event") or {}
            itype = inner.get("type")
            if itype == "content_block_start":
                cb = inner.get("content_block") or {}
                if cb.get("type") == "tool_use":
                    act("🔧 %s" % (cb.get("name") or "tool"))
                elif cb.get("type") == "thinking":
                    act("思考中…")
                elif cb.get("type") == "text":
                    if st.get("stream") and not st["stream"].endswith("\n"):
                        st["stream"] += "\n\n"
                    act("正在回复…")
            elif itype == "content_block_delta":
                delta = inner.get("delta") or {}
                if delta.get("type") == "text_delta" and delta.get("text"):
                    st["stream"] = st.get("stream", "") + delta["text"]
                    emit_stream(st["stream"])
                elif delta.get("type") == "thinking_delta" and not st.get("thinking_notified"):
                    st["thinking_notified"] = True
                    act("思考中…")
            elif itype == "content_block_stop":
                st["thinking_notified"] = False
        elif t == "assistant":
            for b in (ev.get("message") or {}).get("content") or []:
                if b.get("type") == "text" and (b.get("text") or "").strip():
                    st["texts"].append(b["text"])
                    st["stream"] = "\n\n".join(st["texts"])
                    emit_stream(st["stream"])
                    act(brief(b["text"]))
                elif b.get("type") == "tool_use":
                    act("🔧 %s  %s" % (b.get("name"), brief(b.get("input") or {})))
                elif b.get("type") == "thinking":
                    act("思考中…")
        elif t == "result":
            st["final"] = ev.get("result") or ""
            if st["final"]:
                emit_stream(st["final"])
            if ev.get("is_error"):
                st["error"] = _err_text(ev.get("result") or ev.get("error") or ev.get("subtype"), "执行出错")
            st["done"] = True
        elif t == "error":
            st["error"] = _err_text(ev.get("error") or ev.get("message"), "执行出错")
            st["done"] = True
    elif kind == "codex":  # app-server 的通知：{"method": ..., "params": ...}
        method, p = ev.get("method"), ev.get("params") or {}
        if method == "item/agentMessage/delta":
            delta = p.get("delta") or ""
            if delta:
                if not st.get("codex_streaming"):
                    st["codex_streaming"] = True
                    act("正在回复…")
                st["stream"] = st.get("stream", "") + delta
                emit_stream(st["stream"])
        elif method in ("item/started", "item/completed"):
            it = p.get("item") or {}
            it_type = it.get("type")
            if it_type == "agentMessage":
                if method == "item/started":
                    st["codex_streaming"] = False
                    if st.get("stream") and not st["stream"].endswith("\n"):
                        st["stream"] += "\n\n"
                elif method == "item/completed" and (it.get("text") or "").strip():
                    st["codex_streaming"] = False
                    st["texts"].append(it["text"])
                    st["final"] = it["text"]
                    st["stream"] = "\n\n".join(st["texts"])
                    emit_stream(st["stream"])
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
            st["error"] = _err_text(p.get("error") or p.get("message"), "执行出错")
            st["done"] = True
        elif method == "turn/completed":
            turn = p.get("turn") or {}
            st["done"] = True
            if turn.get("status") == "failed":
                st["error"] = _err_text(turn.get("error"), st["error"] or "执行失败")
    elif kind == "dsh":
        if t == "session":
            st["session_id"] = ev.get("sessionId")
        elif t == "text" and (ev.get("text") or "").strip():
            st["texts"].append(ev["text"])
            st["stream"] = "\n\n".join(st["texts"])
            emit_stream(st["stream"])
            act(brief(ev["text"]))
        elif t == "thinking":
            act("思考中…")
        elif t == "tool_call":
            act("🔧 %s  %s" % (ev.get("tool"), brief(ev.get("input") or {})))
        elif t == "final":
            st["final"] = ev.get("text") or ""
            if st["final"]:
                emit_stream(st["final"])
            reason = ev.get("reason") or {}
            if reason.get("kind") == "error":
                st["error"] = _err_text(reason.get("error"), "执行出错")
            elif reason.get("kind") not in (None, "completed"):
                st["error"] = "未正常结束：%s" % reason.get("kind")
            st["done"] = True
        elif t == "error":
            st["error"] = _err_text(ev.get("error") or ev.get("message"), "执行出错")
            st["done"] = True
    elif kind == "agy":  # agy --output-format stream-json：init → step_update… → result / error
        ev_name = ev.get("event")
        if ev_name == "init":
            st["session_id"] = ev.get("conversation_id")
        elif ev_name == "step_update":
            su = ev.get("step_update") or {}
            step = su.get("step_type")
            if step == "agent_response":
                delta = su.get("text_delta") or ""
                if delta:  # 文字是增量；按 step_index 攒成整段
                    is_new_step = st.get("agy_step") != su.get("step_index") or not st["texts"]
                    if is_new_step:
                        st["agy_step"] = su.get("step_index")
                        st["texts"].append("")
                        act("正在回复…")
                    st["texts"][-1] += delta
                    st["stream"] = "\n\n".join(t for t in st["texts"] if t)
                    emit_stream(st["stream"])
                elif su.get("state") == "ACTIVE":
                    act("思考中…")
            elif step == "tool" and su.get("state") == "ACTIVE":
                info = su.get("tool_info") or {}
                params = info.get("parameters") or {}
                arg = next((v for v in params.values() if isinstance(v, str) and v), "") if isinstance(params, dict) else ""
                act("🔧 %s  %s" % (su.get("tool_name") or info.get("name"), brief(arg)))
            elif step == "error" or su.get("error") or su.get("state") in ("ERROR", "FAILED"):
                st["error"] = _err_text(su.get("error") or su.get("message") or su.get("status"), "执行出错")
                st["done"] = True
        elif ev_name == "error":
            st["error"] = _err_text(ev.get("error") or ev.get("message"), "执行出错")
            st["done"] = True
        elif ev_name == "result":
            res = ev.get("result") or {}
            st["session_id"] = st["session_id"] or res.get("conversation_id") or None
            st["final"] = res.get("response") or ""
            if st["final"]:
                emit_stream(st["final"])
            denied = "、".join(d.get("display_name") or d.get("action") or "?"
                              for d in res.get("denied_actions") or [] if isinstance(d, dict))
            if res.get("status") != "SUCCESS":
                st["error"] = _err_text(res.get("error"), "未正常结束：%s" % res.get("status"))
            elif denied and not st["final"].strip():
                st["error"] = ("需要「%s」权限的操作在无界面模式下没人能批准，被自动拒绝，这一轮提前结束了。"
                               "可以把群权限改为「完全」后重试。" % denied)
            st["done"] = True


def drive_codex(proc, member, group, prompt, st, act, save_session, on_stream=None, on_activity=None):
    """用 app-server 的 JSON-RPC（每行一个 JSON）建/续会话并跑一轮，直到 turn/completed 或致命错误。"""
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
        for raw in iter(proc.stdout.readline, b""):
            if on_activity:
                on_activity()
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
                handle_event("codex", d, st, act, on_stream)
                if st.get("done"):
                    if until_id is None:
                        return None
                    if st.get("error"):
                        raise RuntimeError(st["error"])
            elif d.get("id") == until_id and until_id is not None:
                if d.get("error"):
                    raise RuntimeError((d["error"] or {}).get("message") or "Codex 拒绝了请求")
                return d.get("result") or {}
        raise EOFError("app-server 提前退出")

    def call(method, params):
        counter[0] += 1
        send(method, params, counter[0])
        return pump(counter[0])

    call("initialize", {"clientInfo": {"name": "aihub_chat", "title": "aihub 工作群", "version": VERSION}})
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


PING_PROMPT = "这是一次连通测试。不要调用任何工具，只回复两个字母：ok"
PING_TIMEOUT = 120


def ping(agent, cwd):
    agent_id = agent["id"]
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
    return run_quiet(cmd, PING_TIMEOUT, stdin_text, cwd)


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
        kill_tree(p, force=True)
        p.kill()
        p.communicate()
        return None, "", "超过 %d 秒没有结束" % timeout
    return p.returncode, out.decode("utf-8", "replace").strip(), err.decode("utf-8", "replace").strip()


DEFAULT_IDLE_TIMEOUT = 600  # 10 分钟无任何 stdout 事件即判定卡死（可用 AIHUB_IDLE_TIMEOUT 覆盖，0 为关闭）
EXIT_GRACE_TIMEOUT = 5      # 收到结束/报错事件后最多等 5 秒优雅退出，超时强杀进程组


def resolve_idle_timeout(idle_timeout=None):
    if idle_timeout is not None:
        return max(0.0, float(idle_timeout))
    raw = os.environ.get("AIHUB_IDLE_TIMEOUT")
    if raw is not None and raw.strip():
        try:
            return max(0.0, float(raw.strip()))
        except ValueError:
            pass
    return float(DEFAULT_IDLE_TIMEOUT)


class IdleWatchdog:
    """Monitor stdout inactivity for a running agent turn; trigger callback if silent too long."""
    def __init__(self, timeout, on_timeout):
        self.timeout = float(timeout) if timeout else 0.0
        self.on_timeout = on_timeout
        self.timed_out = threading.Event()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._last = time.monotonic()
        self._thread = None

    def touch(self):
        with self._lock:
            self._last = time.monotonic()

    def start(self):
        if self.timeout <= 0:
            return self
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def _run(self):
        while not self._stop.is_set():
            with self._lock:
                remaining = self.timeout - (time.monotonic() - self._last)
            if remaining <= 0:
                if not self._stop.is_set():
                    self.timed_out.set()
                    self.on_timeout()
                return
            self._stop.wait(timeout=min(remaining, 1.0))

    def stop(self):
        self._stop.set()
        if self._thread and self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)


class TurnCancellation:
    """Remember a stop even when it arrives before the process is attached."""
    def __init__(self):
        self.cancelled = threading.Event()
        self.silent = False
        self._lock = threading.Lock()
        self._process = None

    @contextmanager
    def track(self, process):
        with self._lock:
            self._process = process
        try:
            if self.cancelled.is_set():
                self.terminate()
            yield
        finally:
            with self._lock:
                self._process = None

    def terminate(self, *, force_tree=False):
        with self._lock:
            process = self._process
            if process is None:
                return
            if WINDOWS:
                if process.poll() is None or force_tree:
                    kill_tree(process)
                    if process.poll() is None:
                        process.kill()
                return
            if process.poll() is None:
                kill_tree(process)
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
            elif not self.cancelled.is_set() and not force_tree:
                return
            # Stop descendants that still hold the process group's pipes.
            kill_tree(process, force=True)


def _format_timeout_span(seconds):
    if seconds >= 60 and abs(seconds - round(seconds / 60.0) * 60) < 1:
        return "%d 分钟" % int(round(seconds / 60.0))
    return "%g 秒" % round(seconds, 1)


def run_turn(agent, member, group, prompt, act, save_session, cancellation, on_stream=None, idle_timeout=None):
    if cancellation.cancelled.is_set():
        return "", ""
    kind = agent["id"]
    st = {"texts": [], "final": None, "error": None, "session_id": None, "stream": "", "done": False, "timed_out": False}
    cmd = build_command(agent, member, group)
    limit = resolve_idle_timeout(idle_timeout)

    def persist():
        save_session(st["session_id"])

    def on_idle_timeout():
        if cancellation.cancelled.is_set() or st.get("done"):
            return
        st["timed_out"] = True
        st["error"] = st["error"] or (
            "已超过 %s 无任何输出活动（可能是上游 API 断开/EOF 后进程未退出，或子进程卡死），aihub 已自动终止本轮任务"
            % _format_timeout_span(limit)
        )
        cancellation.terminate(force_tree=True)

    watchdog = IdleWatchdog(limit, on_idle_timeout)

    with tempfile.TemporaryFile() as errf, subprocess.Popen(
        cmd, cwd=group["cwd"], env=child_env(), stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=errf, **NEW_GROUP
    ) as process, cancellation.track(process):
        watchdog.start()
        try:
            if kind == "codex":
                try:
                    drive_codex(process, member, group, prompt, st, act, persist, on_stream, on_activity=watchdog.touch)
                except (OSError, EOFError) as exc:
                    st["error"] = st["error"] or "与 Codex app-server 的连接中断：%s" % exc
                except RuntimeError as exc:
                    st["error"] = st["error"] or str(exc)
                finally:
                    watchdog.stop()
                    try:
                        process.stdin.close()
                    except OSError:
                        pass
                wait_limit = EXIT_GRACE_TIMEOUT if (st.get("timed_out") or st.get("error")) else 15
                try:
                    rc = process.wait(timeout=wait_limit)
                except subprocess.TimeoutExpired:
                    cancellation.terminate(force_tree=True)
                    try:
                        rc = process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        rc = -1
                if st.get("done") and not st["error"]:
                    rc = 0
            else:
                data = agy_input(prompt) if kind == "agy" else prompt
                try:
                    process.stdin.write(data.encode("utf-8"))
                    process.stdin.close()
                except OSError:
                    pass
                for raw in iter(process.stdout.readline, b""):
                    watchdog.touch()
                    try:
                        event = json.loads(raw.decode("utf-8", "replace"))
                    except ValueError:
                        continue
                    if isinstance(event, dict):
                        handle_event(kind, event, st, act, on_stream)
                        persist()
                        if st.get("done"):
                            break
                watchdog.stop()
                try:
                    rc = process.wait(timeout=EXIT_GRACE_TIMEOUT)
                except subprocess.TimeoutExpired:
                    cancellation.terminate(force_tree=True)
                    try:
                        rc = process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        rc = -1
                if st.get("done") and not st["error"]:
                    rc = 0
            errf.seek(0)
            stderr = errf.read().decode("utf-8", "replace").strip()
        finally:
            watchdog.stop()
            cancellation.terminate(force_tree=bool(st.get("done") or st.get("timed_out")))

    if cancellation.cancelled.is_set():
        return "", ""
    text = (st["final"] or "").strip() or "\n\n".join(st["texts"]).strip()
    error = st["error"] or ""
    if error or (rc != 0 and not text):
        play_sound("error", kind)
        return ("" if text == error.strip() else text), error or stderr[-1500:] or "进程退出码 %s" % rc
    play_sound("done", kind)
    return text, ""
