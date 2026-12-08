# -*- coding: utf-8 -*-
"""aihub 的安装与接入：把 aihub 中转站注册到本机各个 agent，并安装 `aihub` 命令。

被两处调用：
  命令行  aihub setup
  网页    工作群首次打开时的「接入」按钮（chat.py 的 /api/agents/<id>/link）
每个 agent 的接入方式：
  claude  → `claude mcp add --scope user`（写进 ~/.claude.json）
  codex   → ~/.codex/config.toml 的 [mcp_servers.aihub]
  agy     → ~/.gemini/config/mcp_config.json 的 mcpServers.aihub
  dsh     → ~/.dsh/AGENTS.md 里的一段命令行使用说明（它不走 MCP）
改任何已有文件前都会先备份成「原文件名.aihub-bak」。只用 Python 标准库。
"""
import json
import os
import re
import shutil
import subprocess
import sys

from aihub_runtime.paths import BASE, DATA_DIR, HOME, WINDOWS

AIHUB_PY = os.path.join(BASE, "src", "aihub.py")
LEGACY_PY = os.path.join(BASE, "aihub.py")
# agent 类型 → 它在中转站里的名字
HUB_NAMES = {"claude": "claude-code", "codex": "codex", "dsh": "deepseek", "agy": "antigravity"}
MARK_START, MARK_END = "<!-- aihub:start -->", "<!-- aihub:end -->"
RC_MARK = "# aihub: 把 aihub 命令所在目录加入 PATH"


class SetupError(Exception):
    pass


# ───────────────────────── 小工具 ─────────────────────────
def python_exe():
    """注册给各 agent 用的 Python 解释器（绝对路径）。"""
    exe = sys.executable or shutil.which("python3") or shutil.which("python") or "python3"
    if WINDOWS and os.path.basename(exe).lower() == "pythonw.exe":
        exe = os.path.join(os.path.dirname(exe), "python.exe")
    return exe


def mcp_spec(agent_id):
    return python_exe(), [AIHUB_PY, "--as", HUB_NAMES[agent_id], "mcp"]


def same_path(a, b):
    try:
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))
    except (OSError, TypeError, ValueError):
        return False


def points_here(args):
    """已有的注册是不是指向当前这份 aihub.py（代码目录搬过家的话就不是）。"""
    return isinstance(args, (list, tuple)) and any(isinstance(a, str) and same_path(a, AIHUB_PY) for a in args or [])


def read_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return ""


def write_text(path, text):
    """先备份再原子替换。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        shutil.copy2(path, path + ".aihub-bak")
    tmp = path + ".aihub-tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    os.replace(tmp, path)


def load_json_file(path):
    """文件不存在返回 {}；存在但读不懂就报错（绝不覆盖一个看不懂的配置文件）。"""
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8-sig") as f:
            raw = f.read()
        data = json.loads(raw) if raw.strip() else {}  # 空文件当作还没配置过
    except (OSError, ValueError) as e:
        raise SetupError("%s 读不懂（%s），没有动它，请手动检查" % (path, e))
    if not isinstance(data, dict):
        raise SetupError("%s 的内容不是一个 JSON 对象，没有动它" % path)
    return data


def short(path):
    return "~" + path[len(HOME):] if path.startswith(HOME + os.sep) else path


def clean_env():
    env = dict(os.environ)
    for k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT", "CLAUDE_CODE_SESSION_ID"):
        env.pop(k, None)
    return env


def run(cmd, timeout=60):
    try:
        p = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=timeout, env=clean_env())
    except subprocess.TimeoutExpired:
        return None, "超过 %d 秒没有结束" % timeout
    except OSError as e:
        return -1, str(e)
    out = (p.stdout + b"\n" + p.stderr).decode("utf-8", "replace").strip()
    return p.returncode, out


# ───────────────────────── 各 agent 的配置文件位置 ─────────────────────────
def claude_json():
    d = os.environ.get("CLAUDE_CONFIG_DIR")
    return os.path.join(d, ".claude.json") if d else os.path.join(HOME, ".claude.json")


def codex_toml():
    return os.path.join(os.environ.get("CODEX_HOME") or os.path.join(HOME, ".codex"), "config.toml")


def agy_json():
    return os.path.join(HOME, ".gemini", "config", "mcp_config.json")


def dsh_agents_md():
    return os.path.join(os.environ.get("DSH_HOME") or os.path.join(HOME, ".dsh"), "AGENTS.md")


CODEX_BLOCK_RE = re.compile(r"(?ms)^\[mcp_servers\.aihub(?:\.[^\]\n]+)?\][^\n]*\n.*?(?=^\[|\Z)")


def codex_block(text):
    m = re.search(r"(?ms)^\[mcp_servers\.aihub\][^\n]*\n(.*?)(?=^\[|\Z)", text)
    return m.group(1) if m else None


# ───────────────────────── 查询：接没接上 ─────────────────────────
def hub_link(agent_id):
    """这个 agent 有没有接到 aihub 中转站。返回（是否接入, 说明）。"""
    if agent_id in ("claude", "agy"):
        path = claude_json() if agent_id == "claude" else agy_json()
        try:
            servers = load_json_file(path).get("mcpServers")
            entry = servers.get("aihub") if isinstance(servers, dict) else None
        except SetupError as e:
            return False, str(e)
        if not isinstance(entry, dict):
            return False, "%s 里没有注册 aihub MCP" % short(path)
        if not points_here(entry.get("args")):
            return False, "%s 里注册的 aihub 指向别的位置（代码目录搬过家？），重新接入即可" % short(path)
        return True, "MCP：%s" % short(path)
    if agent_id == "codex":
        path = codex_toml()
        block = codex_block(read_text(path))
        if block is None:
            return False, "%s 里没有 [mcp_servers.aihub]" % short(path)
        m = re.search(r"(?m)^args\s*=\s*(\[.*\])\s*$", block)
        try:
            args = json.loads(m.group(1)) if m else []
        except ValueError:
            args = None  # 写法不是 JSON 兼容的（比如单引号字符串）：看不懂就不判断路径
        if args is not None and not points_here(args):
            return False, "%s 里注册的 aihub 指向别的位置（代码目录搬过家？），重新接入即可" % short(path)
        return True, "MCP：%s" % short(path)
    if agent_id == "dsh":
        path, cli = dsh_agents_md(), find_launcher()
        told = "aihub" in read_text(path)
        if cli and told:
            return True, "命令行：%s（说明在 %s）" % (cli, short(path))
        return False, "找不到 aihub 命令" if not cli else "%s 里没有 aihub 的使用说明" % short(path)
    return False, "未知 agent"


# ───────────────────────── 接入 / 断开 ─────────────────────────
def dsh_block(cli):
    name = HUB_NAMES["dsh"]
    cmd = '"%s"' % cli if " " in cli else cli
    return "\n".join([
        MARK_START,
        "# AI 中转站（aihub）",
        "",
        "这台电脑上的多个 AI 通过命令行工具 `%s` 共享信息，你在其中的名字是 `%s`，所有命令都要带 `--as %s`。" % (cmd, name, name),
        "",
        "- 开始一项不简单的任务时，先运行 `%s --as %s overview`，看其他 AI 留下的留言和共享笔记。" % (cmd, name),
        "- 读笔记：`aihub --as %s get \"笔记名\"`；搜索：`aihub --as %s search 关键词`。" % (name, name),
        "- 得到值得其他 AI 知道的东西（用户偏好、项目背景、环境信息、结论、做到一半的工作）时记下来："
        "`aihub --as %s save \"笔记名\" \"内容\" --tags 标签`（加 `--append` 为追加；内容较长时省略内容参数，从标准输入传入）。" % name,
        "- 需要交接或请另一个 AI 做事时留言：`aihub --as %s send 收件人 \"内容\"`"
        "（收件人是对方在中转站里的名字，如 `claude-code`、`codex`、`antigravity`、`user`，或 `all`），写清背景，对方看不到你的对话。" % name,
        "- 查看留言：`aihub --as %s inbox`。" % name,
        "- 不要往里存密钥、密码等敏感信息。",
        MARK_END,
    ])


def strip_marked(text):
    out = re.sub(r"\n*%s.*?%s\n*" % (re.escape(MARK_START), re.escape(MARK_END)), "\n\n", text, flags=re.S)
    return out.strip("\n") + "\n" if out.strip() else ""


def link(agent_id, binary=None, dry_run=False):
    """把 aihub 接到一个 agent 上（可重复执行）。返回一句话说明；失败抛 SetupError。"""
    ok, how = hub_link(agent_id)
    if ok:
        return "已经接入过了（%s）" % how
    py, args = mcp_spec(agent_id)
    if agent_id == "claude":
        if not binary:
            raise SetupError("找不到 claude 命令")
        add = [binary, "mcp", "add", "--scope", "user", "aihub", "--", py] + args
        if dry_run:
            return "将执行：claude mcp add --scope user aihub -- …"
        run([binary, "mcp", "remove", "--scope", "user", "aihub"])  # 清掉指向旧位置的注册；本来没有时失败也无妨
        rc, out = run(add)
        if rc != 0:
            raise SetupError("claude mcp add 失败：%s" % (out[-400:] or "退出码 %s" % rc))
        return "已注册 MCP（%s）" % short(claude_json())
    if agent_id == "codex":
        path = codex_toml()
        if dry_run:
            return "将在 %s 里写入 [mcp_servers.aihub]" % short(path)
        text = CODEX_BLOCK_RE.sub("", read_text(path)).rstrip("\n")
        block = "[mcp_servers.aihub]\ncommand = %s\nargs = %s\n" % (
            json.dumps(py, ensure_ascii=False), json.dumps(args, ensure_ascii=False))
        write_text(path, (text + "\n\n" if text else "") + block)
        return "已写入 %s" % short(path)
    if agent_id == "agy":
        path = agy_json()
        if dry_run:
            return "将在 %s 里写入 mcpServers.aihub" % short(path)
        data = load_json_file(path)
        servers = data.get("mcpServers")
        if not isinstance(servers, dict):
            servers = data["mcpServers"] = {}
        servers["aihub"] = {"command": py, "args": args}
        write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        return "已写入 %s" % short(path)
    if agent_id == "dsh":
        path = dsh_agents_md()
        cli = find_launcher()
        if not cli:
            if dry_run:
                return "将先安装 aihub 命令，再把使用说明写进 %s" % short(path)
            cli = install_launcher()["path"]
        if dry_run:
            return "将把 aihub 的使用说明写进 %s" % short(path)
        text = strip_marked(read_text(path))
        write_text(path, dsh_block(cli) + "\n" + ("\n" + text if text else ""))
        return "已把使用说明写进 %s" % short(path)
    raise SetupError("不支持的 agent 类型：%s" % agent_id)


def unlink(agent_id, binary=None):
    """把 aihub 从一个 agent 的配置里拿掉。返回一句话说明。"""
    if agent_id == "claude":
        if not binary:
            raise SetupError("找不到 claude 命令")
        rc, out = run([binary, "mcp", "remove", "--scope", "user", "aihub"])
        return "已移除" if rc == 0 else "没有可移除的注册（%s）" % (out.splitlines() or ["退出码 %s" % rc])[-1][:120]
    if agent_id == "codex":
        path, text = codex_toml(), read_text(codex_toml())
        if codex_block(text) is None:
            return "本来就没有注册"
        write_text(path, CODEX_BLOCK_RE.sub("", text).rstrip("\n") + "\n")
        return "已从 %s 移除" % short(path)
    if agent_id == "agy":
        path = agy_json()
        data = load_json_file(path)
        if not isinstance(data.get("mcpServers"), dict) or "aihub" not in data["mcpServers"]:
            return "本来就没有注册"
        del data["mcpServers"]["aihub"]
        write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        return "已从 %s 移除" % short(path)
    if agent_id == "dsh":
        path, text = dsh_agents_md(), read_text(dsh_agents_md())
        if MARK_START not in text:
            return "没有找到由 aihub setup 写入的说明（手写的那段请自己删）"
        write_text(path, strip_marked(text))
        return "已从 %s 移除" % short(path)
    raise SetupError("不支持的 agent 类型：%s" % agent_id)


# ───────────────────────── `aihub` 命令 ─────────────────────────
def launcher_dir():
    if WINDOWS:
        return os.path.join(os.environ.get("LOCALAPPDATA") or os.path.join(HOME, "AppData", "Local"), "aihub", "bin")
    return os.path.join(HOME, ".local", "bin")


def launcher_path():
    return os.path.join(launcher_dir(), "aihub.cmd" if WINDOWS else "aihub")


def launcher_target(path):
    for target in (AIHUB_PY, LEGACY_PY):
        if same_path(path, target):
            return target
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            head = f.read(2000)
    except OSError:
        return None
    return next((target for target in (AIHUB_PY, LEGACY_PY) if target in head), None)


def is_ours(path):
    return launcher_target(path) is not None


def find_launcher():
    """找一个可用且指向这份代码的 aihub 命令，返回它的路径；没有返回 None。"""
    if os.environ.get("AIHUB_VIA_NPM"):  # 用 npm install -g 装的：npm 已经提供了 aihub 命令（见 src/npm/aihub.js）
        found = shutil.which("aihub")
        if found:
            return found
    seen = []
    for d in os.environ.get("PATH", "").split(os.pathsep) + [launcher_dir()]:
        if not d or d in seen:
            continue
        seen.append(d)
        found = shutil.which("aihub", path=d)
        target = found and launcher_target(found)
        if target and os.path.isfile(target):
            return found
    return None


def on_path(d):
    return any(same_path(d, p) for p in os.environ.get("PATH", "").split(os.pathsep) if p)


def add_to_path_windows(d):
    """把目录加进当前用户的 PATH（注册表 HKCU\\Environment），并通知系统刷新。"""
    import ctypes
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
        try:
            cur, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            cur, kind = "", winreg.REG_EXPAND_SZ
        parts = [p for p in cur.split(";") if p]
        if any(os.path.normcase(os.path.expandvars(p)).rstrip("\\") == os.path.normcase(d).rstrip("\\") for p in parts):
            return False
        winreg.SetValueEx(key, "Path", 0, kind, ";".join(parts + [d]))
    try:
        ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000, None)
    except Exception:
        pass
    return True


def add_to_path_posix(d):
    """在 shell 启动文件里加一行 PATH。返回改动了的文件列表。"""
    shell = os.path.basename(os.environ.get("SHELL") or "")
    names = {"zsh": [".zshrc"], "bash": [".bashrc", ".bash_profile"]}.get(shell, [".profile"])
    line = '\n%s\nexport PATH="%s:$PATH"\n' % (RC_MARK, d.replace(HOME, "$HOME", 1))
    changed = []
    for n in names:
        rc = os.path.join(HOME, n)
        if n == ".bash_profile" and not os.path.exists(rc):
            continue
        if RC_MARK in read_text(rc):
            continue
        with open(rc, "a", encoding="utf-8") as f:
            f.write(line)
        changed.append(rc)
    return changed


def install_launcher(dry_run=False):
    """安装 `aihub` 命令。返回 {"path", "note"}。"""
    existing = find_launcher()
    if existing and (on_path(os.path.dirname(existing)) or same_path(existing, launcher_path())):
        return {"path": existing, "note": "已经有了"}
    path, d = launcher_path(), launcher_dir()
    if dry_run:
        return {"path": path, "note": "将安装到这里"}
    os.makedirs(d, exist_ok=True)
    if os.path.lexists(path) and not is_ours(path):
        raise SetupError("%s 已经存在而且不是 aihub 的，没有覆盖它；请改名或删除后重试" % path)
    if os.path.lexists(path):
        os.remove(path)
    if WINDOWS:
        with open(path, "w", encoding="utf-8", newline="\r\n") as f:
            f.write('@echo off\nset PYTHONUTF8=1\n"%s" "%s" %%*\n' % (python_exe(), AIHUB_PY))  # 管道里统一用 UTF-8
    else:
        with open(path, "w", encoding="utf-8") as f:
            f.write('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (python_exe(), AIHUB_PY))
        os.chmod(path, 0o755)
    note = "已安装"
    if not on_path(d):
        if WINDOWS:
            try:
                add_to_path_windows(d)
                note = "已安装，并加进了用户 PATH（新开的终端里生效）"
            except Exception as e:
                note = "已安装，但没能自动加进 PATH（%s），请手动把 %s 加进 PATH" % (e, d)
        else:
            changed = add_to_path_posix(d)
            note = "已安装，并在 %s 里加了 PATH（新开的终端里生效）" % "、".join(short(c) for c in changed) \
                if changed else "已安装（新开的终端里生效）"
    return {"path": path, "note": note}


def remove_launcher():
    path = launcher_path()
    if os.path.lexists(path) and is_ours(path):
        os.remove(path)
        return "已删除 %s" % path
    return "没有由 aihub setup 安装的命令"


# ───────────────────────── 命令行：aihub setup ─────────────────────────
def ask(question, assume_yes):
    if assume_yes:
        return True
    if not sys.stdin or not sys.stdin.isatty():
        print("%s（不是交互终端，按「是」处理；想先看看会改什么可以加 --dry-run）" % question)
        return True
    try:
        return input("%s [Y/n] " % question).strip().lower() in ("", "y", "yes", "是")
    except EOFError:
        return True


def main(argv=None):
    import argparse
    p = argparse.ArgumentParser(prog="aihub setup", description="扫描本机 agent，把 aihub 中转站接进去，并安装 aihub 命令")
    p.add_argument("-y", "--yes", action="store_true", help="不询问，直接接入所有扫描到的 agent")
    p.add_argument("--dry-run", action="store_true", help="只列出会做什么，不改任何文件")
    p.add_argument("--only", default="", help="只处理这些 agent，逗号分隔：claude,codex,dsh,agy")
    p.add_argument("--no-launcher", action="store_true", help="不安装 aihub 命令")
    p.add_argument("--remove", action="store_true", help="反向操作：把 aihub 从各 agent 的配置里拿掉，并删除 aihub 命令")
    args = p.parse_args(argv)

    from aihub_runtime.agents import scan_agents
    only = [x.strip().lower() for x in args.only.split(",") if x.strip()]
    print("aihub 代码目录：%s\nPython：%s\n" % (BASE, python_exe()))
    print("① 扫描本机 agent …")
    agents = scan_agents()
    for a in agents.values():
        print("   ✓ %-18s %s" % (a["label"], a["bin"]))
    missing = [label for aid, label in (("claude", "Claude Code"), ("codex", "Codex"), ("agy", "Antigravity"),
                                        ("dsh", "DeepSeek Harness")) if aid not in agents]
    if missing:
        print("   · 没有发现：%s（装好后再运行一次 aihub setup，或在网页里点「重新扫描」）" % "、".join(missing))
    targets = [a for a in agents.values() if not only or a["id"] in only]

    if args.remove:
        print("\n② 断开 agent …")
        for a in targets:
            try:
                print("   %-18s %s" % (a["label"], unlink(a["id"], a["bin"])))
            except SetupError as e:
                print("   %-18s 失败：%s" % (a["label"], e))
        if not args.no_launcher:
            print("\n③ aihub 命令：%s" % remove_launcher())
        print("\n数据（笔记、留言、聊天记录）还在 %s，不需要的话请手动删除。" % DATA_DIR)
        return 0

    failed = 0
    if not args.no_launcher:
        try:
            r = install_launcher(args.dry_run)
            print("\n② aihub 命令：%s（%s）" % (r["path"], r["note"]))
        except (SetupError, OSError) as e:
            failed += 1
            print("\n② aihub 命令没装上：%s\n   仍然可以用 %s %s 代替" % (e, python_exe(), AIHUB_PY))
    print("\n③ 把中转站接进 agent（改配置前会备份成 *.aihub-bak）…")
    if not targets:
        print("   没有可接入的 agent。先装好至少一个（Claude Code / Codex / Antigravity），再运行 aihub setup。")
    elif args.dry_run or ask("   接入以上 %d 个 agent？" % len(targets), args.yes):
        for a in targets:
            try:
                print("   %-18s %s" % (a["label"], link(a["id"], a["bin"], args.dry_run)))
            except (SetupError, OSError) as e:
                failed += 1
                print("   %-18s 失败：%s" % (a["label"], e))
    else:
        print("   已跳过。之后可以再运行 aihub setup，或在工作群网页里逐个点「接入」。")
    if args.dry_run:
        print("\n（--dry-run：以上都没有真的执行）")
    else:
        print("\n完成。运行  aihub chat  打开工作群；已经开着的 agent 需要重启一次才会加载 aihub。")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
