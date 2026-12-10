// Pure Node runtime helpers for the DeepSeek Harness (dsh) plugin mode of aihub-chat.
// Kept free of @deepseek-ai/* imports so it can be unit-tested directly under plain Node.
import { execFile, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
export const DEFAULT_PKG_DIR = path.resolve(__dirname, '..', '..');
export const API_PREFIX = '/api/aihub-chat';

const LEGACY_ENTRY = "import os, runpy, sys\n"
  + "src = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'src')\n"
  + "sys.path.insert(0, src)\n"
  + "runpy.run_path(os.path.join(src, 'aihub.py'), run_name='__main__')\n";

function writeAtomic(destination, write) {
  const temporary = destination + '.' + process.pid + '.' + Math.random().toString(16).slice(2) + '.tmp';
  try {
    write(temporary);
    fs.renameSync(temporary, destination);
  } finally {
    if (fs.existsSync(temporary)) {
      try { fs.unlinkSync(temporary); } catch (_) {}
    }
  }
}

export function defaultHomeDir(env = process.env) {
  return env.AIHUB_HOME || path.join(os.homedir(), '.aihub');
}

export function findPython(env = process.env) {
  const candidates = [];
  if (env.AIHUB_PYTHON) candidates.push([env.AIHUB_PYTHON, []]);
  if (env.VIRTUAL_ENV) {
    const interpreter = process.platform === 'win32'
      ? path.join(env.VIRTUAL_ENV, 'Scripts', 'python.exe')
      : path.join(env.VIRTUAL_ENV, 'bin', 'python');
    candidates.push([interpreter, []]);
  }
  if (process.platform === 'win32') {
    candidates.push(['py', ['-3']], ['python', []], ['python3', []]);
  } else {
    candidates.push(['python3', []], ['python', []]);
  }
  const probe = 'import sys, sqlite3; sys.exit(0 if sys.version_info >= (3, 8) else 1)';
  for (const [cmd, pre] of candidates) {
    try {
      const r = spawnSync(cmd, [...pre, '-c', probe], { stdio: 'ignore', env });
      if (!r.error && r.status === 0) return [cmd, pre];
    } catch (_) {}
  }
  return null;
}

export function syncRuntime(pkgDir = DEFAULT_PKG_DIR, homeDir = defaultHomeDir()) {
  if (fs.existsSync(path.join(homeDir, '.git'))) return { synced: false, reason: 'git-checkout', homeDir };
  const pkgJson = JSON.parse(fs.readFileSync(path.join(pkgDir, 'package.json'), 'utf8'));
  const version = pkgJson.version || '0.0.0';
  const source = 'src';
  const runtime = path.join(source, 'aihub_runtime');
  const pyFiles = dir => fs.readdirSync(path.join(pkgDir, dir))
    .filter(name => name.endsWith('.py'))
    .map(name => path.join(dir, name));
  const files = ['package.json', path.join(source, 'chat.html'), 'hooks/ai-sound.sh',
    ...pyFiles(source), ...pyFiles(runtime)];
  const stamp = path.join(homeDir, '.npm-version');
  const legacy = path.join(homeDir, 'aihub.py');
  let current = '';
  try { current = fs.readFileSync(stamp, 'utf8').trim(); } catch (_) {}
  const complete = files.every(f => fs.existsSync(path.join(homeDir, f)));
  if (current === version && complete && fs.existsSync(legacy)) {
    return { synced: false, reason: 'up-to-date', homeDir, version };
  }
  for (const f of files) {
    const to = path.join(homeDir, f);
    fs.mkdirSync(path.dirname(to), { recursive: true });
    writeAtomic(to, tmp => fs.copyFileSync(path.join(pkgDir, f), tmp));
  }
  if (process.platform !== 'win32') {
    try { fs.chmodSync(path.join(homeDir, 'hooks/ai-sound.sh'), 0o755); } catch (_) {}
  }
  writeAtomic(legacy, tmp => fs.writeFileSync(tmp, LEGACY_ENTRY));
  writeAtomic(stamp, tmp => fs.writeFileSync(tmp, version + '\n'));
  return { synced: true, homeDir, version };
}

export function resolveEntry(pkgDir = DEFAULT_PKG_DIR, homeDir = defaultHomeDir()) {
  const synced = path.join(homeDir, 'src', 'aihub.py');
  if (fs.existsSync(synced)) return synced;
  const legacy = path.join(homeDir, 'aihub.py');
  if (fs.existsSync(legacy)) return legacy;
  return path.join(pkgDir, 'src', 'aihub.py');
}

function execPython(py, args, { env = process.env, cwd, timeout = 30000, signal } = {}) {
  const [cmd, pre] = py;
  return new Promise((resolve, reject) => {
    execFile(cmd, [...pre, ...args], {
      cwd,
      env: { ...env, PYTHONUTF8: '1' },
      timeout,
      maxBuffer: 4 * 1024 * 1024,
      signal,
    }, (error, stdout, stderr) => {
      if (error) {
        const msg = (stderr || stdout || error.message || String(error)).trim();
        reject(new Error(msg));
        return;
      }
      resolve({ stdout: String(stdout || ''), stderr: String(stderr || '') });
    });
  });
}

async function probeUrl(url, timeoutMs = 1500) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(url.replace(/\/+$/, '') + '/api/state', {
      cache: 'no-store',
      signal: controller.signal,
    });
    if (!res.ok) return null;
    const data = await res.json();
    if (!data || !Array.isArray(data.groups)) return null;
    return data;
  } catch (_) {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

export function createRuntime({ pkgDir = DEFAULT_PKG_DIR, homeDir = defaultHomeDir(), port = 8765, env = process.env } = {}) {
  let cachedPy;
  let ensuring = null;
  const childEnv = { ...env, AIHUB_HOME: homeDir, PYTHONUTF8: '1' };

  function python() {
    if (cachedPy === undefined) cachedPy = findPython(childEnv);
    return cachedPy;
  }

  function ensureSynced() {
    try { syncRuntime(pkgDir, homeDir); } catch (_) {}
    return resolveEntry(pkgDir, homeDir);
  }

  async function runCli(args, { timeout = 30000, signal } = {}) {
    const py = python();
    if (!py) throw new Error('未找到 Python 3.8+，请先安装 Python 后重试');
    const entry = ensureSynced();
    const { stdout } = await execPython(py, [entry, ...args], { env: childEnv, timeout, signal });
    return stdout.trim();
  }

  async function runHubPy(code, args = [], { timeout = 15000, signal } = {}) {
    const py = python();
    if (!py) throw new Error('未找到 Python 3.8+');
    const entry = ensureSynced();
    const srcDir = path.dirname(entry);
    const { stdout } = await execPython(py, ['-c', code, srcDir, ...args], { env: childEnv, timeout, signal });
    return JSON.parse(stdout);
  }

  async function getStatus() {
    const py = python();
    const runFile = path.join(homeDir, 'data', 'run', 'chat.json');
    let info = null;
    try { info = JSON.parse(fs.readFileSync(runFile, 'utf8')); } catch (_) {}

    const candidates = [];
    if (info && info.url) candidates.push({ url: info.url, pid: info.pid || null, port: info.port || null });
    const fallbackUrl = `http://127.0.0.1:${port}/`;
    if (!candidates.some(c => c.url.replace(/\/+$/, '') === fallbackUrl.replace(/\/+$/, ''))) {
      candidates.push({ url: fallbackUrl, pid: null, port });
    }

    for (const c of candidates) {
      const state = await probeUrl(c.url);
      if (state) {
        return {
          ok: true,
          running: true,
          url: c.url.endsWith('/') ? c.url : c.url + '/',
          port: c.port || Number(new URL(c.url).port) || port,
          pid: c.pid,
          python: py ? [py[0], ...py[1]].join(' ') : null,
          agents: (state.agents || []).map(a => ({ id: a.id, label: a.label })),
          groupsCount: (state.groups || []).length,
        };
      }
    }
    return {
      ok: true,
      running: false,
      url: fallbackUrl,
      port,
      pid: null,
      python: py ? [py[0], ...py[1]].join(' ') : null,
      agents: [],
      groupsCount: 0,
    };
  }

  async function ensureServer() {
    const current = await getStatus();
    if (current.running) return current;
    if (!ensuring) {
      ensuring = (async () => {
        await runCli(['chat', '--detach', '--no-open', '--port', String(port)], { timeout: 60000 });
        for (let i = 0; i < 20; i++) {
          const st = await getStatus();
          if (st.running) return st;
          await new Promise(r => setTimeout(r, 250));
        }
        throw new Error('aihub chat 已启动但端口未就绪，请查看 ~/.aihub/data/chat.log');
      })().finally(() => { ensuring = null; });
    }
    return ensuring;
  }

  async function restartServer() {
    try { await runCli(['chat', '--stop'], { timeout: 20000 }); } catch (_) {}
    return ensureServer();
  }

  async function hubSnapshot(query = '') {
    const script = [
      'import json, sys',
      'from contextlib import closing',
      'sys.path.insert(0, sys.argv[1])',
      'import aihub',
      'q = sys.argv[2] if len(sys.argv) > 2 else ""',
      'with closing(aihub.Hub("deepseek")) as hub:',
      '    notes = hub.note_search(query=q, limit=40 if q else 30)',
      '    msgs = hub.db.execute("SELECT m.id, m.sender, m.recipient, m.body, m.created_at, (r.msg_id IS NOT NULL) AS is_read FROM messages m LEFT JOIN reads r ON r.msg_id = m.id AND r.agent = \'deepseek\' WHERE m.recipient IN (\'deepseek\', \'all\') AND m.sender != \'deepseek\' ORDER BY m.id DESC LIMIT 20").fetchall()',
      '    todos = []',
      '    if hub.db.execute("SELECT name FROM sqlite_master WHERE type=\'table\' AND name=\'gc_todos\'").fetchone():',
      '        todos = hub.db.execute("SELECT id, text, done, created_at, updated_at FROM gc_todos WHERE done = 0 ORDER BY id DESC LIMIT 50").fetchall()',
      '    print(json.dumps({',
      '        "notes": notes,',
      '        "messages": [dict(r) for r in msgs],',
      '        "todos": [dict(r) for r in todos],',
      '    }, ensure_ascii=False))',
    ].join('\n');
    const snap = await runHubPy(script, [String(query || '')]);
    const status = await getStatus();
    if (status.running) {
      try {
        const res = await fetch(status.url.replace(/\/+$/, '') + '/api/todos', { cache: 'no-store' });
        if (res.ok) {
          const td = await res.json();
          if (td && Array.isArray(td.todos)) snap.todos = td.todos;
        }
      } catch (_) {}
    }
    return { ok: true, ...snap, status };
  }

  async function saveTodo(text, id = null, done = undefined) {
    const status = await getStatus();
    if (status.running) {
      const base = status.url.replace(/\/+$/, '');
      const endpoint = id ? `${base}/api/todos/${id}/update` : `${base}/api/todos`;
      const payload = {};
      if (text !== undefined) payload.text = text;
      if (done !== undefined) payload.done = !!done;
      const res = await fetch(endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-AIHub': '1' },
        body: JSON.stringify(payload),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
      return { ok: true, todo: data };
    }
    const script = [
      'import json, sys',
      'sys.path.insert(0, sys.argv[1])',
      'from aihub_runtime.chat_service import ChatService',
      'from aihub_runtime.paths import DB_PATH, GROUPS_DIR',
      'payload = json.loads(sys.argv[2])',
      'tid = payload.pop("id", None)',
      'svc = ChatService(DB_PATH, GROUPS_DIR, {})',
      'try:',
      '    todo = svc.save_todo(tid, payload)',
      '    print(json.dumps({"ok": True, "todo": todo}, ensure_ascii=False))',
      'finally:',
      '    svc.close()',
    ].join('\n');
    const payload = { id };
    if (text !== undefined) payload.text = text;
    if (done !== undefined) payload.done = !!done;
    return runHubPy(script, [JSON.stringify(payload)]);
  }

  return {
    homeDir,
    pkgDir,
    port,
    python,
    ensureSynced,
    runCli,
    getStatus,
    ensureServer,
    restartServer,
    hubSnapshot,
    saveTodo,
  };
}

export function createToolSpecs(rt) {
  return [
    {
      name: 'aihub_overview',
      description: '查看 aihub 跨 Agent 中转站概况：未读留言、已连接过的 AI（Claude Code / Codex / Antigravity / DeepSeek）与最近共享笔记。',
      parameters: { type: 'object', properties: {}, additionalProperties: false },
      async execute(_args, ctx) {
        return rt.runCli(['--as', 'deepseek', 'overview'], { signal: ctx?.signal });
      },
    },
    {
      name: 'aihub_note_search',
      description: '按关键词或标签搜索 aihub 共享笔记，了解其他 Agent 记录的项目背景、决策或交接信息。',
      parameters: {
        type: 'object',
        properties: {
          query: { type: 'string', description: '关键词（可选，留空列出全部笔记）' },
          tag: { type: 'string', description: '按标签过滤（可选）' },
        },
        additionalProperties: false,
      },
      async execute(args = {}, ctx) {
        const cli = ['--as', 'deepseek', 'search'];
        if (args.query) cli.push(String(args.query));
        if (args.tag) cli.push('--tag', String(args.tag));
        return rt.runCli(cli, { signal: ctx?.signal });
      },
    },
    {
      name: 'aihub_note_get',
      description: '读取一条 aihub 共享笔记的完整内容。',
      parameters: {
        type: 'object',
        properties: {
          key: { type: 'string', description: '笔记标题（精确匹配）' },
        },
        required: ['key'],
        additionalProperties: false,
      },
      async execute(args, ctx) {
        return rt.runCli(['--as', 'deepseek', 'get', String(args.key)], { signal: ctx?.signal });
      },
    },
    {
      name: 'aihub_note_save',
      description: '保存或追加一条 aihub 共享笔记，让本机其他 AI（Claude Code / Codex / Antigravity）也能看到。禁止写入密码、密钥等敏感信息。',
      parameters: {
        type: 'object',
        properties: {
          key: { type: 'string', description: '笔记标题，建议用「项目/主题」格式' },
          content: { type: 'string', description: '笔记正文' },
          tags: { type: 'array', items: { type: 'string' }, description: '标签列表（可选）' },
          append: { type: 'boolean', description: '为 true 时追加到已有笔记末尾（默认 false 覆盖）' },
        },
        required: ['key', 'content'],
        additionalProperties: false,
      },
      async execute(args, ctx) {
        const cli = ['--as', 'deepseek', 'save', String(args.key), String(args.content)];
        if (Array.isArray(args.tags) && args.tags.length) cli.push('--tag', args.tags.join(','));
        if (args.append) cli.push('--append');
        return rt.runCli(cli, { signal: ctx?.signal });
      },
    },
    {
      name: 'aihub_message_send',
      description: '给本机其他 AI（claude-code / codex / antigravity / user / all）发送跨 Agent 留言。对方看不到你的当前对话，请写清背景。',
      parameters: {
        type: 'object',
        properties: {
          to: { type: 'string', description: '收件人：claude-code、codex、antigravity、user 或 all' },
          body: { type: 'string', description: '留言正文' },
        },
        required: ['to', 'body'],
        additionalProperties: false,
      },
      async execute(args, ctx) {
        return rt.runCli(['--as', 'deepseek', 'send', String(args.to), String(args.body)], { signal: ctx?.signal });
      },
    },
    {
      name: 'aihub_message_inbox',
      description: '查看其他 AI 留给 deepseek 的收件箱留言。',
      parameters: {
        type: 'object',
        properties: {
          include_read: { type: 'boolean', description: '是否包含已读留言（默认仅看未读）' },
        },
        additionalProperties: false,
      },
      async execute(args = {}, ctx) {
        const cli = ['--as', 'deepseek', 'inbox'];
        if (args.include_read) cli.push('--all');
        return rt.runCli(cli, { signal: ctx?.signal });
      },
    },
  ];
}

function jsonResponse(obj, status = 200) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' },
  });
}

export function createRoutes(rt) {
  const route = (method, sub, handler) => ({
    path: `${API_PREFIX}/${sub}`,
    methods: [method],
    requestBody: 'buffered',
    fetch: async (request) => {
      try {
        const body = method === 'POST' ? (await request.json().catch(() => ({})) ?? {}) : {};
        const data = await handler({ url: new URL(request.url), body, signal: request.signal });
        return jsonResponse(data, 200);
      } catch (err) {
        return jsonResponse({ ok: false, error: err?.message || String(err) }, 400);
      }
    },
  });

  return [
    route('GET', 'status', () => rt.getStatus()),
    route('POST', 'ensure', () => rt.ensureServer()),
    route('POST', 'restart', () => rt.restartServer()),
    route('GET', 'hub', ({ url }) => rt.hubSnapshot(url.searchParams.get('q') || '')),
    route('POST', 'todo', ({ body }) => rt.saveTodo(body.text, body.id ?? null, body.done)),
    route('POST', 'note', async ({ body, signal }) => {
      const key = String(body.key || '').trim();
      const content = String(body.content || '').trim();
      if (!key || !content) throw new Error('笔记标题和内容不能为空');
      const cli = ['--as', 'deepseek', 'save', key, content];
      if (body.tags) cli.push('--tag', String(body.tags));
      if (body.append) cli.push('--append');
      const output = await rt.runCli(cli, { signal });
      return { ok: true, output };
    }),
  ];
}
