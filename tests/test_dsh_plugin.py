import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def node_major():
    node = shutil.which("node")
    if not node:
        return None
    res = subprocess.run([node, "-p", "process.versions.node.split('.')[0]"], capture_output=True, text=True, timeout=10)
    if res.returncode != 0:
        return None
    try:
        return int(res.stdout.strip())
    except ValueError:
        return None


class DshPluginTests(unittest.TestCase):
    def test_package_manifest_declares_valid_dsh_plugin_metadata(self):
        manifest = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "aihub-chat")
        self.assertEqual(manifest["main"], "src/dsh/index.mjs")
        self.assertEqual(manifest["dsh"]["bundle"]["patch"], "./cordis.patch.yml")
        self.assertEqual(manifest["dsh"]["client"]["platform"], "web")
        for key in (".", "./client", "./cordis.patch.yml", "./package.json"):
            target = manifest["exports"][key]
            self.assertTrue((ROOT / target).is_file(), f"Missing export target: {target}")
        patch_text = (ROOT / "cordis.patch.yml").read_text(encoding="utf-8")
        self.assertIn("name: 'aihub-chat'", patch_text)
        client_text = (ROOT / "src" / "dsh" / "client.js").read_text(encoding="utf-8")
        self.assertIn("window.__ModuleLoader__.load({ id: 'aihub-chat'", client_text)

    def test_dsh_runtime_tools_and_routes_end_to_end(self):
        major = node_major()
        if not major or major < 18:
            self.skipTest("Node.js 18+ required to exercise ESM DSH runtime helpers")
        with tempfile.TemporaryDirectory(prefix="aihub dsh ") as directory:
            home = Path(directory) / "aihub-home"
            script = r"""
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';

const [pkgDir, homeDir] = process.argv.slice(1);
const mod = await import(pathToFileURL(pkgDir + '/src/dsh/runtime.mjs').href);

const synced = mod.syncRuntime(pkgDir, homeDir);
assert.equal(synced.synced, true);
assert.equal(mod.syncRuntime(pkgDir, homeDir).synced, false);

const rt = mod.createRuntime({ pkgDir, homeDir, port: 59999 });
const tools = Object.fromEntries(mod.createToolSpecs(rt).map(t => [t.name, t]));
for (const name of ['aihub_overview', 'aihub_note_search', 'aihub_note_get', 'aihub_note_save', 'aihub_message_send', 'aihub_message_inbox']) {
  assert.ok(tools[name], `missing tool ${name}`);
}

await tools.aihub_note_save.execute({ key: 'dsh/test', content: 'hello from dsh', tags: ['dsh', 'test'] });
const got = await tools.aihub_note_get.execute({ key: 'dsh/test' });
assert.match(got, /hello from dsh/);

const found = await tools.aihub_note_search.execute({ query: 'hello', tag: 'dsh' });
assert.match(found, /dsh\/test/);

await tools.aihub_message_send.execute({ to: 'codex', body: 'handoff to codex' });
await rt.runCli(['--as', 'codex', 'send', 'deepseek', 'hello from codex']);
const inbox = await tools.aihub_message_inbox.execute({ include_read: true });
assert.match(inbox, /hello from codex/);

const overview = await tools.aihub_overview.execute({});
assert.match(overview, /dsh\/test/);

const routes = Object.fromEntries(mod.createRoutes(rt).map(r => [`${r.methods[0]} ${r.path}`, r]));
const todoRes = await routes['POST /api/aihub-chat/todo'].fetch(new Request('http://127.0.0.1/api/aihub-chat/todo', {
  method: 'POST',
  headers: { 'content-type': 'application/json' },
  body: JSON.stringify({ text: 'Verify DSH plugin' }),
}));
const todoJson = await todoRes.json();
assert.equal(todoJson.ok, true);
assert.equal(todoJson.todo.text, 'Verify DSH plugin');

const hubRes = await routes['GET /api/aihub-chat/hub'].fetch(new Request('http://127.0.0.1/api/aihub-chat/hub?q=hello'));
const hubJson = await hubRes.json();
assert.equal(hubJson.ok, true);
assert.equal(hubJson.notes.length, 1);
assert.equal(hubJson.todos.length, 1);
assert.equal(hubJson.todos[0].text, 'Verify DSH plugin');

// Verify client bundle registers cleanly through DSH's __ModuleLoader__ contract
const fs = await import('node:fs');
const vm = await import('node:vm');
let loaded = null;
const sandbox = {
  window: { __ModuleLoader__: { load(entry) { loaded = entry; } } },
  document: {
    baseURI: 'http://127.0.0.1:3000/',
    createElement: () => ({ dataset: {}, textContent: '', remove() {} }),
    head: { appendChild() {} },
  },
  URL,
};
vm.runInNewContext(fs.readFileSync(pkgDir + '/src/dsh/client.js', 'utf8'), sandbox);
assert.equal(loaded.id, 'aihub-chat');
const fakeReact = { createElement: () => null, useState: () => [null, () => {}], useEffect: () => {}, useCallback: f => f, useRef: () => ({ current: null }) };
const clientMod = loaded.factory(id => (id === 'react' ? fakeReact : {}));
assert.equal(clientMod.name, 'aihub-chat');
const registeredSlots = [];
const registeredTabs = [];
clientMod.apply({
  effect: fn => fn(),
  sidebarRight: { openTab() {} },
  sidebarRightTabs: { register: item => registeredTabs.push(item) },
  slots: {
    inject: (_name, fn) => fn(),
    register: meta => registeredSlots.push(meta.name),
  },
});
assert.equal(registeredTabs.length, 1);
assert.deepEqual(registeredSlots.sort(), [
  'conversation.session.header.utilities',
  'main',
  'sidebar.panellist',
  'sidebar.right.pane.tab',
]);
console.log('DSH_RUNTIME_OK');
"""
            env = dict(os.environ, AIHUB_HOME=str(home), PYTHONUTF8="1")
            env.pop("AIHUB_DB", None)
            res = subprocess.run(
                [shutil.which("node"), "--input-type=module", "-e", script, str(ROOT), str(home)],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(res.returncode, 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}")
            self.assertIn("DSH_RUNTIME_OK", res.stdout)
