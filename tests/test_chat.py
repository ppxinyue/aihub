import http.client
import json
import queue
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock
from urllib.parse import quote

from aihub_runtime.chat_service import ChatService
from aihub_runtime.http import Server


class ChatTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="aihub chat ")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        fake = {"id": "codex", "label": "Codex", "bin": "fake-codex", "default": None,
                "models": [{"id": "org/special", "name": "special"}], "free_model": True, "aliases": ["gpt"]}
        self.started = queue.Queue()
        self.finish = threading.Event()

        def turn(agent, member, group, prompt, act, save_session, cancellation):
            self.started.put((member, prompt))
            if not member["session_id"]:
                save_session("fake-%d" % member["id"])
            if "wait-for-stop" in prompt:
                cancellation.cancelled.wait(5)
            else:
                self.finish.wait(5)
            return "fake answer", ""

        self.service = ChatService(root / "test.db", str(root / "groups"), {"codex": fake}, run_turn=turn)
        self.addCleanup(self.service.close)
        self.addCleanup(self.finish.set)
        self.group = self.service.create_group("workgroup", "", "standard")["id"]

    def wait_idle(self, events, member_id):
        while True:
            event = json.loads(events.get(timeout=5))
            if event["type"] == "member" and event["member"]["id"] == member_id and event["member"]["state"] == "idle":
                if not self.service.sessions.status(member_id):
                    return

    def test_serial_turns_parallel_members_and_reply_resume(self):
        with self.service.subscribe() as events:
            user = self.service.send_user_message(self.group, "@gpt special do work @codex also", None)
            first, second = self.started.get(timeout=5), self.started.get(timeout=5)
            member = next(m for m in (first[0], second[0]) if m["name"] == "codex-1")
            mid = member["id"]
            self.assertEqual(member["model"], "org/special")
            self.assertEqual(user["body"], "@codex-1 do work @codex-2 also")
            with self.assertRaisesRegex(ValueError, "正在工作"):
                self.service.rename_member(mid, "new-name")
            queued = self.service.send_user_message(self.group, "@codex-1 second turn", None)
            self.assertEqual(self.service.sessions.status(mid)["queued"], 1)
            self.assertTrue(self.started.empty())
            self.finish.set()
            resumed, prompt = self.started.get(timeout=5)
            self.assertEqual(resumed["id"], mid)
            self.assertEqual(resumed["session_id"], "fake-%d" % mid)
            self.assertIn("second turn", prompt)
            self.wait_idle(events, mid)

            agent_msg = next(m for m in self.service.group_detail(self.group)["messages"] if m["reply_to"] == queued["id"])
            self.service.rename_member(mid, "reviewer")
            reply = self.service.send_user_message(self.group, "follow up", agent_msg["id"])
            resumed, prompt = self.started.get(timeout=5)
            self.assertEqual(resumed["name"], "reviewer")
            self.assertIn("follow up", prompt)
            self.assertEqual(reply["reply_to"], agent_msg["id"])

    def test_stop_clears_queue_and_next_turn_can_run(self):
        with self.service.subscribe() as events:
            first = self.service.send_user_message(self.group, "@codex wait-for-stop", None)
            member, _ = self.started.get(timeout=5)
            self.service.send_user_message(self.group, "@codex-1 discard me", None)
            self.service.sessions.stop(member["id"])
            self.wait_idle(events, member["id"])
            messages = self.service.group_detail(self.group)["messages"]
            self.assertEqual(len(messages), 3)
            self.assertEqual((messages[-1]["body"], messages[-1]["reply_to"]), ("已停止 codex-1", first["id"]))
            self.assertTrue(self.started.empty())
            self.finish.set()
            self.service.send_user_message(self.group, "@codex-1 next", None)
            resumed, prompt = self.started.get(timeout=5)
            self.assertEqual(resumed["id"], member["id"])
            self.assertIn("next", prompt)

    def test_concurrent_member_creation_and_group_delete(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            messages = list(pool.map(lambda i: self.service.send_user_message(self.group, "@codex job %d" % i, None),
                                     range(6)))
        self.assertEqual(len({m["body"].split()[0] for m in messages}), 6)
        self.service.delete_group(self.group)
        self.finish.set()
        self.service.sessions.close()
        for table in ("gc_groups", "gc_members", "gc_messages"):
            self.assertEqual(self.service.db.q("SELECT * FROM %s" % table), [])

    def test_todo_history_and_settings_transaction(self):
        todo = self.service.save_todo(None, {"text": " initial   task "})
        self.assertEqual([t["id"] for t in self.service.list_todos()], [todo["id"]])
        self.service.save_todo(todo["id"], {"text": "updated", "done": True})
        # Completed todos are hidden from the active sidebar list.
        self.assertEqual(self.service.list_todos(), [])
        cal = self.service.todo_calendar({})
        self.assertEqual(cal["total"], 1)
        items = [item for day_items in cal["days"].values() for item in day_items]
        self.assertEqual([item["text"] for item in items], ["updated"])
        # Undoing a completion removes it from the completed calendar.
        self.service.save_todo(todo["id"], {"done": False})
        self.assertEqual(self.service.todo_calendar({})["total"], 0)
        self.assertEqual([t["id"] for t in self.service.list_todos()], [todo["id"]])
        # Re-completing records the completion in the calendar again (deduplicated).
        self.service.save_todo(todo["id"], {"done": True})
        self.assertEqual(self.service.todo_calendar({"q": ["upd"]})["total"], 1)
        self.assertEqual(self.service.todo_calendar({"q": ["nope"]})["total"], 0)
        self.service.delete_todo(todo["id"])
        self.assertEqual(self.service.list_todos(), [])
        history = self.service.todo_history({"limit": ["6"]})
        self.assertEqual([r["action"] for r in history["items"]], ["delete", "done", "undone", "done", "edit", "add"])
        self.assertEqual(history["items"][4]["old_text"], "initial task")
        self.service.save_settings({"theme": "dark"})
        with self.assertRaises(ValueError):
            self.service.save_settings({"theme": "light", "oversize": "a" * 65536})
        self.assertEqual(self.service.get_settings(), {"theme": "dark"})

    def test_http_routes_upload_and_sse(self):
        server = Server(("127.0.0.1", 0), self.service)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()

        def close_server():
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.addCleanup(close_server)
        port = server.server_address[1]
        client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(client.close)

        def request(method, path, body=None, headers=None):
            client.request(method, path, body, headers or {})
            response = client.getresponse()
            return response.status, response.headers, response.read()

        self.assertIn(b"<html", request("GET", "/")[2])
        state = json.loads(request("GET", "/api/state")[2])
        self.assertEqual([g["id"] for g in state["groups"]], [self.group])
        self.assertEqual(request("GET", "/api/state", headers={"Host": "other.invalid"})[0], 403)
        self.assertEqual(request("POST", "/api/groups", b"{}")[0], 403)
        self.assertEqual(request("POST", "/api/groups", b"[]", {"X-AIHub": "1"})[0], 400)

        sse = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(sse.close)
        sse.request("GET", "/api/events")
        with sse.getresponse() as stream:
            self.assertEqual(stream.status, 200)
            self.assertEqual(stream.fp.readline(), b": ok\n")
            self.assertEqual(stream.fp.readline(), b"\n")
            settings = json.dumps({"settings": {"onboarded": True}}).encode()
            self.assertEqual(request("POST", "/api/settings", settings, {"X-AIHub": "1"})[0], 200)
            self.assertEqual(json.loads(stream.fp.readline().split(b": ", 1)[1]), {"type": "settings"})

        base = "/api/groups/%d" % self.group
        upload_data = b"<svg>demo</svg>"
        status, _, content = request("POST", base + "/upload?name=" + quote("图.svg"), upload_data, {"X-AIHub": "1"})
        self.assertEqual(status, 200)
        saved = json.loads(content)
        status, headers, body = request("GET", base + "/files/" + quote(saved["file"]))
        self.assertEqual((status, body), (200, upload_data))
        self.assertEqual(headers["Content-Type"], "application/octet-stream")
        self.assertIn("attachment", headers["Content-Disposition"])
        data = json.dumps({"body": "search test", "attachments": [saved["file"]]}).encode()
        self.assertEqual(request("POST", base + "/messages", data, {"X-AIHub": "1"})[0], 200)
        history = json.loads(request("GET", "/api/history?q=search")[2])
        self.assertEqual(history["items"][0]["attachments"][0]["name"], "图.svg")
        self.service.send_user_message(self.group, "/new codex special temp", None)
        temp_id = self.service.group_detail(self.group)["members"][0]["id"]
        member_url = "/api/members/%d/delete" % temp_id
        self.assertEqual(request("POST", member_url, b"{}")[0], 403)
        status, _, content = request("POST", member_url, b"{}", {"X-AIHub": "1"})
        self.assertEqual((status, json.loads(content)["removed"]), (200, "temp"))
        self.assertEqual(json.loads(request("GET", base)[2])["members"], [])
        self.assertEqual(request("POST", member_url, b"{}", {"X-AIHub": "1"})[0], 400)
        self.assertEqual(request("POST", base + "/delete", b"{}", {"X-AIHub": "1"})[0], 200)
        self.assertEqual(request("GET", base)[0], 400)
        cal_status, _, cal_body = request("GET", "/api/todo-calendar")
        self.assertEqual(cal_status, 200)
        self.assertEqual(json.loads(cal_body)["total"], 0)

    def test_server_bind_skips_reverse_dns(self):
        with mock.patch("socket.getfqdn", side_effect=AssertionError("reverse DNS should not run")):
            server = Server(("127.0.0.1", 0), self.service)
            try:
                self.assertEqual(server.server_name, "127.0.0.1")
                self.assertEqual(server.server_port, server.server_address[1])
            finally:
                server.server_close()

    def test_working_status_exposes_trigger_start_time_trace_and_stream(self):
        stream_ready = threading.Event()
        release = threading.Event()

        def streaming_turn(agent, member, group, prompt, act, save_session, cancellation, on_stream=None):
            for idx in range(35):
                act("🔧 Step %d" % (idx + 1))
            act("🔧 Read demo.py")
            if on_stream:
                on_stream("partial output")
            stream_ready.set()
            release.wait(5)
            return "final output", ""

        with tempfile.TemporaryDirectory(prefix="aihub stream ") as directory:
            root = Path(directory)
            fake = {"id": "codex", "label": "Codex", "bin": "fake-codex", "default": None,
                    "models": [], "free_model": True, "aliases": []}
            svc = ChatService(root / "test.db", str(root / "groups"), {"codex": fake}, run_turn=streaming_turn)
            try:
                gid = svc.create_group("stream-group", "", "standard")["id"]
                msg = svc.send_user_message(gid, "@codex explain this", None)
                self.assertTrue(stream_ready.wait(5))
                detail = svc.group_detail(gid)
                member = detail["members"][0]
                self.assertEqual(member["state"], "running")
                self.assertEqual(member["trigger_id"], msg["id"])
                self.assertTrue(member["started_at"])
                self.assertIsInstance(member["started_ts"], float)
                self.assertEqual(member["stream_text"], "partial output")
                self.assertTrue(any("Read demo.py" in s["text"] for s in member["trace"]))
                self.assertGreater(len(member["trace"]), 30)
                self.assertEqual(member["trace_total"], len(member["trace"]))
                release.set()
            finally:
                release.set()
                svc.close()

    def test_slash_new_command_creates_named_member_and_validates_args(self):
        # 3-arg form: /new <agent-type> <model> <name>
        res = self.service.send_user_message(self.group, "/new gpt special Reviewer", None)
        self.assertEqual(res["kind"], "system")
        self.assertEqual(res["member"]["name"], "reviewer")
        self.assertEqual(res["member"]["agent"], "codex")
        self.assertEqual(res["member"]["model"], "org/special")
        self.assertTrue(self.started.empty())  # /new only adds the member; does not start a turn

        # Default model shorthand with custom name
        res2 = self.service.send_user_message(self.group, "/new codex default helper-1", None)
        self.assertEqual((res2["member"]["name"], res2["member"]["model"]), ("helper-1", None))

        # 2-arg form: known model -> auto-generated name; non-model -> custom name with default model
        res3 = self.service.send_user_message(self.group, "/new codex special", None)
        self.assertEqual((res3["member"]["name"], res3["member"]["model"]), ("codex-1", "org/special"))
        res4 = self.service.send_user_message(self.group, "/new codex qa-bot", None)
        self.assertEqual((res4["member"]["name"], res4["member"]["model"]), ("qa-bot", None))

        # Colon shorthand: /new agent:model name
        res5 = self.service.send_user_message(self.group, "/new codex:special lead", None)
        self.assertEqual((res5["member"]["name"], res5["member"]["model"]), ("lead", "org/special"))

        # 1-arg form: auto name + default model
        res6 = self.service.send_user_message(self.group, "/new codex", None)
        self.assertEqual((res6["member"]["name"], res6["member"]["model"]), ("codex-2", None))

        # Validation errors
        with self.assertRaisesRegex(ValueError, "用法"):
            self.service.send_user_message(self.group, "/new", None)
        with self.assertRaisesRegex(ValueError, "找不到 agent"):
            self.service.send_user_message(self.group, "/new unknown opus bob", None)
        with self.assertRaisesRegex(ValueError, "已经有叫 reviewer"):
            self.service.send_user_message(self.group, "/new codex special reviewer", None)
        with self.assertRaisesRegex(ValueError, "名字只能用"):
            self.service.send_user_message(self.group, "/new codex special bad!name", None)

        # Subsequent @reviewer routes directly to the created member
        with self.service.subscribe() as events:
            self.service.send_user_message(self.group, "@reviewer check this", None)
            member, prompt = self.started.get(timeout=5)
            self.assertEqual((member["name"], member["model"]), ("reviewer", "org/special"))
            self.assertIn("check this", prompt)
            self.finish.set()
            self.wait_idle(events, member["id"])

    def test_slash_commands_rename_stop_members_todo_help_and_paths(self):
        # /members on empty group and /help
        empty_res = self.service.send_user_message(self.group, "/members", None)
        self.assertEqual(empty_res["kind"], "system")
        self.assertEqual(empty_res["members"], [])
        help_res = self.service.send_user_message(self.group, "/help", None)
        for token in ("/new", "/rename", "/remove", "/stop", "/members", "/todo", "/help"):
            self.assertIn(token, help_res["body"])

        # /todo adds a global todo and validates empty input
        todo_res = self.service.send_user_message(self.group, "/todo Ship release notes", None)
        self.assertEqual(todo_res["todo"]["text"], "Ship release notes")
        self.assertTrue(any(t["text"] == "Ship release notes" for t in self.service.list_todos()))
        with self.assertRaisesRegex(ValueError, "用法"):
            self.service.send_user_message(self.group, "/todo   ", None)

        # /new + /members + /rename
        self.service.send_user_message(self.group, "/new codex special alice", None)
        members_res = self.service.send_user_message(self.group, "/members", None)
        self.assertIn("@alice", members_res["body"])
        self.assertIn("special", members_res["body"])
        rename_res = self.service.send_user_message(self.group, "/rename @alice bob", None)
        self.assertEqual(rename_res["member"]["name"], "bob")
        with self.assertRaisesRegex(ValueError, "用法"):
            self.service.send_user_message(self.group, "/rename bob", None)
        with self.assertRaisesRegex(ValueError, "没有叫 ghost"):
            self.service.send_user_message(self.group, "/rename ghost tom", None)

        # /stop when idle + validation
        idle_stop = self.service.send_user_message(self.group, "/stop", None)
        self.assertEqual(idle_stop["stopped"], [])
        idle_one = self.service.send_user_message(self.group, "/stop bob", None)
        self.assertEqual(idle_one["stopped"], [])
        with self.assertRaisesRegex(ValueError, "没有叫 ghost"):
            self.service.send_user_message(self.group, "/stop ghost", None)

        # /stop <member> and /stop all while running
        with self.service.subscribe() as events:
            self.service.send_user_message(self.group, "@bob wait-for-stop 1", None)
            member, _ = self.started.get(timeout=5)
            stopped = self.service.send_user_message(self.group, "/stop @bob", None)
            self.assertEqual(stopped["stopped"], ["bob"])
            self.wait_idle(events, member["id"])

            self.service.send_user_message(self.group, "@bob wait-for-stop 2", None)
            member2, _ = self.started.get(timeout=5)
            stopped_all = self.service.send_user_message(self.group, "/stop all", None)
            self.assertEqual(stopped_all["stopped"], ["bob"])
            self.wait_idle(events, member2["id"])

            # Leading POSIX path like /Users/... is NOT intercepted as a slash command
            self.finish.clear()
            msg = self.service.send_user_message(self.group, "/Users/demo/app.py @bob check this file", None)
            self.assertEqual(msg["kind"], "user")
            member3, prompt = self.started.get(timeout=5)
            self.assertEqual(member3["name"], "bob")
            self.assertIn("/Users/demo/app.py", prompt)
            self.finish.set()
            self.wait_idle(events, member3["id"])

    def test_remove_member_requires_idle_keeps_history_and_never_reuses_name(self):
        def next_event(events, kind):
            while True:
                event = json.loads(events.get(timeout=5))
                if event["type"] == kind:
                    return event

        with self.service.subscribe() as events:
            self.service.send_user_message(self.group, "@codex first job", None)
            member, _ = self.started.get(timeout=5)
            mid = member["id"]
            self.assertEqual(member["name"], "codex-1")
            # 工作中不能移除，成员和它的任务都原样保留
            with self.assertRaisesRegex(ValueError, "正在工作"):
                self.service.remove_member(mid)
            with self.assertRaisesRegex(ValueError, "正在工作"):
                self.service.send_user_message(self.group, "/remove codex-1", None)
            self.assertIsNotNone(self.service.get_member(mid))
            self.finish.set()
            self.wait_idle(events, mid)
            self.service.send_user_message(self.group, "/new codex special keeper", None)

            removed = self.service.remove_member(mid)
            self.assertEqual((removed["kind"], removed["removed"]), ("system", "codex-1"))
            self.assertIn("codex-1", removed["body"])
            event = next_event(events, "member_removed")
            self.assertEqual((event["group_id"], event["member_id"], event["name"]), (self.group, mid, "codex-1"))

            detail = self.service.group_detail(self.group)
            self.assertEqual([m["name"] for m in detail["members"]], ["keeper"])
            # 历史消息还在，发送者名字不变
            self.assertTrue(any(m["kind"] == "agent" and m["sender"] == "codex-1" and m["body"] == "fake answer"
                                for m in detail["messages"]))
            with self.assertRaisesRegex(ValueError, "成员不存在"):
                self.service.remove_member(mid)

            # 再 @ 旧名字不会转发给任何人，也不会悄悄新建
            self.service.send_user_message(self.group, "@codex-1 are you there", None)
            self.assertTrue(self.started.empty())
            self.assertEqual([m["name"] for m in self.service.group_detail(self.group)["members"]], ["keeper"])
            # 回复它的旧消息（不写 @）同样不转发
            old_reply = next(m for m in detail["messages"] if m["kind"] == "agent" and m["sender"] == "codex-1")
            self.service.send_user_message(self.group, "follow up without mention", old_reply["id"])
            self.assertTrue(self.started.empty())

            # 新建同类型成员不会复用已移除成员的名字，免得旧消息被算到新成员头上
            self.service.send_user_message(self.group, "@codex second job", None)
            fresh, _ = self.started.get(timeout=5)
            self.assertEqual(fresh["name"], "codex-2")
            self.assertNotEqual(fresh["id"], mid)
            self.wait_idle(events, fresh["id"])

            # /remove 命令：@ 前缀可有可无，参数和名字都要校验
            by_command = self.service.send_user_message(self.group, "/remove @keeper", None)
            self.assertEqual(by_command["removed"], "keeper")
            self.assertEqual(next_event(events, "member_removed")["name"], "keeper")
            with self.assertRaisesRegex(ValueError, "用法"):
                self.service.send_user_message(self.group, "/remove", None)
            with self.assertRaisesRegex(ValueError, "没有叫 ghost"):
                self.service.send_user_message(self.group, "/remove ghost", None)
            self.assertEqual([m["name"] for m in self.service.group_detail(self.group)["members"]], ["codex-2"])

    def test_recall_message_cancels_running_and_queued_turns_and_updates_db(self):
        with self.service.subscribe() as events:
            # Recall a running user message -> cancels the running turn
            m1 = self.service.send_user_message(self.group, "@codex wait-for-stop first", None)
            member, _ = self.started.get(timeout=5)
            # Queue a second and third message; recall the queued second one before releasing
            m2 = self.service.send_user_message(self.group, "@codex-1 queued-to-cancel", None)
            m3 = self.service.send_user_message(self.group, "@codex-1 keep-me", None)
            res2 = self.service.recall_message(m2["id"])
            self.assertEqual(res2["original_kind"], "user")
            self.assertIn("queued-to-cancel", res2["original_body"])
            self.assertEqual(res2["cancelled"], ["codex-1"])
            self.assertIn("你撤回了一条消息", res2["message"]["body"])
            self.assertIn("@codex-1", res2["message"]["body"])

            # Now recall the currently running m1 -> cancels m1, then m3 should still run!
            self.finish.set()
            res1 = self.service.recall_message(m1["id"])
            self.assertEqual(res1["cancelled"], ["codex-1"])
            resumed, prompt3 = self.started.get(timeout=5)
            self.assertEqual(resumed["id"], member["id"])
            self.assertIn("keep-me", prompt3)
            self.wait_idle(events, member["id"])

            # Recall the agent's reply to m3
            msgs = self.service.group_detail(self.group)["messages"]
            agent_reply = next(x for x in msgs if x["kind"] == "agent" and x["reply_to"] == m3["id"])
            res_ag = self.service.recall_message(agent_reply["id"])
            self.assertEqual(res_ag["original_kind"], "agent")
            self.assertEqual(res_ag["message"]["kind"], "system")
            self.assertIn("已撤回 codex-1 的一条消息", res_ag["message"]["body"])

            # Cannot recall system/already-recalled or missing messages
            with self.assertRaisesRegex(ValueError, "系统提示不能撤回"):
                self.service.recall_message(m1["id"])
            with self.assertRaisesRegex(ValueError, "消息不存在"):
                self.service.recall_message(999999)

            # Verify HTTP route POST /api/messages/<id>/recall works
            server = Server(("127.0.0.1", 0), self.service)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(5)))
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
            try:
                conn.request("POST", "/api/messages/%d/recall" % m3["id"], b"{}", {"X-AIHub": "1"})
                resp = conn.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 200)
                self.assertTrue(body["ok"])
                self.assertEqual(body["message"]["kind"], "system")
            finally:
                conn.close()

    def test_stopped_turn_preserves_partial_output_and_progress_trace(self):
        ready = threading.Event()
        mode = {"stream": True}

        def streaming_turn(agent, member, group, prompt, act, save_session, cancellation, on_stream=None):
            act("🔧 Read demo.py")
            act("🔧 Run pytest")
            if mode["stream"] and on_stream:
                on_stream("halfway answer before stop")
            ready.set()
            cancellation.cancelled.wait(5)
            return "", ""

        with tempfile.TemporaryDirectory(prefix="aihub stop ") as directory:
            root = Path(directory)
            fake = {"id": "codex", "label": "Codex", "bin": "fake-codex", "default": None,
                    "models": [], "free_model": True, "aliases": []}
            svc = ChatService(root / "test.db", str(root / "groups"), {"codex": fake}, run_turn=streaming_turn)
            try:
                gid = svc.create_group("stop-group", "", "standard")["id"]
                with svc.subscribe() as events:
                    # Case 1: stopped with partial output + trace
                    m1 = svc.send_user_message(gid, "@codex do work 1", None)
                    self.assertTrue(ready.wait(5))
                    mid = svc.group_detail(gid)["members"][0]["id"]
                    svc.sessions.stop(mid)
                    while True:
                        ev = json.loads(events.get(timeout=5))
                        if ev["type"] == "member" and ev["member"]["id"] == mid and ev["member"]["state"] == "idle":
                            if not svc.sessions.status(mid):
                                break
                    msgs = svc.group_detail(gid)["messages"]
                    stopped_msg = msgs[-1]
                    self.assertEqual(stopped_msg["kind"], "agent")
                    self.assertEqual(stopped_msg["reply_to"], m1["id"])
                    self.assertEqual(stopped_msg["body"], "halfway answer before stop")
                    self.assertTrue(stopped_msg["meta"]["stopped"])
                    self.assertEqual(stopped_msg["meta"]["activity"], "🔧 Run pytest")
                    self.assertTrue(any("Read demo.py" in s["text"] for s in stopped_msg["meta"]["trace"]))

                    # Case 2: stopped with progress trace only (no streamed text yet)
                    mode["stream"] = False
                    ready.clear()
                    m2 = svc.send_user_message(gid, "@codex-1 do work 2", None)
                    self.assertTrue(ready.wait(5))
                    svc.sessions.stop(mid)
                    while True:
                        ev = json.loads(events.get(timeout=5))
                        if ev["type"] == "member" and ev["member"]["id"] == mid and ev["member"]["state"] == "idle":
                            if not svc.sessions.status(mid):
                                break
                    msgs2 = svc.group_detail(gid)["messages"]
                    trace_only = msgs2[-1]
                    self.assertEqual(trace_only["kind"], "agent")
                    self.assertEqual(trace_only["reply_to"], m2["id"])
                    self.assertEqual(trace_only["body"], "")
                    self.assertTrue(trace_only["meta"]["stopped"])
                    self.assertTrue(any("Run pytest" in s["text"] for s in trace_only["meta"]["trace"]))

                    # Case 3: cancelling via recall does NOT post an extra stopped bubble
                    ready.clear()
                    m3 = svc.send_user_message(gid, "@codex-1 do work 3", None)
                    self.assertTrue(ready.wait(5))
                    before_count = len(svc.group_detail(gid)["messages"])
                    svc.recall_message(m3["id"])
                    while True:
                        ev = json.loads(events.get(timeout=5))
                        if ev["type"] == "member" and ev["member"]["id"] == mid and ev["member"]["state"] == "idle":
                            if not svc.sessions.status(mid):
                                break
                    after_msgs = svc.group_detail(gid)["messages"]
                    self.assertEqual(len(after_msgs), before_count)
                    self.assertEqual(after_msgs[-1]["kind"], "system")
                    self.assertIn("你撤回了一条消息", after_msgs[-1]["body"])
            finally:
                svc.close()

    def test_agent_to_agent_mentions_relay_strip_code_and_enforce_hop_limit(self):
        prompts = queue.Queue()

        def scripted_turn(agent, member, group, prompt, act, save_session, cancellation):
            prompts.put((member["name"], prompt))
            if member["name"] == "alpha":
                if "start-code-test" in prompt:
                    # Mentions inside code blocks / inline code / quotes / self / non-members must NOT trigger
                    return (
                        "```python\n# @beta in fenced code\n```\n"
                        "Inline `@beta` and self @alpha and unknown @codex\n"
                        "> @beta in quote\n"
                        "All done without real mention."
                    ), ""
                if "start-relay" in prompt or "bounce-back" in prompt:
                    return "Passing to @beta (and duplicate @beta) please review", ""
            if member["name"] == "beta":
                if "please review" in prompt:
                    return "Found one nit, bounce-back to @alpha", ""
            return "done", ""

        with tempfile.TemporaryDirectory(prefix="aihub a2a ") as directory:
            root = Path(directory)
            fake = {"id": "codex", "label": "Codex", "bin": "fake-codex", "default": None,
                    "models": [], "free_model": True, "aliases": []}
            svc = ChatService(root / "test.db", str(root / "groups"), {"codex": fake}, run_turn=scripted_turn)
            try:
                gid = svc.create_group("a2a-group", "", "standard")["id"]
                svc.send_user_message(gid, "/new codex default alpha", None)
                svc.send_user_message(gid, "/new codex default beta", None)
                svc.save_settings({"agentMention": True, "agentMaxHops": 2})

                # 1. Mentions inside code/quotes/self/unknown must not trigger beta
                svc.send_user_message(gid, "@alpha start-code-test", None)
                who, _ = prompts.get(timeout=5)
                self.assertEqual(who, "alpha")
                # Wait briefly until alpha is idle and verify beta never ran
                for _ in range(40):
                    if all(m["state"] == "idle" for m in svc.group_detail(gid)["members"]):
                        break
                    threading.Event().wait(0.05)
                self.assertTrue(prompts.empty())

                # 2. Real agent-to-agent relay stops cleanly at agentMaxHops=2
                # hop 0: alpha -> hop 1: beta -> hop 2: alpha -> tries hop 3 (blocked!)
                svc.send_user_message(gid, "@alpha start-relay", None)
                seq = []
                for _ in range(3):
                    seq.append(prompts.get(timeout=5))
                self.assertEqual([w for w, _ in seq], ["alpha", "beta", "alpha"])
                self.assertIn("第 1/2 轮", seq[1][1])
                self.assertIn("第 2/2 轮", seq[2][1])
                for _ in range(40):
                    if all(m["state"] == "idle" for m in svc.group_detail(gid)["members"]):
                        break
                    threading.Event().wait(0.05)
                self.assertTrue(prompts.empty())

                msgs = svc.group_detail(gid)["messages"]
                self.assertEqual(msgs[-1]["kind"], "system")
                self.assertIn("已达到连续 Agent 互 @ 上限（2 轮）", msgs[-1]["body"])
                self.assertIn("@beta", msgs[-1]["body"])
                relayed_alpha = next(m for m in msgs if m["sender"] == "alpha" and m["meta"].get("forwarded_to") == ["beta"])
                self.assertEqual(relayed_alpha["meta"]["forwarded_to"], ["beta"])
                beta_reply = next(m for m in msgs if m["sender"] == "beta")
                self.assertEqual(beta_reply["meta"].get("hop"), 1)
                self.assertEqual(beta_reply["meta"].get("forwarded_to"), ["alpha"])

                # 3. Disabling agentMention stops forwarding altogether
                svc.save_settings({"agentMention": False})
                svc.send_user_message(gid, "@alpha start-relay", None)
                who2, _ = prompts.get(timeout=5)
                self.assertEqual(who2, "alpha")
                for _ in range(40):
                    if all(m["state"] == "idle" for m in svc.group_detail(gid)["members"]):
                        break
                    threading.Event().wait(0.05)
                self.assertTrue(prompts.empty())
            finally:
                svc.close()

    def test_dead_session_auto_recovery_and_manual_reset(self):
        calls = []

        def flaky_turn(agent, member, group, prompt, act, save_session, cancellation):
            calls.append((member["session_id"], prompt))
            if not member["session_id"]:
                if len(calls) == 1:
                    save_session("dead-sess-1")
                    return "first answer from old session", ""
                save_session("fresh-sess-2")
                return "recovered answer from fresh session", ""
            if member["session_id"] == "dead-sess-1":
                return "", (
                    "unexpected status 409 Conflict: upstream returned an error response: "
                    "the upstream account bound to this conversation is unavailable; "
                    "start a new conversation without previous encrypted reasoning items"
                )
            return "normal follow-up", ""

        with tempfile.TemporaryDirectory(prefix="aihub reset ") as directory:
            root = Path(directory)
            fake = {"id": "codex", "label": "Codex", "bin": "fake-codex", "default": None,
                    "models": [], "free_model": True, "aliases": []}
            svc = ChatService(root / "test.db", str(root / "groups"), {"codex": fake}, run_turn=flaky_turn)
            try:
                gid = svc.create_group("reset-group", "", "standard")["id"]
                with svc.subscribe() as events:
                    # Turn 1 creates dead-sess-1
                    svc.send_user_message(gid, "@codex build launch video", None)
                    mid = svc.group_detail(gid)["members"][0]["id"]
                    while True:
                        ev = json.loads(events.get(timeout=5))
                        if ev["type"] == "member" and ev["member"]["id"] == mid and ev["member"]["state"] == "idle":
                            if not svc.sessions.status(mid):
                                break
                    self.assertEqual(svc.get_member(mid)["session_id"], "dead-sess-1")

                    # Turn 2 hits 409 Conflict on dead-sess-1 -> auto-resets session, includes recap, retries once, succeeds!
                    svc.send_user_message(gid, "@codex-1 add multi-agent skill example", None)
                    while True:
                        ev = json.loads(events.get(timeout=5))
                        if ev["type"] == "member" and ev["member"]["id"] == mid and ev["member"]["state"] == "idle":
                            if not svc.sessions.status(mid):
                                break
                    self.assertEqual(len(calls), 3)
                    self.assertEqual(calls[1][0], "dead-sess-1")
                    self.assertIsNone(calls[2][0])
                    self.assertIn("first answer from old session", calls[2][1])
                    self.assertIn("add multi-agent skill example", calls[2][1])
                    self.assertEqual(svc.get_member(mid)["session_id"], "fresh-sess-2")
                    msgs = svc.group_detail(gid)["messages"]
                    self.assertTrue(any("旧会话已失效" in m["body"] for m in msgs if m["kind"] == "system"))
                    self.assertEqual(msgs[-1]["body"], "recovered answer from fresh session")

                    # Manual /reset command clears session_id
                    res = svc.send_user_message(gid, "/reset @codex-1", None)
                    self.assertTrue(res["ok"])
                    self.assertTrue(res["had_session"])
                    self.assertIsNone(svc.get_member(mid)["session_id"])

                    # HTTP route POST /api/members/<id>/reset works cleanly too
                    server = Server(("127.0.0.1", 0), svc)
                    thread = threading.Thread(target=server.serve_forever, daemon=True)
                    thread.start()
                    self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(5)))
                    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
                    try:
                        conn.request("POST", "/api/members/%d/reset" % mid, b"{}", {"X-AIHub": "1"})
                        resp = conn.getresponse()
                        body = json.loads(resp.read().decode("utf-8"))
                        self.assertEqual(resp.status, 200)
                        self.assertTrue(body["ok"])
                        self.assertFalse(body["had_session"])
                    finally:
                        conn.close()
            finally:
                svc.close()

    def test_dead_session_error_matches_encrypted_history_binding_missing(self):
        from aihub_runtime.sessions import is_dead_session_error

        self.assertTrue(
            is_dead_session_error(
                "unexpected status 409 Conflict: upstream returned an error response: "
                "encrypted history requires its original account; the binding is missing "
                "(request id: 202612250344034461688198268d9d6axWRBXHQ)"
            )
        )
        self.assertFalse(is_dead_session_error("unexpected status 429 Too Many Requests"))
        self.assertFalse(is_dead_session_error("unexpected status 500 Internal Server Error"))
