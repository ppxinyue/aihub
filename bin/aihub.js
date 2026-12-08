#!/usr/bin/env node
// aihub 的 npm 入口：aihub 本体是纯 Python（只用标准库），这里只做三件事——
//   1. 找到本机的 Python 3.8+
//   2. 把代码同步到一个固定位置（默认 ~/.aihub），这样登记在各 agent 里的路径不会因为
//      换 node 版本、npx 缓存清理而失效；数据在 ~/.aihub/data，升级不受影响
//   3. 把命令行参数原样交给 aihub.py
'use strict';
const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawnSync } = require('child_process');

const PKG_DIR = path.join(__dirname, '..');
const VERSION = require(path.join(PKG_DIR, 'package.json')).version;
const HOME_DIR = process.env.AIHUB_HOME || path.join(os.homedir(), '.aihub');
const FILES = ['aihub.py', 'chat.py', 'chat.html', 'onboard.py', 'hooks/ai-sound.sh'];

function findPython() {
  const candidates = process.platform === 'win32'
    ? [['py', ['-3']], ['python', []], ['python3', []]]
    : [['python3', []], ['python', []]];
  const probe = 'import sys, sqlite3; sys.exit(0 if sys.version_info >= (3, 8) else 1)';
  for (const [cmd, pre] of candidates) {
    const r = spawnSync(cmd, [...pre, '-c', probe], { stdio: 'ignore' });
    if (!r.error && r.status === 0) return [cmd, pre];
  }
  return null;
}

function syncCode() {
  const stamp = path.join(HOME_DIR, '.npm-version');
  let current = '';
  try { current = fs.readFileSync(stamp, 'utf8').trim(); } catch (_) {}
  const complete = FILES.every(f => fs.existsSync(path.join(HOME_DIR, f)));
  if (current === VERSION && complete) return;
  if (fs.existsSync(path.join(HOME_DIR, '.git'))) return; // 那里是一份 git clone：用它自己的代码，不覆盖
  for (const f of FILES) {
    const to = path.join(HOME_DIR, f);
    fs.mkdirSync(path.dirname(to), { recursive: true });
    fs.copyFileSync(path.join(PKG_DIR, f), to);
  }
  if (process.platform !== 'win32') fs.chmodSync(path.join(HOME_DIR, 'hooks/ai-sound.sh'), 0o755);
  fs.writeFileSync(stamp, VERSION + '\n');
}

const py = findPython();
if (!py) {
  console.error(process.platform === 'win32'
    ? 'aihub 需要 Python 3.8 以上，但没有找到。\n安装：winget install Python.Python.3.12  （或 https://www.python.org/downloads/ ），然后新开一个终端重试。\naihub needs Python 3.8+: install it, open a new terminal and try again.'
    : 'aihub 需要 Python 3.8 以上，但没有找到。\nmacOS：xcode-select --install 或 brew install python；Linux：用包管理器安装 python3。然后重试。');
  process.exit(1);
}
try {
  syncCode();
} catch (e) {
  console.error('aihub：没能把代码放到 ' + HOME_DIR + '：' + e.message);
  process.exit(1);
}
// 全局安装（npm install -g）时 npm 已经把 aihub 命令放进 PATH，告诉 Python 那边不用再装一个；
// 用 npx 临时运行时没有这个命令，由 aihub setup 自己装。
const VIA_GLOBAL = !/[\\/]_npx[\\/]/.test(__dirname);
const [cmd, pre] = py;
const r = spawnSync(cmd, [...pre, path.join(HOME_DIR, 'aihub.py'), ...process.argv.slice(2)], {
  stdio: 'inherit',
  env: Object.assign({}, process.env, { PYTHONUTF8: '1' }, VIA_GLOBAL ? { AIHUB_VIA_NPM: '1' } : {}),
});
if (r.error) { console.error('aihub：启动 Python 失败：' + r.error.message); process.exit(1); }
process.exit(r.status === null ? 1 : r.status);
