import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from aihub import Hub, VERSION
from aihub_runtime.storage import ChatStore, connect


ENTRY = Path(__file__).resolve().parents[1] / "src" / "aihub.py"


class HubTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="aihub test ")
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.db = self.tmp / "shared.db"

    def cli(self, *args, input=None, check=True):
        env = dict(os.environ, AIHUB_DB=str(self.db), PYTHONUTF8="1", AIHUB_AGENT="user")
        return subprocess.run([sys.executable, str(ENTRY), *args], input=input, capture_output=True,
                              cwd=self.tmp, env=env, encoding="utf-8", check=check, timeout=15)

    def test_cli_notes_mailbox_and_errors(self):
        self.cli("save", "记录", "-", "--tags", "dev,manual", input="本文_100%")
        self.cli("--as", "Codex", "save", "记录", "追加", "--append")
        note = self.cli("get", "记录").stdout
        self.assertIn("本文_100%", note)
        self.assertIn("追加", note)
        self.assertIn("记录", self.cli("search", "_100%", "--tag", "dev").stdout)
        self.assertNotIn("记录", self.cli("search", "_10_", "--tag", "dev").stdout)
        self.cli("--as", "Codex", "send", "all", "有新进度")
        self.assertIn("有新进度", self.cli("inbox").stdout)
        self.assertNotIn("有新进度", self.cli("inbox").stdout)
        self.assertIn("有新进度", self.cli("inbox", "--all").stdout)
        self.assertNotIn("有新进度", self.cli("--as", "codex", "inbox").stdout)
        self.cli("rm", "记录")
        missing = self.cli("get", "记录", check=False)
        self.assertEqual(missing.returncode, 1)
        self.assertIn("没有名为", missing.stderr)

    def test_cli_relative_database_path(self):
        self.db = Path("relative.db")
        self.cli("overview")
        self.assertTrue((self.tmp / self.db).is_file())

    def test_mcp_stdio_and_shared_database(self):
        def rpc(number, method, **params):
            return json.dumps({"jsonrpc": "2.0", "id": number, "method": method, "params": params})

        payload = "\n".join([
            "{",
            rpc(1, "initialize", protocolVersion="2024-11-05"),
            '{"jsonrpc":"2.0","method":"notifications/initialized"}',
            rpc(2, "tools/list"),
            rpc(3, "tools/call", name="note_save", arguments={"key": "测试", "content": "共享记录"}),
            rpc(4, "tools/call", name="note_get", arguments={"key": "missing"}),
            rpc(5, "unknown"),
            rpc(6, "ping"),
            "",
        ])
        result = self.cli("--as", "mock-agent", "mcp", input=payload)
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([reply["id"] for reply in replies], [None, 1, 2, 3, 4, 5, 6])
        self.assertEqual(replies[0]["error"]["code"], -32700)
        self.assertEqual(replies[1]["result"]["serverInfo"]["version"], VERSION)
        self.assertIn("note_save", {tool["name"] for tool in replies[2]["result"]["tools"]})
        self.assertNotIn("isError", replies[3]["result"])
        self.assertTrue(replies[4]["result"]["isError"])
        self.assertEqual(replies[5]["error"]["code"], -32601)
        self.assertEqual(replies[6]["result"], {})
        self.assertIn("共享记录", self.cli("get", "测试").stdout)

    def test_concurrent_appends(self):
        with closing(Hub("user", self.db)) as hub:
            hub.note_save("key", "initial")

        def append(number):
            with closing(Hub("mock", self.db)) as hub:
                hub.note_save("key", "entry-%02d" % number, append=True)

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(append, range(16)))
        with closing(Hub("user", self.db)) as hub:
            content = hub.note_get("key")["content"]
        self.assertEqual(content.count("initial"), 1)
        for number in range(16):
            self.assertEqual(content.count("entry-%02d" % number), 1)

    def test_legacy_schema_upgrade_and_idempotent_todo_backfill(self):
        with closing(Hub("user", self.db)) as hub:
            hub.note_save("old note", "preserve me")
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
                CREATE TABLE gc_groups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, cwd TEXT NOT NULL,
                    perm TEXT NOT NULL DEFAULT 'standard', created_at TEXT NOT NULL);
                CREATE TABLE gc_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, group_id INTEGER NOT NULL, sender TEXT NOT NULL,
                    kind TEXT NOT NULL, body TEXT NOT NULL, reply_to INTEGER, created_at TEXT NOT NULL);
                CREATE TABLE gc_todos (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL, done INTEGER NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
                INSERT INTO gc_groups VALUES(7, '旧群', '.', 'standard', '2024-01-01 01:00:00');
                INSERT INTO gc_messages VALUES(9, 7, 'user', 'user', 'old message', NULL, '2024-01-01 01:00:00');
                INSERT INTO gc_todos VALUES(11, 'old task', 1, '2024-01-01 01:00:00', '2024-01-02 02:00:00');
            """)

        def verify(_):
            with closing(ChatStore(self.db)) as chat:
                group = chat.one("SELECT * FROM gc_groups")
                self.assertEqual(group["id"], 7)
                for column in ("pinned_at", "archived_at", "hidden_at"):
                    self.assertIsNone(group[column])
                message = chat.one("SELECT * FROM gc_messages")
                self.assertEqual((message["id"], message["body"], message["attachments"]), (9, "old message", None))
                log = chat.q("SELECT * FROM gc_todo_log ORDER BY id")
                self.assertEqual([(r["action"], r["created_at"]) for r in log], [
                    ("add", "2024-01-01 01:00:00"), ("done", "2024-01-02 02:00:00")])

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(verify, range(8)))
        self.assertIn("preserve me", self.cli("get", "old note").stdout)

    def test_shared_connection_setup_on_new_file(self):
        def open_db(_):
            with closing(connect(self.db)) as db:
                return db.execute("PRAGMA journal_mode").fetchone()[0]

        with ThreadPoolExecutor(max_workers=6) as pool:
            self.assertEqual(list(pool.map(open_db, range(12))), ["wal"] * 12)
