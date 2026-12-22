"""Group chat use cases, with server-owned storage and session state."""
import json
import os
import queue
import re
import shutil
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime

import onboard

from . import agents
from .attachments import attachment_info, build_prompt
from .paths import DB_PATH, GROUPS_DIR, now
from .sessions import Sessions
from .storage import ChatStore

MENTION_RE = re.compile(r"(?<![A-Za-z0-9_@.])@([A-Za-z0-9_\-]+)(?::([^\s，。、；;,]+))?")
MODEL_TOKEN_RE = re.compile(r"[ \t]+([^\s，。、；;,@]+)")
FENCED_CODE_RE = re.compile(r"(?m)^[ \t]*(`{3,}|~{3,})[^\n]*\n[\s\S]*?(?:^[ \t]*\1[ \t]*$|\Z)")
INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
BLOCKQUOTE_RE = re.compile(r"(?m)^[ \t]*>.*$")
DEFAULT_AGENT_MAX_HOPS = 6


def strip_non_prose(text):
    """去掉围栏代码块、行内代码与引用行，避免把文档/代码/引用里的 @ 误判为 agent 互 @。"""
    cleaned = FENCED_CODE_RE.sub("", text or "")
    cleaned = INLINE_CODE_RE.sub("", cleaned)
    return BLOCKQUOTE_RE.sub("", cleaned)

NAME_RE = re.compile(r"^[A-Za-z0-9_\-]{1,32}$")
MAX_TODO_LEN = 2000
MAX_SETTINGS_BYTES = 64 * 1024
MAX_ATTACHMENTS = 20
HISTORY_PAGE = 60


def msg_view(m):
    """把库里的 attachments / meta（JSON 文本）还原成列表和字典。"""
    if m is not None:
        try:
            atts = json.loads(m.get("attachments") or "[]")
        except ValueError:
            atts = []
        m["attachments"] = atts if isinstance(atts, list) else []
        try:
            meta = json.loads(m.get("meta") or "{}")
        except ValueError:
            meta = {}
        m["meta"] = meta if isinstance(meta, dict) else {}
    return m



class ChatService:
    def __init__(self, path=DB_PATH, groups_dir=GROUPS_DIR, discovered=None, run_turn=agents.run_turn):
        self.db = ChatStore(path)
        self.groups_dir = groups_dir
        self.sessions = Sessions(self, run_turn)
        self._agents = discovered or {}
        self._agents_lock = threading.Lock()
        self._scan_lock = threading.Lock()
        self._ping_locks = {agent_id: threading.Lock() for agent_id in onboard.HUB_NAMES}
        self._link_lock = threading.Lock()
        self._dispatch_lock = threading.RLock()
        self._clients = set()
        self._clients_lock = threading.Lock()
        self._closed = False

    def get_agents(self):
        with self._agents_lock:
            return dict(self._agents)

    def rescan(self):
        with self._scan_lock:
            discovered = agents.scan_agents()
            with self._agents_lock:
                self._agents = discovered
                return dict(discovered)

    @contextmanager
    def subscribe(self):
        client = queue.Queue(maxsize=256)
        with self._clients_lock:
            if self._closed:
                client.put_nowait(None)
            else:
                self._clients.add(client)
        try:
            yield client
        finally:
            with self._clients_lock:
                self._clients.discard(client)

    def broadcast(self, event):
        data = json.dumps(event, ensure_ascii=False)
        with self._clients_lock:
            for client in list(self._clients):
                try:
                    client.put_nowait(data)
                except queue.Full:
                    self._disconnect(client)

    def _disconnect(self, client):
        self._clients.discard(client)
        while True:
            try:
                client.get_nowait()
            except queue.Empty:
                break
        client.put_nowait(None)

    def disconnect_clients(self):
        with self._clients_lock:
            self._closed = True
            for client in list(self._clients):
                self._disconnect(client)

    def close(self):
        self.disconnect_clients()
        self.sessions.close()
        self.db.close()

    def get_group(self, gid):
        return self.db.one("SELECT * FROM gc_groups WHERE id = ?", (gid,))

    def get_member(self, member_id):
        return self.db.one("SELECT * FROM gc_members WHERE id = ?", (member_id,))

    def member_view(self, member, status=None):
        if status is None:
            status = self.sessions.status(member["id"])
        return dict(
            member,
            state=status.get("state", "idle"),
            queued=status.get("queued", 0),
            activity=status.get("activity", ""),
            trigger_id=status.get("trigger_id"),
            started_at=status.get("started_at") or "",
            started_ts=status.get("started_ts"),
            stream_text=status.get("stream_text") or "",
            trace=status.get("trace") or [],
            trace_total=status.get("trace_total") or len(status.get("trace") or []),
        )

    def push_member(self, member_id, status=None):
        member = self.get_member(member_id)
        if member:
            self.broadcast({"type": "member", "group_id": member["group_id"],
                            "member": self.member_view(member, status)})

    def save_session(self, member_id, session_id):
        self.db.x("UPDATE gc_members SET session_id = ? WHERE id = ?", (session_id, member_id))
        self.push_member(member_id)

    def clear_session(self, member_id):
        self.db.x("UPDATE gc_members SET session_id = NULL WHERE id = ?", (member_id,))
        self.push_member(member_id)

    def reset_member_session(self, member_id):
        """清空成员已保存的 session_id，下次发消息时自动开启新会话。"""
        with self._dispatch_lock:
            m = self.db.one("SELECT * FROM gc_members WHERE id = ?", (member_id,))
            if not m:
                raise ValueError("成员不存在")
            if self.sessions.status(member_id):
                raise ValueError("%s 正在工作，请等它空闲或先停止后再重置会话" % m["name"])
            had_session = bool(m["session_id"])
            if had_session:
                self.db.x("UPDATE gc_members SET session_id = NULL WHERE id = ?", (member_id,))
                notice = self._post_system(m["group_id"], "已重置 @%s 的会话，下次发消息将开启新会话" % m["name"])
            else:
                notice = self._post_system(m["group_id"], "@%s 当前还没有已保存的会话，下次发消息会直接开启新会话" % m["name"])
            self.push_member(member_id)
            mem = self.member_view(self.db.one("SELECT * FROM gc_members WHERE id = ?", (member_id,)))
            return dict(notice, ok=True, member=mem, had_session=had_session)

    def build_recovery_prompt(self, group, member, trigger_id, hop=0):
        """旧会话彻底失效后，携带近期群聊上下文构造新会话重试提示词。"""
        trigger = msg_view(self.db.one("SELECT * FROM gc_messages WHERE id = ? AND group_id = ?", (trigger_id, group["id"])))
        if not trigger:
            return None
        quoted = (
            msg_view(self.db.one("SELECT * FROM gc_messages WHERE id = ? AND group_id = ?", (trigger["reply_to"], group["id"])))
            if trigger.get("reply_to") else None
        )
        all_members = self.db.q("SELECT * FROM gc_members WHERE group_id = ?", (group["id"],))
        _, max_hops = self._agent_mention_policy()
        recent = self.db.q(
            "SELECT id, sender, kind, body, created_at FROM gc_messages "
            "WHERE group_id = ? AND id < ? AND kind IN ('user', 'agent') "
            "ORDER BY id DESC LIMIT 12",
            (group["id"], trigger_id),
        )
        recent.reverse()
        fresh_member = dict(member, session_id=None)
        base = build_prompt(group, fresh_member, trigger, quoted, all_members, hop=hop, max_hops=max_hops)
        if not recent:
            return base
        lines, budget = [], 12000
        for r in recent:
            body = (r["body"] or "").strip()
            if not body:
                continue
            if len(body) > 1500:
                body = body[:1500] + "…（已截断）"
            entry = "[#%d %s %s]\n%s" % (r["id"], r["sender"], (r["created_at"] or "")[11:16], body)
            if budget - len(entry) < 0 and lines:
                break
            lines.append(entry)
            budget -= len(entry)
        if not lines:
            return base
        recap = (
            "（注意：你之前的底层会话因上游账号/会话失效已无法恢复，系统已自动为你开启新会话。"
            "以下是本群最近的聊天记录摘要供你衔接上下文，请继续直接响应最后这条消息：）\n\n"
            + "\n\n---\n\n".join(lines)
        )
        return recap + "\n\n" + base

    def _insert_message(self, group_id, sender, kind, body, reply_to=None, attachments=None, meta=None):
        mid = self.db.x(
            "INSERT INTO gc_messages(group_id, sender, kind, body, reply_to, created_at, attachments, meta) VALUES(?,?,?,?,?,?,?,?)",
            (group_id, sender, kind, body, reply_to, now(),
             json.dumps(attachments, ensure_ascii=False) if attachments else None,
             json.dumps(meta, ensure_ascii=False) if meta else None),
        )
        return msg_view(self.db.one("SELECT * FROM gc_messages WHERE id = ?", (mid,)))

    def _push_message(self, msg):
        self.broadcast({"type": "message", "group_id": msg["group_id"], "message": msg})

    def post_message(self, group_id, sender, kind, body, reply_to=None, meta=None):
        with self.db.transaction():
            if not self.get_group(group_id):
                return  # 群已删除，丢弃此前启动的任务输出。
            msg = self._insert_message(group_id, sender, kind, body, reply_to, meta=meta)
        self._push_message(msg)
        return msg

    def _agent_mention_policy(self):
        settings = self.get_settings()
        enabled = settings.get("agentMention", True) is not False
        try:
            max_hops = int(settings.get("agentMaxHops", DEFAULT_AGENT_MAX_HOPS))
        except (TypeError, ValueError):
            max_hops = DEFAULT_AGENT_MAX_HOPS
        return enabled, max(1, min(50, max_hops))

    def _find_agent_targets(self, group_id, sender_name, body):
        """在 agent 回复的正文中匹配群内其他已有成员的 @ 提及（不新建成员、不匹配自己）。"""
        members = {m["name"].lower(): m for m in self.db.q("SELECT * FROM gc_members WHERE group_id = ?", (group_id,))}
        self_key = (sender_name or "").lower()
        targets, seen = [], set()
        for m in MENTION_RE.finditer(strip_non_prose(body)):
            if m.group(2):
                continue
            key = m.group(1).lower()
            if key == self_key or key in seen or key not in members:
                continue
            seen.add(key)
            targets.append(members[key])
        return targets

    def post_agent_reply(self, group_id, member, body, reply_to=None, hop=0):
        """写入 agent 回复；若正文中 @ 了群内其他已有成员，按防循环上限自动转发接力。"""
        with self._dispatch_lock:
            group = self.get_group(group_id)
            if not group:
                return None
            enabled, max_hops = self._agent_mention_policy()
            targets = self._find_agent_targets(group_id, member["name"], body) if enabled else []
            next_hop = hop + 1
            hit_limit = bool(targets) and next_hop > max_hops
            forward = [] if hit_limit else targets
            meta = {}
            if hop > 0:
                meta["hop"] = hop
            if forward:
                meta["forwarded_to"] = [t["name"] for t in forward]
            with self.db.transaction():
                msg = self._insert_message(group_id, member["name"], "agent", body, reply_to, meta=meta or None)
                limit_notice = None
                if hit_limit:
                    who = "、".join("@" + t["name"] for t in targets)
                    limit_notice = self._insert_message(
                        group_id, "system", "system",
                        "已达到连续 Agent 互 @ 上限（%d 轮），未继续转发给 %s（可手动回复继续，或在设置中调整上限）" % (max_hops, who),
                        msg["id"],
                    )
            self._push_message(msg)
            if limit_notice:
                self._push_message(limit_notice)
            if forward:
                all_members = self.db.q("SELECT * FROM gc_members WHERE group_id = ?", (group_id,))
                for t in forward:
                    self.sessions.submit(
                        t["id"],
                        build_prompt(group, t, msg, None, all_members, hop=next_hop, max_hops=max_hops),
                        msg["id"],
                        hop=next_hop,
                    )
            return msg

    def _create_member(self, group_id, agent_id, model, custom_name=None):
        rows = self.db.q("SELECT name, agent FROM gc_members WHERE group_id = ?", (group_id,))
        names = {row["name"] for row in rows}
        if custom_name is not None:
            name = str(custom_name).strip().lstrip("@").lower()
            if not NAME_RE.match(name):
                raise ValueError("名字只能用字母、数字、下划线和短横线，1～32 个字符")
            if name in names:
                raise ValueError("群里已经有叫 %s 的成员了" % name)
        else:
            prefix = agent_id + "-"
            # 已移除成员的名字还留在历史消息里；自动编号时一并避开，免得旧消息被算到新成员头上
            used = names | {row["sender"] for row in self.db.q(
                "SELECT DISTINCT sender FROM gc_messages WHERE group_id = ? AND kind = 'agent'", (group_id,))}
            suffixes = [name[len(prefix):] for name in used if name.startswith(prefix)]
            number = max((int(suffix) for suffix in suffixes if suffix.isdecimal()), default=0) + 1
            while "%s-%d" % (agent_id, number) in used:
                number += 1
            name = "%s-%d" % (agent_id, number)
        mid = self.db.x("INSERT INTO gc_members(group_id, name, agent, model, created_at) VALUES(?,?,?,?,?)",
                        (group_id, name, agent_id, model, now()))
        return self.get_member(mid)

    def _run_new_command(self, group_id, body, available):
        """处理 /new <agent-type> [model] [name] 命令：按指定类型、模型与名字新建群成员。"""
        tokens = body.split()
        if len(tokens) < 2 or len(tokens) > 4:
            raise ValueError("用法：/new <agent类型> [模型] [名字]，例如 /new claude opus reviewer（模型填 default 或 - 用默认模型）")
        raw_agent, _, explicit_model = tokens[1].lstrip("@").partition(":")
        agent_key = raw_agent.lower()
        agent = available.get(agents.ALIASES.get(agent_key, agent_key))
        if not agent:
            known = " / ".join(available.keys()) or "无可用 agent"
            raise ValueError("找不到 agent 类型「%s」（可用：%s）" % (raw_agent, known))

        def parse_model(token):
            if token.lower() in ("default", "-"):
                return None
            resolved = agents.resolve_model(agent, token)
            if resolved:
                return resolved
            if agent["free_model"]:
                return token
            raise ValueError("%s 没有模型「%s」" % (agent["label"], token))

        model, custom_name = None, None
        rest = tokens[2:]
        if explicit_model:
            if len(rest) > 1:
                raise ValueError("用法：/new <agent>:<模型> [名字]，或 /new <agent> <模型> <名字>")
            model = parse_model(explicit_model)
            if rest and rest[0] != "-":
                custom_name = rest[0]
        elif len(rest) == 1:
            tok = rest[0]
            if tok.lower() in ("default", "-"):
                model = None
            else:
                resolved = agents.resolve_model(agent, tok)
                if resolved:
                    model = resolved
                elif "/" in tok and agent["free_model"]:
                    model = tok
                else:
                    custom_name = tok
        elif len(rest) == 2:
            model = parse_model(rest[0])
            if rest[1] != "-":
                custom_name = rest[1]

        with self.db.transaction():
            mem = self._create_member(group_id, agent["id"], model, custom_name=custom_name)
            model_label = (mem["model"] or agent.get("default") or "默认模型").split("/")[-1]
            notice = self._insert_message(
                group_id, "system", "system",
                "已添加成员 @%s（%s · %s），可以直接 @%s 派活" % (mem["name"], agent["label"], model_label, mem["name"]),
            )
        self.push_member(mem["id"])
        self._push_message(notice)
        return dict(notice, member=self.member_view(mem))

    def _run_slash_command(self, group_id, body, available):
        """处理群聊斜杠命令：/new /rename /reset /remove /stop /members /todo /help。"""
        cmd, _, rest = body.partition(" ")
        cmd, rest = cmd.lower(), rest.strip()
        if cmd == "/new":
            return self._run_new_command(group_id, body, available)
        if cmd == "/rename":
            tokens = rest.split()
            if len(tokens) != 2:
                raise ValueError("用法：/rename <旧成员名> <新名字>，例如 /rename claude-1 reviewer")
            old_key = tokens[0].lstrip("@").lower()
            target = self.db.one("SELECT * FROM gc_members WHERE group_id = ? AND lower(name) = ?", (group_id, old_key))
            if not target:
                raise ValueError("群里没有叫 %s 的成员" % tokens[0].lstrip("@"))
            mem = self.rename_member(target["id"], tokens[1])
            return {"ok": True, "member": mem}
        if cmd == "/reset":
            tokens = rest.split()
            if len(tokens) != 1:
                raise ValueError("用法：/reset <成员名>，例如 /reset claude-1")
            key = tokens[0].lstrip("@").lower()
            target = self.db.one("SELECT * FROM gc_members WHERE group_id = ? AND lower(name) = ?", (group_id, key))
            if not target:
                raise ValueError("群里没有叫 %s 的成员" % tokens[0].lstrip("@"))
            return self.reset_member_session(target["id"])
        if cmd == "/remove":
            tokens = rest.split()
            if len(tokens) != 1:
                raise ValueError("用法：/remove <成员名>，例如 /remove claude-1")
            key = tokens[0].lstrip("@").lower()
            target = self.db.one("SELECT * FROM gc_members WHERE group_id = ? AND lower(name) = ?", (group_id, key))
            if not target:
                raise ValueError("群里没有叫 %s 的成员" % tokens[0].lstrip("@"))
            return self.remove_member(target["id"])
        if cmd == "/stop":
            tokens = rest.split()
            if len(tokens) > 1:
                raise ValueError("用法：/stop [成员名|all]")
            members = self.db.q("SELECT * FROM gc_members WHERE group_id = ? ORDER BY id", (group_id,))
            if not tokens or tokens[0].lower() == "all":
                active = [m for m in members if self.sessions.status(m["id"])]
                if not active:
                    notice = self._post_system(group_id, "当前没有正在运行或排队的成员")
                    return dict(notice, stopped=[])
                for m in active:
                    self.sessions.stop(m["id"])
                notice = self._post_system(group_id, "已请求停止：" + "、".join("@" + m["name"] for m in active))
                return dict(notice, stopped=[m["name"] for m in active])
            key = tokens[0].lstrip("@").lower()
            target = next((m for m in members if m["name"].lower() == key), None)
            if not target:
                raise ValueError("群里没有叫 %s 的成员" % tokens[0].lstrip("@"))
            if not self.sessions.status(target["id"]):
                notice = self._post_system(group_id, "@%s 当前不在工作中" % target["name"])
                return dict(notice, stopped=[])
            self.sessions.stop(target["id"])
            notice = self._post_system(group_id, "已请求停止 @%s" % target["name"])
            return dict(notice, stopped=[target["name"]])
        if cmd == "/members":
            members = [self.member_view(m) for m in self.db.q("SELECT * FROM gc_members WHERE group_id = ? ORDER BY id", (group_id,))]
            if not members:
                text = "当前群里还没有成员，可以用 /new <agent> [model] [name] 或直接 @agent 添加"
            else:
                state_zh = {"running": "工作中", "queued": "排队中", "idle": "空闲"}
                lines = []
                for m in members:
                    agent = available.get(m["agent"]) or {}
                    model = (m["model"] or agent.get("default") or "默认模型").split("/")[-1]
                    lines.append("@%s（%s · %s · %s）" % (m["name"], m["agent"], model, state_zh.get(m["state"], m["state"])))
                text = "群成员（%d）：" % len(members) + "；".join(lines)
            notice = self._post_system(group_id, text)
            return dict(notice, members=members)
        if cmd == "/todo":
            if not rest:
                raise ValueError("用法：/todo <待办内容>")
            todo = self.save_todo(None, {"text": rest})
            notice = self._post_system(group_id, "已添加待办：%s" % todo["text"])
            return dict(notice, todo=todo)
        if cmd == "/help":
            notice = self._post_system(
                group_id,
                "可用命令：/new <agent> [model] [name] 新建成员 · /rename <旧名> <新名> 改名 · "
                "/reset <成员名> 重置会话 · /remove <成员名> 移出本群 · /stop [成员名|all] 停止任务 · /members 查看群成员 · "
                "/todo <内容> 添加待办 · /help 查看帮助",
            )
            return notice
        raise ValueError("未知命令：%s" % cmd)

    def _post_system(self, group_id, text):
        with self.db.transaction():
            notice = self._insert_message(group_id, "system", "system", text)
        self._push_message(notice)
        return notice

    def rename_member(self, member_id, new_name):
        """改群成员的名字。名字要能被 @ 提及（字母、数字、_、-），群内不能重名；
        成员工作中不能改（否则它这一轮的回复会落在旧名字下）。历史消息的发送者一并改掉。"""
        with self._dispatch_lock:
            m = self.db.one("SELECT * FROM gc_members WHERE id = ?", (member_id,))
            if not m:
                raise ValueError("成员不存在")
            new = str(new_name or "").strip().lstrip("@").lower()
            if not NAME_RE.match(new):
                raise ValueError("名字只能用字母、数字、下划线和短横线，1～32 个字符")
            old = m["name"]
            if new == old:
                return self.member_view(m)
            if self.sessions.status(member_id):
                raise ValueError("%s 正在工作，等它空闲了再改名" % old)
            if self.db.one("SELECT id FROM gc_members WHERE group_id = ? AND name = ?", (m["group_id"], new)):
                raise ValueError("群里已经有叫 %s 的成员了" % new)
            with self.db.transaction():
                self.db.x("UPDATE gc_members SET name = ? WHERE id = ?", (new, member_id))
                self.db.x("UPDATE gc_messages SET sender = ? WHERE group_id = ? AND sender = ? AND kind NOT IN ('user', 'system')",
                     (new, m["group_id"], old))
            self.post_message(m["group_id"], "system", "system", "%s 已改名为 %s" % (old, new))
            mem = self.db.one("SELECT * FROM gc_members WHERE id = ?", (member_id,))
            self.broadcast({"type": "member_renamed", "group_id": m["group_id"], "old": old, "member": self.member_view(mem)})
            return self.member_view(mem)

    def remove_member(self, member_id):
        """把成员移出工作群。工作中或排队中不能移（先停止或等它空闲），免得这一轮的回复没了着落。
        历史消息原样保留；它在原 agent 应用里的会话和工作目录里的文件都不动。"""
        with self._dispatch_lock:
            m = self.db.one("SELECT * FROM gc_members WHERE id = ?", (member_id,))
            if not m:
                raise ValueError("成员不存在")
            if self.sessions.status(member_id):
                raise ValueError("%s 正在工作，请等它空闲或先停止后再移除" % m["name"])
            with self.db.transaction():
                self.db.x("DELETE FROM gc_members WHERE id = ?", (member_id,))
                notice = self._insert_message(
                    m["group_id"], "system", "system",
                    "已将 %s 移出本群（历史消息保留，它自己的会话不受影响）" % m["name"])
            self.broadcast({"type": "member_removed", "group_id": m["group_id"], "member_id": member_id, "name": m["name"]})
            self._push_message(notice)
            return dict(notice, ok=True, removed=m["name"])

    def _parse_mentions(self, group_id, body, available):
        """@已有成员名 → 该成员的会话；@agent类型[ 模型] → 新建一个成员（新会话）。
        返回改写后的正文、目标成员、新成员 ID 和提示。"""
        members = {m["name"]: m for m in self.db.q("SELECT * FROM gc_members WHERE group_id = ?", (group_id,))}
        out, pos, targets, created, notes = [], 0, [], [], []
        for m in MENTION_RE.finditer(body):
            if m.start() < pos:
                continue
            name, explicit, end = m.group(1).lower(), m.group(2), m.end()
            if name in members and not explicit:
                mem = members[name]
            else:
                agent = available.get(agents.ALIASES.get(name, name))
                if not agent:
                    notes.append("没有叫 @%s 的成员或 agent，这个 @ 没有转发" % m.group(1))
                    continue
                model = None
                if explicit:
                    model = agents.resolve_model(agent, explicit) or (explicit if agent["free_model"] else None)
                    if not model:
                        notes.append("%s 没有模型「%s」，改用默认模型" % (agent["label"], explicit))
                else:
                    mm = MODEL_TOKEN_RE.match(body, end)
                    found = mm and agents.resolve_model(agent, mm.group(1))
                    if found:
                        model, end = found, mm.end()
                mem = self._create_member(group_id, agent["id"], model)
                created.append(mem["id"])
                members[mem["name"]] = mem
            out += [body[pos:m.start()], "@" + mem["name"]]
            pos = end
            if all(t["id"] != mem["id"] for t in targets):
                targets.append(mem)
        out.append(body[pos:])
        return "".join(out), targets, created, notes

    def reply_fallback_targets(self, group_id, quoted):
        """回复消息且正文里没写 @ 时，沿引用链找出对应的已有群成员（旧模型）。"""
        if not quoted:
            return []
        members = {m["name"].lower(): m for m in self.db.q("SELECT * FROM gc_members WHERE group_id = ?", (group_id,))}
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
            cur = msg_view(self.db.one("SELECT * FROM gc_messages WHERE id = ? AND group_id = ?", (rid, group_id))) if rid else None
        return []

    def send_user_message(self, group_id, body, reply_to, attachments=None):
        with self._dispatch_lock:
            group = self.get_group(group_id)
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
            available = self.get_agents()
            if not atts and re.match(r"^/(?:new|rename|reset|remove|stop|members|todo|help)(?:\s|$)", body, re.IGNORECASE):
                return self._run_slash_command(group_id, body, available)
            quoted = msg_view(self.db.one("SELECT * FROM gc_messages WHERE id = ? AND group_id = ?", (reply_to, group_id))) if reply_to else None
            with self.db.transaction():
                body, targets, created, notes = self._parse_mentions(group_id, body, available)
                if quoted and not targets:
                    targets = self.reply_fallback_targets(group_id, quoted)
                msg = self._insert_message(group_id, "user", "user", body, quoted["id"] if quoted else None, atts)
                if not targets and not notes:
                    notes.append("这条消息没有 @任何人，也不是回复某个 agent，所以只留在群里、没有转发")
                notices = [self._insert_message(group_id, "system", "system", note, msg["id"]) for note in notes]
            for member_id in created:
                self.push_member(member_id)
            self._push_message(msg)
            for notice in notices:
                self._push_message(notice)
            all_members = self.db.q("SELECT * FROM gc_members WHERE group_id = ?", (group_id,))
            for t in targets:
                self.sessions.submit(t["id"], build_prompt(group, t, msg, quoted, all_members), msg["id"])
            return msg

    def recall_message(self, message_id):
        """撤回一条用户或 agent 消息：原位转为系统撤回提示，并取消由该消息触发的运行中/排队中任务。"""
        with self._dispatch_lock:
            row = self.db.one("SELECT * FROM gc_messages WHERE id = ?", (message_id,))
            if not row:
                raise ValueError("消息不存在")
            if row["kind"] == "system":
                raise ValueError("系统提示不能撤回")
            cancelled_ids = self.sessions.cancel_trigger(message_id)
            cancelled_names = []
            for mid in cancelled_ids:
                m = self.db.one("SELECT name FROM gc_members WHERE id = ?", (mid,))
                if m:
                    cancelled_names.append(m["name"])
            if row["kind"] == "user":
                text = "你撤回了一条消息"
            else:
                text = "已撤回 %s 的一条消息" % row["sender"]
            if cancelled_names:
                text += "（已取消 %s）" % "、".join("@" + n for n in cancelled_names)
            with self.db.transaction():
                self.db.x(
                    "UPDATE gc_messages SET sender = 'system', kind = 'system', body = ?, attachments = NULL, meta = NULL WHERE id = ?",
                    (text, message_id),
                )
                updated = msg_view(self.db.one("SELECT * FROM gc_messages WHERE id = ?", (message_id,)))
            self.broadcast({"type": "message_recalled", "group_id": row["group_id"], "message": updated})
            return {
                "ok": True,
                "message": updated,
                "original_body": row["body"],
                "original_kind": row["kind"],
                "cancelled": cancelled_names,
            }

    def create_group(self, name, cwd, perm):
        name = (name or "").strip()
        if not name:
            raise ValueError("群名不能为空")
        cwd = (cwd or "").strip()
        if cwd:
            cwd = os.path.abspath(os.path.expanduser(cwd))
        else:
            cwd = os.path.join(self.groups_dir, re.sub(r'[\\/:*?"<>|\s]+', "-", name).strip("-.") or "group")
        os.makedirs(cwd, exist_ok=True)
        gid = self.db.x("INSERT INTO gc_groups(name, cwd, perm, created_at) VALUES(?,?,?,?)",
                   (name, cwd, "full" if perm == "full" else "standard", now()))
        self.broadcast({"type": "groups"})
        return self.get_group(gid)

    def delete_group(self, gid):
        with self._dispatch_lock:
            with self.db.transaction():
                members = self.db.q("SELECT id FROM gc_members WHERE group_id = ?", (gid,))
                self.db.x("DELETE FROM gc_messages WHERE group_id = ?", (gid,))
                self.db.x("DELETE FROM gc_members WHERE group_id = ?", (gid,))
                self.db.x("DELETE FROM gc_groups WHERE id = ?", (gid,))
            for member in members:
                self.sessions.stop(member["id"])
            self.broadcast({"type": "groups"})
        return {"ok": True}

    # ───────────────────────── 待办事项（侧栏，全局一份）─────────────────────────

    def list_todos(self):
        return self.db.q("SELECT * FROM gc_todos WHERE done = 0 ORDER BY id")

    def todo_calendar(self, params):
        """按月份汇总已完成待办（按完成时间归入对应日期，不含已取消完成的记录）。"""
        def one(k, d=""):
            return (params.get(k) or [d])[0].strip()
        month = one("month")
        if not re.match(r"^\d{4}-(0[1-9]|1[0-2])$", month):
            month = now()[:7]
        where = [
            "l.action = 'done'",
            "l.created_at >= ?",
            "l.created_at <= ?",
            "NOT EXISTS (SELECT 1 FROM gc_todo_log l2 "
            "WHERE l2.todo_id = l.todo_id AND l2.id > l.id AND l2.action IN ('done', 'undone'))",
        ]
        args = [month + "-01 00:00:00", month + "-31 23:59:59"]
        for term in one("q").split():
            like = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where.append("l.text LIKE ? ESCAPE '\\'")
            args.append(like)
        rows = self.db.q(
            "SELECT l.id, l.todo_id, l.text, l.created_at FROM gc_todo_log l WHERE "
            + " AND ".join(where) + " ORDER BY l.created_at ASC, l.id ASC",
            args,
        )
        days = {}
        for r in rows:
            day = r["created_at"][:10]
            days.setdefault(day, []).append({
                "id": r["id"],
                "todo_id": r["todo_id"],
                "text": r["text"],
                "completed_at": r["created_at"],
                "time": r["created_at"][11:16],
            })
        return {"month": month, "days": days, "total": len(rows)}

    def log_todo(self, todo_id, action, text, old_text=None, stamp=None):
        """待办历史：add 新建 / edit 修改 / done 完成 / undone 取消完成 / delete 删除。"""
        self.db.x("INSERT INTO gc_todo_log(todo_id, action, text, old_text, created_at) VALUES(?,?,?,?,?)",
             (todo_id, action, text, old_text, stamp or now()))

    def todo_history(self, params):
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
        total = self.db.one("SELECT COUNT(*) AS n FROM gc_todo_log" + cond, args)["n"]
        items = self.db.q("SELECT * FROM gc_todo_log" + cond + " ORDER BY id DESC LIMIT ? OFFSET ?", args + [limit, offset])
        return {"items": items, "total": total}

    def save_todo(self, todo_id, body):
        """todo_id 为 None 则新建；否则按 body 里给出的 text / done 更新。"""
        text = body.get("text")
        if text is not None:
            text = " ".join(str(text).split())[:MAX_TODO_LEN]
            if not text:
                raise ValueError("待办内容不能为空")
        with self.db.transaction():
            if todo_id is None:
                if text is None:
                    raise ValueError("待办内容不能为空")
                todo_id = self.db.x("INSERT INTO gc_todos(text, done, created_at, updated_at) VALUES(?,?,?,?)",
                               (text, 1 if body.get("done") else 0, now(), now()))
                self.log_todo(todo_id, "add", text)
            else:
                old = self.db.one("SELECT * FROM gc_todos WHERE id = ?", (todo_id,))
                if not old:
                    raise ValueError("这条待办已经不存在了")
                if text is not None and text != old["text"]:
                    self.db.x("UPDATE gc_todos SET text = ?, updated_at = ? WHERE id = ?", (text, now(), todo_id))
                    self.log_todo(todo_id, "edit", text, old["text"])
                if "done" in body and bool(body["done"]) != bool(old["done"]):
                    self.db.x("UPDATE gc_todos SET done = ?, updated_at = ? WHERE id = ?", (1 if body["done"] else 0, now(), todo_id))
                    self.log_todo(todo_id, "done" if body["done"] else "undone", text if text is not None else old["text"])
        self.broadcast({"type": "todos"})
        return self.db.one("SELECT * FROM gc_todos WHERE id = ?", (todo_id,))

    def delete_todo(self, todo_id):
        with self.db.transaction():
            old = self.db.one("SELECT * FROM gc_todos WHERE id = ?", (todo_id,))
            if old:
                self.log_todo(todo_id, "delete", old["text"])
            self.db.x("DELETE FROM gc_todos WHERE id = ?", (todo_id,))
        self.broadcast({"type": "todos"})
        return {"ok": True}

    def group_summaries(self):
        groups = self.db.q("SELECT * FROM gc_groups ORDER BY (archived_at IS NOT NULL), "
                      "(pinned_at IS NOT NULL) DESC, pinned_at DESC, id DESC")
        members = self.db.q("SELECT id, group_id, agent FROM gc_members")
        last_rows = self.db.q(
            "SELECT group_id, MAX(id) AS last_msg_id, "
            "MAX(CASE WHEN kind != 'user' THEN id ELSE 0 END) AS last_other_id "
            "FROM gc_messages GROUP BY group_id"
        )
        last_by_g = {r["group_id"]: r for r in last_rows}
        run_by_g, queue_by_g = {}, {}
        for m in members:
            st = (self.sessions.status(m["id"])).get("state", "idle")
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

    def group_detail(self, gid):
        group = self.get_group(gid)
        if not group:
            raise ValueError("群不存在")
        members = [self.member_view(m) for m in self.db.q("SELECT * FROM gc_members WHERE group_id = ? ORDER BY id", (gid,))]
        messages = [msg_view(m) for m in self.db.q("SELECT * FROM gc_messages WHERE group_id = ? ORDER BY id", (gid,))]
        return {"group": group, "members": members, "messages": messages}

    def update_group(self, gid, body):
        """改群：名字、权限、置顶、归档、隐藏。归档的群自动取消置顶。"""
        with self.db.transaction():
            group = self.get_group(gid)
            if not group:
                raise ValueError("群不存在")
            if body.get("perm") in ("standard", "full"):
                self.db.x("UPDATE gc_groups SET perm = ? WHERE id = ?", (body["perm"], gid))
            if "name" in body:
                name = " ".join(str(body.get("name") or "").split())[:80]
                if not name:
                    raise ValueError("群名不能为空")
                self.db.x("UPDATE gc_groups SET name = ? WHERE id = ?", (name, gid))
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
            if "pinned" in body:
                self.db.x("UPDATE gc_groups SET pinned_at = ? WHERE id = ?", (stamp if body["pinned"] else None, gid))
            if "archived" in body:
                if body["archived"]:
                    self.db.x("UPDATE gc_groups SET archived_at = ?, pinned_at = NULL WHERE id = ?", (stamp, gid))
                else:
                    self.db.x("UPDATE gc_groups SET archived_at = NULL WHERE id = ?", (gid,))
            if "hidden" in body:
                self.db.x("UPDATE gc_groups SET hidden_at = ? WHERE id = ?", (stamp if body["hidden"] else None, gid))
        self.broadcast({"type": "groups"})
        return self.get_group(gid) or {}

    # ───────────────────────── 本机 agent 连通与检查 ─────────────────────────

    def link_agent(self, agent_id):
        """把 aihub 中转站接到这个 agent 上（网页里的「接入」按钮）。"""
        agent = self.get_agents().get(agent_id)
        if not agent:
            raise ValueError("本机找不到 %s，请先重新扫描" % agent_id)
        try:
            with self._link_lock:
                detail = onboard.link(agent_id, agent["bin"])
        except (onboard.SetupError, OSError) as e:
            raise ValueError("%s 接入失败：%s" % (agent["label"], e))
        ok, how = onboard.hub_link(agent_id)
        return {"id": agent_id, "hub_ok": ok, "hub_detail": how, "detail": detail}

    def is_first_run(self):
        """新用户：还没建过任何工作群，也没走完（或跳过）首次引导。"""
        if self.db.one("SELECT key FROM gc_settings WHERE key = 'onboarded'"):
            return False
        return not self.db.one("SELECT id FROM gc_groups LIMIT 1")

    def check_agents(self):
        """不花模型额度的静态检查：程序在不在、版本、模型、有没有接到中转站。"""
        seen = {r["name"]: r["last_seen"] for r in self.db.q("SELECT name, last_seen FROM agents")} \
            if self.db.one("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'agents'") else {}
        out = []
        for a in self.get_agents().values():
            rc, ver, err = agents.run_quiet([a["bin"], "--version"], 15)
            linked, how = onboard.hub_link(a["id"])
            hub_name = onboard.HUB_NAMES.get(a["id"], a["id"])
            out.append({
                "id": a["id"], "label": a["label"], "bin": a["bin"],
                "version": (ver.splitlines() or [""])[-1][:80] if rc == 0 else "",
                "version_error": "" if rc == 0 else (err or ver or "退出码 %s" % rc)[-200:],
                "models": len(a["models"]), "default": a["default"] or "",
                "hub_ok": linked, "hub_detail": how, "hub_name": hub_name, "hub_last_seen": seen.get(hub_name, ""),
                "members": self.db.one("SELECT COUNT(*) AS n FROM gc_members WHERE agent = ?", (a["id"],))["n"],
            })
        return out

    def ping_agent(self, agent_id):
        """真的让 agent 回一句话（会用掉一点模型额度）。在临时目录里跑，不进任何工作群。"""
        agent = self.get_agents().get(agent_id)
        if not agent:
            raise ValueError("本机找不到 %s，请先重新扫描" % agent_id)
        lock = self._ping_locks.get(agent_id)
        if lock is None:
            raise ValueError("不支持的 agent 类型：%s" % agent_id)
        if not lock.acquire(blocking=False):
            raise ValueError("%s 的连通测试还在跑，稍等" % agent["label"])
        cwd = None
        try:
            cwd = tempfile.mkdtemp(prefix="aihub-ping-")
            t0 = datetime.now()
            rc, out, err = agents.ping(agent, cwd)
            secs = round((datetime.now() - t0).total_seconds(), 1)
            ok = rc == 0 and bool(out)
            reply = (out.splitlines() or [""])[-1][:200]
            error = "" if ok else ((err or out)[-600:] or ("没有任何输出" if rc == 0 else "退出码 %s" % rc))
            return {"id": agent_id, "ok": ok, "seconds": secs, "reply": reply if ok else "", "error": error, "at": now()}
        finally:
            lock.release()
            if cwd:
                shutil.rmtree(cwd, ignore_errors=True)

    def get_settings(self):
        out = {}
        for r in self.db.q("SELECT key, value FROM gc_settings"):
            try:
                out[r["key"]] = json.loads(r["value"])
            except ValueError:
                pass
        return out

    def save_settings(self, body):
        if not isinstance(body, dict):
            raise ValueError("设置格式不对")
        with self.db.transaction():
            for k, v in body.items():
                key = str(k)[:80]
                data = json.dumps(v, ensure_ascii=False)
                if len(data.encode("utf-8")) > MAX_SETTINGS_BYTES:
                    raise ValueError("设置「%s」太大了" % key)
                self.db.x("INSERT INTO gc_settings(key, value, updated_at) VALUES(?,?,?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                     (key, data, now()))
        self.broadcast({"type": "settings"})
        return self.get_settings()

    # ───────────────────────── 历史记录（跨群检索消息）─────────────────────────

    def search_history(self, params):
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
        total = self.db.one("SELECT COUNT(*) AS n FROM gc_messages m JOIN gc_groups g ON g.id = m.group_id %s" % sql_where,
                       tuple(args))["n"]
        rows = self.db.q(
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
