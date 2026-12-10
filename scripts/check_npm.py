"""Build and install the tarball, then check the published command and upgrade path."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def run(command, *, cwd, env, input=None):
    result = subprocess.run(command, cwd=cwd, env=env, input=input, capture_output=True,
                            encoding="utf-8", errors="replace", timeout=60)
    if result.returncode:
        raise RuntimeError("%r exited with %d\n%s\n%s" %
                           (command, result.returncode, result.stdout, result.stderr))
    return result.stdout


def check(root):
    npm = shutil.which("npm")
    if not npm:
        raise RuntimeError("npm is required to build the release tarball")
    manifest = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
    home, prefix = root / "synced code", root / "npm prefix"
    env = dict(os.environ, AIHUB_HOME=str(home), PYTHONUTF8="1",
               npm_config_cache=str(root / "npm cache"), npm_config_update_notifier="false")
    env.pop("AIHUB_DB", None)
    packed = json.loads(run([npm, "pack", "--json", str(ROOT)], cwd=root, env=env))[0]
    all_files = {file["path"] for file in packed["files"]}
    runtime = {"package.json", "src/chat.html", "hooks/ai-sound.sh"}
    runtime.update(p.relative_to(ROOT).as_posix() for p in (ROOT / "src").rglob("*.py"))
    expected = runtime | {
        manifest["bin"]["aihub"],
        "LICENSE",
        "README.md",
        "README.zh-CN.md",
        "cordis.patch.yml",
    }
    expected.update(p.relative_to(ROOT).as_posix() for p in (ROOT / "src" / "dsh").glob("*") if p.is_file())
    expected.update(p.relative_to(ROOT).as_posix() for p in (ROOT / "docs").rglob("*.md"))
    if all_files != expected:
        raise AssertionError("Missing package files: %s\nUnexpected package files: %s" %
                             (sorted(expected - all_files), sorted(all_files - expected)))
    print("Packed %d expected files (%s)" % (len(all_files), packed["filename"]), flush=True)
    run([npm, "install", "--global", "--prefix", str(prefix), "--offline", "--no-audit",
         "--no-fund", str(root / packed["filename"])], cwd=root, env=env)
    cli = str(prefix / "aihub.cmd" if os.name == "nt" else prefix / "bin" / "aihub")

    def aihub(*args):
        return run([cli, *args], cwd=root, env=env)

    aihub("--help")
    aihub("chat", "--help")
    aihub("setup", "--help")
    aihub("save", "upgrade-note", "saved before resync")
    aihub("send", "other", "mail before resync")
    # Simulate a 1.0.0 layout and stamp using the same data directory.
    shutil.rmtree(home / "src")
    legacy = home / "aihub.py"
    legacy.write_text("raise SystemExit(42)\n", encoding="utf-8")
    assert "saved before resync" in aihub("get", "upgrade-note")
    assert "mail before resync" in aihub("--as", "other", "inbox")
    modules = prefix / "node_modules" if os.name == "nt" else prefix / "lib" / "node_modules"
    installed = modules / manifest["name"]
    for file in runtime:
        assert (home / file).read_bytes() == (installed / file).read_bytes(), file
        if file != "package.json":  # npm 6 adds installation metadata to its installed manifest.
            assert (installed / file).read_bytes() == (ROOT / file).read_bytes(), file
    if os.name != "nt":
        assert os.access(home / "hooks" / "ai-sound.sh", os.X_OK)
    request = '{"jsonrpc":"2.0","id":1,"method":"initialize"}\n'
    response = json.loads(run([sys.executable, str(legacy), "mcp"], cwd=root, env=env, input=request))
    assert response["result"]["serverInfo"]["version"] == manifest["version"]
    print("Installed CLI, runtime sync, retained SQLite data and legacy MCP entry passed.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="aihub npm ") as directory:
        check(Path(directory))
