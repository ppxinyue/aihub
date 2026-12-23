import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import onboard
from aihub_runtime import agents


class AgentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="aihub agents ")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.enter_patch(patch.object(onboard, "HOME", str(self.home)))
        self.enter_patch(patch.object(agents, "HOME", str(self.home)))
        self.enter_patch(patch.dict(os.environ, {
            "CODEX_HOME": str(self.home / ".codex"),
            "CLAUDE_CONFIG_DIR": str(self.home / ".claude"),
            "DSH_HOME": str(self.home / ".dsh"),
        }))

    def enter_patch(self, context):
        value = context.start()
        self.addCleanup(context.stop)
        return value

    def test_codex_config_lifecycle(self):
        path = Path(onboard.codex_toml())
        original = 'model = "custom"\n\n[mcp_servers.other]\ncommand = "other"\n'
        path.parent.mkdir()
        path.write_text(original, encoding="utf-8")
        onboard.link("codex", dry_run=True)
        self.assertEqual(path.read_text(encoding="utf-8"), original)
        onboard.link("codex")
        linked = path.read_text(encoding="utf-8")
        self.assertIn("mcp_servers.other", linked)
        self.assertTrue(onboard.hub_link("codex")[0])
        self.assertEqual(Path(str(path) + ".aihub-bak").read_text(encoding="utf-8"), original)
        onboard.link("codex")
        self.assertEqual(path.read_text(encoding="utf-8"), linked)
        onboard.unlink("codex")
        self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_legacy_launcher_is_replaced_during_git_setup(self):
        path = self.home / ("aihub.cmd" if onboard.WINDOWS else "aihub")
        legacy = self.home / "aihub.py"
        path.write_text('"%s"\n' % legacy, encoding="utf-8")
        path.chmod(0o755)
        with patch.object(onboard, "LEGACY_PY", str(legacy)), patch.object(onboard, "launcher_dir", return_value=str(self.home)):
            with patch.dict(os.environ, {"PATH": str(self.home), "AIHUB_VIA_NPM": ""}):
                self.assertIsNone(onboard.find_launcher())
                result = onboard.install_launcher()
                self.assertEqual(Path(result["path"]), path)
                self.assertIn(onboard.AIHUB_PY, path.read_text(encoding="utf-8"))

    def test_agy_config_preserves_other_entries_and_malformed_file(self):
        path = Path(onboard.agy_json())
        path.parent.mkdir(parents=True)
        path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(onboard.SetupError):
            onboard.link("agy")
        self.assertEqual(path.read_text(encoding="utf-8"), "{broken")
        original = {"mcpServers": {"other": {"command": "other"}}, "custom": 42}
        path.write_text(json.dumps(original), encoding="utf-8")
        onboard.link("agy")
        self.assertTrue(onboard.hub_link("agy")[0])
        onboard.unlink("agy")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), original)

    def test_claude_dry_run_and_dsh_markers(self):
        with patch.object(onboard, "run", return_value=(0, "")) as run:
            onboard.link("claude", "fake-claude", dry_run=True)
            run.assert_not_called()
            onboard.link("claude", "fake-claude")
            command = run.call_args.args[0]
            self.assertEqual(command[:7], ["fake-claude", "mcp", "add", "--scope", "user", "aihub", "--"])
            self.assertEqual(command[-4:], [onboard.AIHUB_PY, "--as", "claude-code", "mcp"])
        path = Path(onboard.dsh_agents_md())
        path.parent.mkdir()
        path.write_text("# Existing instructions\n", encoding="utf-8")
        with patch.object(onboard, "find_launcher", return_value=str(self.home / "aihub")):
            onboard.link("dsh")
            self.assertTrue(onboard.hub_link("dsh")[0])
            onboard.unlink("dsh")
        self.assertEqual(path.read_text(encoding="utf-8"), "# Existing instructions\n")

    def test_codex_catalog_discovery_and_setup_dry_run(self):
        path = Path(onboard.codex_toml())
        path.parent.mkdir()
        path.write_text('model = "custom"\nmodel_catalog_json = "catalog.json"\n', encoding="utf-8")
        (path.parent / "catalog.json").write_text(json.dumps({"models": [
            {"slug": "org/special", "visibility": "list"}, {"slug": "other"}]}), encoding="utf-8")
        with patch.object(agents, "which", side_effect=lambda name, *args: "fake-codex" if name == "codex" else None):
            with patch.object(agents, "DSH_BIN", str(self.home / "absent")):
                discovered = agents.scan_agents()
                self.assertEqual(onboard.main(["--only", "codex", "--dry-run", "--no-launcher"]), 0)
        self.assertEqual(list(discovered), ["codex"])
        self.assertEqual(agents.resolve_model(discovered["codex"], "SPECIAL"), "org/special")
        self.assertFalse(onboard.hub_link("codex")[0])

    def test_streaming_agent_persists_session_and_parses_output(self):
        code = (
            "import json, sys\n"
            "assert sys.stdin.buffer.read().decode('utf-8') == 'hello'\n"
            "print('debug line')\n"
            "print(json.dumps({'type':'session','sessionId':'mock-session'}))\n"
            "print(json.dumps({'type':'text','text':'reply'}))\n"
            "print(json.dumps({'type':'final','text':'reply','reason':{'kind':'completed'}}))\n"
        )
        member = {"name": "dsh-1", "model": None, "session_id": None}
        agent = {"id": "dsh", "bin": sys.executable}
        group = {"cwd": str(self.home), "name": "test", "perm": "standard"}
        saved, activity = [], []
        with patch.object(agents, "build_command", return_value=[sys.executable, "-c", code]):
            with patch.object(agents, "play_sound"):
                result = agents.run_turn(agent, member, group, "hello", activity.append, saved.append, agents.TurnCancellation())
        self.assertEqual(result, ("reply", ""))
        self.assertEqual(activity, ["reply"])
        self.assertEqual(set(saved), {"mock-session"})

    def test_cancel_before_process_is_attached(self):
        cancellation = agents.TurnCancellation()
        cancellation.cancelled.set()
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], **agents.NEW_GROUP) as process:
            try:
                with cancellation.track(process):
                    self.assertNotEqual(process.wait(timeout=5), 0)
            finally:
                if process.poll() is None:
                    process.kill()

    def test_codex_jsonrpc_create_and_resume(self):
        code = '''
import json, sys
for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    if method == "initialized":
        continue
    result = {}
    if method in ("thread/start", "thread/resume"):
        assert method == sys.argv[1]
        assert request["params"]["sandbox"] == "workspace-write"
        result = {"thread": {"id": "session-1"}}
    if method == "turn/start":
        assert request["params"]["threadId"] == "session-1"
        assert request["params"]["input"][0]["text"] == "question"
    print(json.dumps({"id": request["id"], "result": result}), flush=True)
    if method == "turn/start":
        print(json.dumps({"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": "answer"}}}), flush=True)
        print(json.dumps({"method": "turn/completed", "params": {"turn": {"status": "completed"}}}), flush=True)
        break
'''
        member = {"name": "codex-1", "model": None, "session_id": None}
        group = {"cwd": str(self.home), "name": "test", "perm": "standard"}
        for method in ("thread/start", "thread/resume"):
            with self.subTest(method=method):
                with patch.object(agents, "build_command", return_value=[sys.executable, "-c", code, method]):
                    result = agents.run_turn({"id": "codex"}, member, group, "question", lambda _: None,
                                             lambda sid: member.update(session_id=sid), agents.TurnCancellation())
                self.assertEqual(result, ("answer", ""))
                self.assertEqual(member["session_id"], "session-1")

    def test_handle_event_streams_partial_text_across_agents(self):
        # Claude partial stream_event deltas
        st, acts, chunks = {"texts": [], "final": None, "error": None, "session_id": None, "stream": ""}, [], []
        agents.handle_event("claude", {"type": "stream_event", "event": {"type": "content_block_start", "content_block": {"type": "text"}}}, st, acts.append, chunks.append)
        agents.handle_event("claude", {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hello "}}}, st, acts.append, chunks.append)
        agents.handle_event("claude", {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "world"}}}, st, acts.append, chunks.append)
        self.assertEqual(chunks, ["Hello ", "Hello world"])
        self.assertEqual(acts, ["正在回复…"])

        # Codex item/agentMessage/delta
        st2, acts2, chunks2 = {"texts": [], "final": None, "error": None, "session_id": None, "stream": ""}, [], []
        agents.handle_event("codex", {"method": "item/agentMessage/delta", "params": {"delta": "Hi "}}, st2, acts2.append, chunks2.append)
        agents.handle_event("codex", {"method": "item/agentMessage/delta", "params": {"delta": "there"}}, st2, acts2.append, chunks2.append)
        self.assertEqual(chunks2, ["Hi ", "Hi there"])
        self.assertEqual(acts2, ["正在回复…"])

        # Antigravity step_update text_delta (should not spam act on every delta)
        st3, acts3, chunks3 = {"texts": [], "final": None, "error": None, "session_id": None, "stream": ""}, [], []
        agents.handle_event("agy", {"event": "step_update", "step_update": {"step_type": "agent_response", "step_index": 1, "text_delta": "A"}}, st3, acts3.append, chunks3.append)
        agents.handle_event("agy", {"event": "step_update", "step_update": {"step_type": "agent_response", "step_index": 1, "text_delta": "BC"}}, st3, acts3.append, chunks3.append)
        self.assertEqual(chunks3, ["A", "ABC"])
        self.assertEqual(acts3, ["正在回复…"])

    def test_terminal_error_and_result_events_terminate_lingering_agents(self):
        # agy emits error event then hangs (does not exit or close stdout)
        agy_err_code = (
            "import json, sys, time\n"
            "sys.stdin.buffer.readline()\n"
            "print(json.dumps({'event':'init','conversation_id':'agy-conv-1'}), flush=True)\n"
            "print(json.dumps({'event':'error','error':{'message':'request failed: EOF'}}), flush=True)\n"
            "time.sleep(60)\n"
        )
        # claude emits result then lingers without exiting
        claude_done_code = (
            "import json, sys, time\n"
            "sys.stdin.buffer.read()\n"
            "print(json.dumps({'type':'result','result':'all good','is_error':False}), flush=True)\n"
            "time.sleep(60)\n"
        )
        # dsh emits error then lingers
        dsh_err_code = (
            "import json, sys, time\n"
            "sys.stdin.buffer.read()\n"
            "print(json.dumps({'type':'error','message':'gateway EOF'}), flush=True)\n"
            "time.sleep(60)\n"
        )
        group = {"cwd": str(self.home), "name": "test", "perm": "standard"}
        with patch.object(agents, "EXIT_GRACE_TIMEOUT", 0.2), patch.object(agents, "play_sound"):
            saved = []
            with patch.object(agents, "build_command", return_value=[sys.executable, "-c", agy_err_code]):
                text, err = agents.run_turn(
                    {"id": "agy"}, {"name": "agy-1", "model": None, "session_id": None}, group,
                    "hi", lambda _: None, saved.append, agents.TurnCancellation(), idle_timeout=5
                )
            self.assertEqual(text, "")
            self.assertIn("EOF", err)
            self.assertIn("agy-conv-1", saved)

            with patch.object(agents, "build_command", return_value=[sys.executable, "-c", claude_done_code]):
                text, err = agents.run_turn(
                    {"id": "claude"}, {"name": "claude-1", "model": None, "session_id": None}, group,
                    "hi", lambda _: None, lambda _: None, agents.TurnCancellation(), idle_timeout=5
                )
            self.assertEqual((text, err), ("all good", ""))

            with patch.object(agents, "build_command", return_value=[sys.executable, "-c", dsh_err_code]):
                text, err = agents.run_turn(
                    {"id": "dsh"}, {"name": "dsh-1", "model": None, "session_id": None}, group,
                    "hi", lambda _: None, lambda _: None, agents.TurnCancellation(), idle_timeout=5
                )
            self.assertEqual(text, "")
            self.assertIn("gateway EOF", err)

    def test_idle_watchdog_terminates_silent_hang_and_preserves_partial_text(self):
        # Simulates agy hitting API EOF internally without emitting any closing event on stdout
        code = (
            "import json, sys, time\n"
            "sys.stdin.buffer.readline()\n"
            "print(json.dumps({'event':'init','conversation_id':'agy-hang-1'}), flush=True)\n"
            "print(json.dumps({'event':'step_update','step_update':{'step_type':'agent_response','step_index':1,'text_delta':'partial work'}}), flush=True)\n"
            "time.sleep(60)\n"
        )
        group = {"cwd": str(self.home), "name": "test", "perm": "standard"}
        cancel = agents.TurnCancellation()
        with patch.object(agents, "EXIT_GRACE_TIMEOUT", 0.2), patch.object(agents, "play_sound"):
            with patch.object(agents, "build_command", return_value=[sys.executable, "-c", code]):
                text, err = agents.run_turn(
                    {"id": "agy"}, {"name": "agy-1", "model": None, "session_id": None}, group,
                    "hi", lambda _: None, lambda _: None, cancel, idle_timeout=0.35
                )
        self.assertFalse(cancel.cancelled.is_set())
        self.assertEqual(text, "partial work")
        self.assertIn("无任何输出活动", err)

    def test_idle_watchdog_does_not_kill_active_streaming_turn(self):
        # Emits events every 0.1s for 0.45s (> idle_timeout=0.25s total wall time) -> must succeed!
        code = (
            "import json, sys, time\n"
            "sys.stdin.buffer.read()\n"
            "for i in range(4):\n"
            "    print(json.dumps({'type':'thinking'}), flush=True)\n"
            "    time.sleep(0.1)\n"
            "print(json.dumps({'type':'final','text':'done','reason':{'kind':'completed'}}), flush=True)\n"
        )
        group = {"cwd": str(self.home), "name": "test", "perm": "standard"}
        with patch.object(agents, "play_sound"):
            with patch.object(agents, "build_command", return_value=[sys.executable, "-c", code]):
                text, err = agents.run_turn(
                    {"id": "dsh"}, {"name": "dsh-1", "model": None, "session_id": None}, group,
                    "hi", lambda _: None, lambda _: None, agents.TurnCancellation(), idle_timeout=0.28
                )
        self.assertEqual((text, err), ("done", ""))

    def test_codex_non_retryable_error_without_turn_completed_exits_promptly(self):
        code = '''
import json, sys, time
for line in sys.stdin:
    req = json.loads(line)
    m = req["method"]
    if m == "initialized":
        continue
    res = {"thread": {"id": "s-err"}} if m == "thread/start" else {}
    print(json.dumps({"id": req["id"], "result": res}), flush=True)
    if m == "turn/start":
        print(json.dumps({"method": "error", "params": {"willRetry": False, "error": {"message": "upstream EOF"}}}), flush=True)
        time.sleep(60)
'''
        member = {"name": "codex-1", "model": None, "session_id": None}
        group = {"cwd": str(self.home), "name": "test", "perm": "standard"}
        with patch.object(agents, "EXIT_GRACE_TIMEOUT", 0.2), patch.object(agents, "play_sound"):
            with patch.object(agents, "build_command", return_value=[sys.executable, "-c", code]):
                text, err = agents.run_turn(
                    {"id": "codex"}, member, group, "question", lambda _: None,
                    lambda sid: member.update(session_id=sid), agents.TurnCancellation(), idle_timeout=5
                )
        self.assertEqual(text, "")
        self.assertIn("upstream EOF", err)
