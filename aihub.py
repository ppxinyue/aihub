#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""aihub — 本机不同 AI 之间的信息中转站。

共享笔记（公共记忆）+ 留言箱，数据存在代码目录下的 data/hub.db。
同一份数据有两个入口：
  命令行：  aihub --as 名字 <命令>
  MCP：     aihub --as 名字 mcp      （stdio MCP 服务器）
只用 Python 标准库，无需安装任何依赖。
"""
import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime

DATA_DIR = os.path.join(os.path.dirname(os.path.realpath(__file__)), "data")
DB_PATH = os.environ.get("AIHUB_DB") or os.path.join(DATA_DIR, "hub.db")
VERSION = "1.0.0"

SCHEMA = """
CREATE TABLE IF NOT EXISTS notes (
    key        TEXT PRIMARY KEY,
    content    TEXT NOT NULL,
    tags       TEXT NOT NULL DEFAULT '',
    author     TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    sender     TEXT NOT NULL,
    recipient  TEXT NOT NULL,
    body       TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reads (
    msg_id INTEGER NOT NULL,
    agent  TEXT NOT NULL,
    PRIMARY KEY (msg_id, agent)
);
CREATE TABLE IF NOT EXISTS agents (
    name      TEXT PRIMARY KEY,
    last_seen TEXT NOT NULL
);
"""


class HubError(Exception):
    pass


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def norm_agent(name):
    name = (name or "").strip().lower()
    if not name:
        raise HubError("名字不能为空")
    return name


class Hub:
    def __init__(self, agent, path=None):
        self.agent = norm_agent(agent)
        path = path or DB_PATH
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.db = sqlite3.connect(path, timeout=15)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.touch()

    def touch(self):
        with self.db:
            self.db.execute(
                "INSERT INTO agents(name, last_seen) VALUES(?, ?) "
                "ON CONFLICT(name) DO UPDATE SET last_seen = excluded.last_seen",
                (self.agent, now()),
            )

    # ---- 笔记 ----
    def note_save(self, key, content, tags="", append=False):
        key = (key or "").strip()
        content = (content or "").strip()
        if not key:
            raise HubError("key 不能为空")
        if not content:
            raise HubError("content 不能为空")
        if isinstance(tags, (list, tuple)):
            tags = ",".join(tags)
        tags = ",".join(t.strip() for t in (tags or "").split(",") if t.strip())
        t = now()
        with self.db:
            old = self.db.execute("SELECT * FROM notes WHERE key = ?", (key,)).fetchone()
            if old is None:
                self.db.execute(
                    "INSERT INTO notes(key, content, tags, author, created_at, updated_at) "
                    "VALUES(?, ?, ?, ?, ?, ?)",
                    (key, content, tags, self.agent, t, t),
                )
                return "已新建笔记「%s」" % key
            if append:
                content = "%s\n\n[%s 由 %s 追加]\n%s" % (old["content"], t, self.agent, content)
            self.db.execute(
                "UPDATE notes SET content = ?, tags = ?, author = ?, updated_at = ? WHERE key = ?",
                (content, tags or old["tags"], self.agent, t, key),
            )
            return "已%s笔记「%s」" % ("追加到" if append else "更新", key)

    def note_get(self, key):
        row = self.db.execute("SELECT * FROM notes WHERE key = ?", ((key or "").strip(),)).fetchone()
        if row is None:
            raise HubError("没有名为「%s」的笔记，可用 note_search 查找" % key)
        return dict(row)

    def note_search(self, query="", tag="", limit=20):
        sql = "SELECT * FROM notes WHERE 1=1"
        args = []
        for term in (query or "").split():
            like = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            sql += " AND (key LIKE ? ESCAPE '\\' OR content LIKE ? ESCAPE '\\' OR tags LIKE ? ESCAPE '\\')"
            args += [like, like, like]
        if tag:
            sql += " AND (',' || tags || ',') LIKE ?"
            args.append("%," + tag.strip() + ",%")
        sql += " ORDER BY updated_at DESC LIMIT ?"
        args.append(max(1, int(limit or 20)))
        return [dict(r) for r in self.db.execute(sql, args)]

    def note_delete(self, key):
        with self.db:
            n = self.db.execute("DELETE FROM notes WHERE key = ?", ((key or "").strip(),)).rowcount
        if not n:
            raise HubError("没有名为「%s」的笔记" % key)
        return "已删除笔记「%s」" % key

    # ---- 留言 ----
    def message_send(self, to, body):
        to = norm_agent(to)
        body = (body or "").strip()
        if not body:
            raise HubError("留言内容不能为空")
        with self.db:
            cur = self.db.execute(
                "INSERT INTO messages(sender, recipient, body, created_at) VALUES(?, ?, ?, ?)",
                (self.agent, to, body, now()),
            )
        known = [a["name"] for a in self.agents()]
        hint = ""
        if to != "all" and to not in known:
            hint = "（注意：「%s」还没有连接过中转站，已知的有：%s）" % (to, "、".join(known))
        return "留言 #%d 已发给 %s%s" % (cur.lastrowid, "所有人" if to == "all" else to, hint)

    def message_inbox(self, include_read=False, limit=20, mark_read=True):
        sql = (
            "SELECT m.*, (r.msg_id IS NOT NULL) AS is_read FROM messages m "
            "LEFT JOIN reads r ON r.msg_id = m.id AND r.agent = ? "
            "WHERE m.recipient IN (?, 'all') AND m.sender != ?"
        )
        if not include_read:
            sql += " AND r.msg_id IS NULL"
        sql += " ORDER BY m.id DESC LIMIT ?"
        rows = [dict(r) for r in self.db.execute(sql, (self.agent, self.agent, self.agent, max(1, int(limit or 20))))]
        rows.reverse()
        if mark_read and rows:
            with self.db:
                self.db.executemany(
                    "INSERT OR IGNORE INTO reads(msg_id, agent) VALUES(?, ?)",
                    [(r["id"], self.agent) for r in rows],
                )
        return rows

    def unread_count(self):
        return self.db.execute(
            "SELECT COUNT(*) FROM messages m WHERE m.recipient IN (?, 'all') AND m.sender != ? "
            "AND NOT EXISTS (SELECT 1 FROM reads r WHERE r.msg_id = m.id AND r.agent = ?)",
            (self.agent, self.agent, self.agent),
        ).fetchone()[0]

    def agents(self):
        return [dict(r) for r in self.db.execute("SELECT * FROM agents ORDER BY last_seen DESC")]


# ---- 文本格式化（CLI 和 MCP 共用）----
def fmt_note(n, full=True):
    head = "【%s】 %s · %s 更新" % (n["key"], n["author"], n["updated_at"])
    if n["tags"]:
        head += " · 标签: " + n["tags"]
    if full:
        return head + "\n" + n["content"]
    first = n["content"].strip().splitlines()[0] if n["content"].strip() else ""
    if len(first) > 80:
        first = first[:80] + "…"
    return head + "\n    " + first


def fmt_notes(notes):
    if not notes:
        return "（没有匹配的笔记）"
    return "\n".join(fmt_note(n, full=False) for n in notes)


def fmt_messages(msgs):
    if not msgs:
        return "（没有新留言）"
    out = []
    for m in msgs:
        to = "所有人" if m["recipient"] == "all" else m["recipient"]
        out.append("#%d  %s → %s  %s\n%s" % (m["id"], m["sender"], to, m["created_at"], m["body"]))
    return "\n\n".join(out)


def fmt_overview(hub):
    parts = ["你的身份：%s" % hub.agent]
    parts.append("已连接过的 AI：" + "、".join("%s（%s）" % (a["name"], a["last_seen"]) for a in hub.agents()))
    msgs = hub.message_inbox()
    parts.append("—— 未读留言（%d）——\n%s" % (len(msgs), fmt_messages(msgs)))
    notes = hub.note_search(limit=15)
    parts.append("—— 最近更新的笔记（%d）——\n%s" % (len(notes), fmt_notes(notes)))
    return "\n\n".join(parts)


# ---- MCP 服务器 ----
INSTRUCTIONS = (
    "aihub 是这台电脑上多个 AI（Claude Code、Codex、DeepSeek Harness、Antigravity 等）共用的信息中转站。"
    "开始一项任务时先调用 hub_overview 看看其他 AI 留下的留言和笔记；"
    "得到值得其他 AI 知道的结论（用户偏好、项目背景、环境信息、做到一半的工作）时用 note_save 记下来；"
    "要交接或请另一个 AI 做事时用 message_send。不要存放密钥、密码等敏感信息。"
)

TOOLS = [
    {
        "name": "hub_overview",
        "description": "查看中转站概况：自己的未读留言（读后标记为已读）、最近更新的共享笔记、有哪些 AI 连接过。建议每次开始任务时调用。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "note_save",
        "description": "保存一条所有 AI 共享的笔记。key 相同则覆盖（append=true 时在原内容后追加）。用于记录用户偏好、项目背景、结论、进行中的工作等。不要存密钥。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "笔记的唯一名称，简短易懂，如「用户偏好」「博客项目/部署方式」"},
                "content": {"type": "string", "description": "笔记正文"},
                "tags": {"type": "string", "description": "可选，逗号分隔的标签"},
                "append": {"type": "boolean", "description": "true 则追加到已有笔记末尾而不是覆盖"},
            },
            "required": ["key", "content"],
        },
    },
    {
        "name": "note_get",
        "description": "按 key 读取一条共享笔记的完整内容。",
        "inputSchema": {
            "type": "object",
            "properties": {"key": {"type": "string"}},
            "required": ["key"],
        },
    },
    {
        "name": "note_search",
        "description": "搜索共享笔记（在名称、正文、标签中匹配，多个词用空格分隔且须同时命中）。不传 query 则按更新时间列出最近的笔记。返回摘要，完整内容用 note_get。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "关键词，可留空"},
                "tag": {"type": "string", "description": "可选，只看带此标签的笔记"},
                "limit": {"type": "integer", "description": "最多返回条数，默认 20"},
            },
        },
    },
    {
        "name": "note_delete",
        "description": "按 key 删除一条共享笔记（不可恢复）。",
        "inputSchema": {
            "type": "object",
            "properties": {"key": {"type": "string"}},
            "required": ["key"],
        },
    },
    {
        "name": "message_send",
        "description": "给另一个 AI（或用户）留言，对方下次查看收件箱时会看到。to 填对方名字（如 claude-code、codex、deepseek、antigravity、user），或填 all 发给所有人。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "收件人名字，或 all"},
                "body": {"type": "string", "description": "留言内容，写清背景，对方看不到你的对话"},
            },
            "required": ["to", "body"],
        },
    },
    {
        "name": "message_inbox",
        "description": "查看发给自己的留言。默认只返回未读并标记为已读；include_read=true 时连已读的一起返回。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_read": {"type": "boolean"},
                "limit": {"type": "integer", "description": "最多返回条数，默认 20"},
            },
        },
    },
]


def call_tool(hub, name, a):
    hub.touch()
    if name == "hub_overview":
        return fmt_overview(hub)
    if name == "note_save":
        return hub.note_save(a.get("key"), a.get("content"), a.get("tags", ""), bool(a.get("append")))
    if name == "note_get":
        return fmt_note(hub.note_get(a.get("key")))
    if name == "note_search":
        return fmt_notes(hub.note_search(a.get("query", ""), a.get("tag", ""), a.get("limit", 20)))
    if name == "note_delete":
        return hub.note_delete(a.get("key"))
    if name == "message_send":
        return hub.message_send(a.get("to"), a.get("body"))
    if name == "message_inbox":
        return fmt_messages(hub.message_inbox(bool(a.get("include_read")), a.get("limit", 20)))
    raise HubError("未知工具: %s" % name)


def serve_mcp(hub):
    out = sys.stdout.buffer

    def send(obj):
        out.write(json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n")
        out.flush()

    for raw in sys.stdin.buffer:
        raw = raw.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw.decode("utf-8"))
        except ValueError:
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue
        if not isinstance(req, dict) or "id" not in req:
            continue  # 通知，无需回复
        rid, method, params = req["id"], req.get("method"), req.get("params") or {}
        if method == "initialize":
            result = {
                "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "aihub", "version": VERSION},
                "instructions": INSTRUCTIONS,
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            try:
                text = call_tool(hub, params.get("name"), params.get("arguments") or {})
                result = {"content": [{"type": "text", "text": text}]}
            except Exception as e:  # 工具错误返回给模型，不中断服务
                result = {"content": [{"type": "text", "text": "出错：%s" % e}], "isError": True}
        else:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "Method not found: %s" % method}})
            continue
        send({"jsonrpc": "2.0", "id": rid, "result": result})


# ---- 命令行 ----
def read_text(value):
    if value is None or value == "-":
        return sys.stdin.read()
    return value


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    for stream in (sys.stdout, sys.stderr):  # Windows 控制台的编码不一定能显示所有字符，别因此崩掉
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    if argv[:1] == ["chat"]:  # 多 agent 工作群（本地网页），实现在 chat.py
        sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
        import chat
        return chat.main(argv[1:])
    if argv[:1] == ["setup"]:  # 扫描本机 agent 并接入中转站、安装 aihub 命令，实现在 onboard.py
        sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
        import onboard
        return onboard.main(argv[1:])
    p = argparse.ArgumentParser(prog="aihub", description="本机不同 AI 之间的信息中转站（共享笔记 + 留言箱）")
    p.add_argument("--as", dest="agent", default=os.environ.get("AIHUB_AGENT") or "user",
                   help="你的身份名（默认取环境变量 AIHUB_AGENT，否则为 user）")
    sub = p.add_subparsers(dest="cmd")

    sub.add_parser("overview", help="概况：未读留言 + 最近笔记（默认命令）")

    s = sub.add_parser("save", help="保存笔记：aihub save KEY [内容]，省略内容或写 - 则从标准输入读")
    s.add_argument("key")
    s.add_argument("content", nargs="?")
    s.add_argument("--tags", default="")
    s.add_argument("--append", action="store_true", help="追加而不是覆盖")

    s = sub.add_parser("get", help="读取一条笔记")
    s.add_argument("key")

    s = sub.add_parser("search", help="搜索笔记；不带关键词则列出最近的")
    s.add_argument("query", nargs="*")
    s.add_argument("--tag", default="")
    s.add_argument("--limit", type=int, default=20)

    s = sub.add_parser("rm", help="删除一条笔记")
    s.add_argument("key")

    s = sub.add_parser("send", help="留言：aihub send 收件人 [内容]，收件人写 all 发给所有人")
    s.add_argument("to")
    s.add_argument("body", nargs="?")

    s = sub.add_parser("inbox", help="查看收件箱（默认只看未读并标记已读）")
    s.add_argument("--all", action="store_true", help="包含已读")
    s.add_argument("--limit", type=int, default=20)

    sub.add_parser("agents", help="列出连接过的 AI")
    sub.add_parser("mcp", help="以 MCP 服务器方式运行（stdio）")
    sub.add_parser("chat", help="打开多 agent 工作群（本地网页）；aihub chat --help 查看选项")
    sub.add_parser("setup", help="扫描本机 agent 并接入中转站、安装 aihub 命令；aihub setup --help 查看选项")

    args = p.parse_args(argv)
    try:
        hub = Hub(args.agent)
        cmd = args.cmd or "overview"
        if cmd == "mcp":
            serve_mcp(hub)
        elif cmd == "overview":
            print(fmt_overview(hub))
        elif cmd == "save":
            print(hub.note_save(args.key, read_text(args.content), args.tags, args.append))
        elif cmd == "get":
            print(fmt_note(hub.note_get(args.key)))
        elif cmd == "search":
            print(fmt_notes(hub.note_search(" ".join(args.query), args.tag, args.limit)))
        elif cmd == "rm":
            print(hub.note_delete(args.key))
        elif cmd == "send":
            print(hub.message_send(args.to, read_text(args.body)))
        elif cmd == "inbox":
            print(fmt_messages(hub.message_inbox(args.all, args.limit)))
        elif cmd == "agents":
            for a in hub.agents():
                print("%s\t最后活动 %s" % (a["name"], a["last_seen"]))
    except HubError as e:
        print("出错：%s" % e, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
