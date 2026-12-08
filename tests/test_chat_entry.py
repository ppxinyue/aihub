import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import urlsplit


SOURCE = Path(__file__).resolve().parents[1] / "src"
# The entry point runs in another process with discovery replaced before startup.
START = """
import sys
import aihub
import chat
chat.scan_agents = lambda: {}
chat.PID_FILE = sys.argv[1]
chat.RUN_DIR = sys.argv[2]
sys.exit(aihub.main(["chat", *sys.argv[3:]]))
"""


class ChatEntryTests(unittest.TestCase):
    def test_foreground_start_and_stop_through_cli(self):
        with tempfile.TemporaryDirectory(prefix="aihub entry ") as directory:
            root = Path(directory)
            pid_file = root / "run" / "chat.json"
            env = dict(os.environ, PYTHONPATH=str(SOURCE), PYTHONUTF8="1", AIHUB_DB=str(root / "test.db"))
            command = [sys.executable, "-u", "-c", START, str(pid_file), str(pid_file.parent)]
            with (root / "chat.log").open("w+b") as log:
                with subprocess.Popen(command + ["--port", "0", "--no-open"], cwd=root, env=env,
                                      stdout=log, stderr=subprocess.STDOUT) as server:
                    try:
                        deadline = time.monotonic() + 10
                        while time.monotonic() < deadline and server.poll() is None:
                            try:
                                info = json.loads(pid_file.read_text(encoding="utf-8"))
                                break
                            except (FileNotFoundError, ValueError):
                                time.sleep(0.02)
                        else:
                            log.seek(0)
                            self.fail(log.read().decode("utf-8", "replace"))
                        self.assertGreater(info["pid"], 0)
                        if os.name != "nt":
                            self.assertEqual(info["pid"], server.pid)
                        url = urlsplit(info["url"])
                        self.assertEqual(url.hostname, "127.0.0.1")
                        client = http.client.HTTPConnection(url.hostname, url.port, timeout=5)
                        try:
                            client.request("GET", "/api/state")
                            with client.getresponse() as response:
                                self.assertEqual(response.status, 200)
                                self.assertEqual(json.load(response)["agents"], [])
                        finally:
                            client.close()
                        stopped = subprocess.run(command + ["--stop"], cwd=root, env=env,
                                                 capture_output=True, encoding="utf-8", timeout=10)
                        self.assertEqual(stopped.returncode, 0, stopped.stderr)
                        server.wait(timeout=10)
                        self.assertFalse(pid_file.exists())
                    finally:
                        if server.poll() is None:
                            server.kill()
                            server.wait(timeout=5)

    def test_detached_chat_starts_on_port_and_stops(self):
        with tempfile.TemporaryDirectory(prefix="aihub detached ") as directory:
            root = Path(directory)
            shutil.copytree(SOURCE, root / "src", ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copy2(SOURCE.parent / "package.json", root)
            with (root / "src" / "aihub_runtime" / "agents.py").open("a", encoding="utf-8") as adapter:
                adapter.write("\n# Simulate a clean machine with no agents.\nscan_agents = dict\n")
            env = dict(os.environ, PYTHONUTF8="1", AIHUB_DB=str(root / "test.db"))
            command = [sys.executable, str(root / "src" / "aihub.py"), "chat"]
            pid_file = root / "data" / "run" / "chat.json"

            def cli(*args):
                return subprocess.run(command + list(args), cwd=root, env=env, capture_output=True,
                                      encoding="utf-8", timeout=75)

            def exit_service():
                if pid_file.exists():
                    result = cli("--stop")
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                # A POSIX stop sends SIGTERM first; allow the listener and log handles to close.
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and pid_file.exists():
                    time.sleep(0.02)

            try:
                started = cli("--detach", "--no-open", "--port", "0")
                self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
                info = json.loads(pid_file.read_text(encoding="utf-8"))
                self.assertIn(info["url"], started.stdout)
                self.assertTrue(info["start_id"])
                self.assertEqual(cli("--detach", "--no-open").returncode, 0)
            finally:
                exit_service()
            self.assertFalse(pid_file.exists())
