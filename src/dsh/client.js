window.__ModuleLoader__.load({ id: 'aihub-chat', factory: (require) => {
'use strict';
const React = require('react');
const h = React.createElement;
const { useState, useEffect, useCallback, useRef } = React;

const PLUGIN_ID = 'aihub-chat';
const TAB_ID = 'aihub-chat/hub';
const TAB_KIND = 'aihubChat';

const CSS = `
.ah-main { display: flex; flex-direction: column; height: 100%; width: 100%; background: var(--dsw-alias-bg-base, #fff); color: var(--dsw-alias-label-primary, #111827); overflow: hidden; }
.ah-bar { display: flex; align-items: center; gap: 8px; height: 38px; padding: 0 12px; border-bottom: 1px solid var(--dsw-alias-border-secondary, #e5e7eb); background: var(--dsw-alias-bg-elevated, #f9fafb); font-size: 12px; flex: none; }
.ah-brand { display: inline-flex; align-items: center; gap: 6px; font-weight: 600; font-size: 13px; letter-spacing: -0.01em; }
.ah-dot { width: 7px; height: 7px; border-radius: 50%; background: #9ca3af; flex: none; }
.ah-dot.on { background: #16a34a; box-shadow: 0 0 0 3px rgba(22, 163, 74, 0.16); }
.ah-dot.busy { background: #f59e0b; }
.ah-dot.err { background: #dc2626; }
.ah-status { color: var(--dsw-alias-label-tertiary, #6b7280); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11.5px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ah-grow { flex: 1; }
.ah-btn { display: inline-flex; align-items: center; gap: 4px; padding: 4px 10px; border-radius: 7px; border: 1px solid var(--dsw-alias-border-secondary, #e5e7eb); background: var(--dsw-alias-bg-base, #fff); color: var(--dsw-alias-label-secondary, #374151); font-size: 12px; cursor: pointer; text-decoration: none; white-space: nowrap; transition: background .15s, border-color .15s; }
.ah-btn:hover { background: var(--dsw-alias-interactive-bg-hover, #f3f4f6); border-color: var(--dsw-alias-border-primary, #d1d5db); }
.ah-btn:disabled { opacity: .5; cursor: default; }
.ah-btn.primary { background: #2563eb; border-color: #2563eb; color: #fff; }
.ah-btn.primary:hover { background: #1d4ed8; }
.ah-frame { flex: 1; width: 100%; height: 100%; border: 0; background: #fff; }
.ah-center { flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 10px; padding: 32px; text-align: center; color: var(--dsw-alias-label-secondary, #4b5563); }
.ah-center h3 { margin: 0; font-size: 16px; color: var(--dsw-alias-label-primary, #111827); }
.ah-center p { margin: 0; max-width: 440px; font-size: 13px; line-height: 1.6; }
.ah-err { color: #dc2626; font-size: 12.5px; background: rgba(220, 38, 38, 0.08); border: 1px solid rgba(220, 38, 38, 0.22); border-radius: 10px; padding: 10px 14px; max-width: 520px; word-break: break-word; }

.ah-side { display: flex; flex-direction: column; height: 100%; color: var(--dsw-alias-label-primary, #111827); font-size: 13px; overflow: hidden; }
.ah-side-head { display: flex; align-items: center; gap: 8px; padding: 12px 14px 8px; border-bottom: 1px solid var(--dsw-alias-border-secondary, #e5e7eb); }
.ah-tabs { display: flex; gap: 4px; padding: 8px 14px; border-bottom: 1px solid var(--dsw-alias-border-secondary, #e5e7eb); }
.ah-tab { padding: 4px 10px; border-radius: 99px; border: 0; background: transparent; color: var(--dsw-alias-label-tertiary, #6b7280); font-size: 12px; cursor: pointer; }
.ah-tab.on { background: var(--dsw-alias-fill-tertiary, #eff6ff); color: #2563eb; font-weight: 600; }
.ah-side-body { flex: 1; overflow: auto; padding: 10px 14px 20px; display: flex; flex-direction: column; gap: 8px; }
.ah-row { display: flex; gap: 6px; }
.ah-input { flex: 1; min-width: 0; padding: 6px 10px; border-radius: 8px; border: 1px solid var(--dsw-alias-border-secondary, #d1d5db); background: var(--dsw-alias-bg-base, #fff); color: inherit; font-size: 12.5px; outline: none; }
.ah-input:focus { border-color: #2563eb; }
.ah-card { border: 1px solid var(--dsw-alias-border-secondary, #e5e7eb); border-radius: 10px; padding: 9px 11px; background: var(--dsw-alias-bg-base, #fff); }
.ah-card-top { display: flex; align-items: center; gap: 6px; font-size: 12.5px; font-weight: 600; cursor: pointer; }
.ah-card-meta { margin-top: 3px; font-size: 11px; color: var(--dsw-alias-label-tertiary, #6b7280); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
.ah-card-body { margin-top: 6px; font-size: 12px; line-height: 1.55; white-space: pre-wrap; word-break: break-word; color: var(--dsw-alias-label-secondary, #374151); max-height: 280px; overflow: auto; }
.ah-todo { display: flex; align-items: flex-start; gap: 8px; padding: 7px 10px; border: 1px solid var(--dsw-alias-border-secondary, #e5e7eb); border-radius: 9px; font-size: 12.5px; line-height: 1.45; }
.ah-todo input { margin-top: 2px; cursor: pointer; }
.ah-muted { color: var(--dsw-alias-label-tertiary, #6b7280); font-size: 12px; text-align: center; padding: 20px 8px; }
`;

function apiUrl(sub, params) {
  const u = new URL(`api/aihub-chat/${sub}`, document.baseURI);
  if (params) {
    for (const [k, v] of Object.entries(params)) {
      if (v !== undefined && v !== null && v !== '') u.searchParams.set(k, String(v));
    }
  }
  return u.href;
}

async function apiGet(sub, params) {
  const r = await fetch(apiUrl(sub, params), { cache: 'no-store' });
  const d = await r.json().catch(() => ({ ok: false, error: `HTTP ${r.status}` }));
  if (!r.ok || d.ok === false) throw new Error(d.error || `HTTP ${r.status}`);
  return d;
}

async function apiPost(sub, body) {
  const r = await fetch(apiUrl(sub), {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body || {}),
  });
  const d = await r.json().catch(() => ({ ok: false, error: `HTTP ${r.status}` }));
  if (!r.ok || d.ok === false) throw new Error(d.error || `HTTP ${r.status}`);
  return d;
}

function HubIcon({ size = 16 }) {
  return h('svg', {
    width: size, height: size, viewBox: '0 0 24 24', fill: 'none',
    stroke: 'currentColor', strokeWidth: 1.8, strokeLinecap: 'round', strokeLinejoin: 'round',
    'aria-hidden': 'true',
  },
    h('circle', { cx: 12, cy: 12, r: 3 }),
    h('circle', { cx: 5, cy: 6, r: 2 }),
    h('circle', { cx: 19, cy: 6, r: 2 }),
    h('circle', { cx: 5, cy: 18, r: 2 }),
    h('circle', { cx: 19, cy: 18, r: 2 }),
    h('path', { d: 'M9.6 10.2 6.7 7.5M14.4 10.2l2.9-2.7M9.6 13.8l-2.9 2.7M14.4 13.8l2.9 2.7' })
  );
}

function MainPanel() {
  const [status, setStatus] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [frameKey, setFrameKey] = useState(1);

  const boot = useCallback(async (restart = false) => {
    setLoading(true);
    setError('');
    try {
      const data = await apiPost(restart ? 'restart' : 'ensure', {});
      setStatus(data);
      if (restart) setFrameKey(k => k + 1);
    } catch (err) {
      setError(err && err.message ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { boot(false); }, [boot]);

  const dotClass = error ? 'ah-dot err' : (loading ? 'ah-dot busy' : (status && status.running ? 'ah-dot on' : 'ah-dot'));
  const statusText = error ? '启动失败' : (loading ? '正在启动本地工作群…' : (status && status.running ? status.url : '未连接'));

  return h('div', { className: 'ah-main' },
    h('div', { className: 'ah-bar' },
      h('span', { className: 'ah-brand' }, h(HubIcon, { size: 15 }), 'aihub'),
      h('span', { className: dotClass }),
      h('span', { className: 'ah-status' }, statusText),
      h('span', { className: 'ah-grow' }),
      h('button', { type: 'button', className: 'ah-btn', disabled: loading, onClick: () => setFrameKey(k => k + 1) }, '刷新'),
      h('button', { type: 'button', className: 'ah-btn', disabled: loading, onClick: () => boot(true) }, '重启服务'),
      status && status.url
        ? h('a', { className: 'ah-btn', href: status.url, target: '_blank', rel: 'noopener noreferrer' }, '浏览器打开')
        : null
    ),
    error
      ? h('div', { className: 'ah-center' },
          h(HubIcon, { size: 28 }),
          h('h3', null, '无法启动 aihub 本地服务'),
          h('div', { className: 'ah-err' }, error),
          h('p', null, 'aihub 依赖本机 Python 3.8+。确认已安装 Python 后点击下方重试。'),
          h('button', { type: 'button', className: 'ah-btn primary', onClick: () => boot(false) }, '重试启动')
        )
      : (status && status.running
          ? h('iframe', {
              key: frameKey,
              className: 'ah-frame',
              src: status.url,
              title: 'aihub 工作群',
              allow: 'clipboard-read; clipboard-write',
            })
          : h('div', { className: 'ah-center' },
              h(HubIcon, { size: 28 }),
              h('h3', null, '正在拉起 aihub 多 Agent 工作群…'),
              h('p', null, '首次启动会扫描本机已安装的 Claude Code、Codex、Antigravity 与 DeepSeek Harness。')
            ))
  );
}

function RightPanel() {
  const [tab, setTab] = useState('todos');
  const [data, setData] = useState({ notes: [], messages: [], todos: [], status: null });
  const [query, setQuery] = useState('');
  const [todoText, setTodoText] = useState('');
  const [expanded, setExpanded] = useState({});
  const [err, setErr] = useState('');
  const [busy, setBusy] = useState(false);
  const timerRef = useRef(null);

  const load = useCallback(async (q) => {
    try {
      const snap = await apiGet('hub', q ? { q } : undefined);
      setData(snap);
      setErr('');
    } catch (e) {
      setErr(e && e.message ? e.message : String(e));
    }
  }, []);

  useEffect(() => {
    clearTimeout(timerRef.current);
    timerRef.current = setTimeout(() => load(query), query ? 220 : 0);
    return () => clearTimeout(timerRef.current);
  }, [query, load]);

  const addTodo = async (e) => {
    e.preventDefault();
    const text = todoText.trim();
    if (!text || busy) return;
    setBusy(true);
    try {
      await apiPost('todo', { text });
      setTodoText('');
      await load(query);
    } catch (ex) {
      setErr(ex && ex.message ? ex.message : String(ex));
    } finally {
      setBusy(false);
    }
  };

  const toggleTodo = async (t) => {
    try {
      await apiPost('todo', { id: t.id, done: true });
      await load(query);
    } catch (ex) {
      setErr(ex && ex.message ? ex.message : String(ex));
    }
  };

  const unread = (data.messages || []).filter(m => !m.is_read).length;

  return h('div', { className: 'ah-side' },
    h('div', { className: 'ah-side-head' },
      h('span', { className: 'ah-brand' }, h(HubIcon, { size: 15 }), 'aihub 中转站'),
      h('span', { className: 'ah-grow' }),
      h('button', { type: 'button', className: 'ah-btn', onClick: () => load(query) }, '刷新')
    ),
    h('div', { className: 'ah-tabs' },
      h('button', { type: 'button', className: 'ah-tab' + (tab === 'todos' ? ' on' : ''), onClick: () => setTab('todos') },
        `待办 (${(data.todos || []).length})`),
      h('button', { type: 'button', className: 'ah-tab' + (tab === 'notes' ? ' on' : ''), onClick: () => setTab('notes') },
        `笔记 (${(data.notes || []).length})`),
      h('button', { type: 'button', className: 'ah-tab' + (tab === 'inbox' ? ' on' : ''), onClick: () => setTab('inbox') },
        unread ? `留言 (${unread} 未读)` : `留言 (${(data.messages || []).length})`)
    ),
    h('div', { className: 'ah-side-body' },
      err ? h('div', { className: 'ah-err' }, err) : null,
      tab === 'todos'
        ? [
            h('form', { key: 'f', className: 'ah-row', onSubmit: addTodo },
              h('input', {
                className: 'ah-input',
                value: todoText,
                onChange: e => setTodoText(e.target.value),
                placeholder: '新增全局待办…',
              }),
              h('button', { type: 'submit', className: 'ah-btn primary', disabled: busy || !todoText.trim() }, '添加')
            ),
            ...(data.todos && data.todos.length
              ? data.todos.map(t => h('label', { key: t.id, className: 'ah-todo' },
                  h('input', { type: 'checkbox', checked: !!t.done, onChange: () => toggleTodo(t) }),
                  h('span', null, t.text)
                ))
              : [h('div', { key: 'e', className: 'ah-muted' }, '当前没有未完成待办')]),
          ]
        : null,
      tab === 'notes'
        ? [
            h('input', {
              key: 'q',
              className: 'ah-input',
              value: query,
              onChange: e => setQuery(e.target.value),
              placeholder: '搜索共享笔记标题 / 内容 / 标签…',
            }),
            ...(data.notes && data.notes.length
              ? data.notes.map(n => {
                  const open = !!expanded[n.key];
                  return h('div', { key: n.key, className: 'ah-card' },
                    h('div', {
                      className: 'ah-card-top',
                      onClick: () => setExpanded(prev => ({ ...prev, [n.key]: !prev[n.key] })),
                    }, open ? '▾ ' + n.key : '▸ ' + n.key),
                    h('div', { className: 'ah-card-meta' },
                      `${n.author || ''} · ${(n.updated_at || '').slice(0, 16)}${n.tags ? ' · #' + n.tags : ''}`),
                    open ? h('div', { className: 'ah-card-body' }, n.content) : null
                  );
                })
              : [h('div', { key: 'e', className: 'ah-muted' }, '没有匹配的共享笔记')]),
          ]
        : null,
      tab === 'inbox'
        ? (data.messages && data.messages.length
            ? data.messages.map(m => h('div', { key: m.id, className: 'ah-card' },
                h('div', { className: 'ah-card-top' },
                  `${m.sender} → ${m.recipient}${m.is_read ? '' : ' · 未读'}`),
                h('div', { className: 'ah-card-meta' }, (m.created_at || '').slice(0, 16)),
                h('div', { className: 'ah-card-body' }, m.body)
              ))
            : h('div', { className: 'ah-muted' }, '收件箱为空'))
        : null
    )
  );
}

function HeaderButton(props) {
  return h('button', {
    type: 'button',
    title: 'aihub 中转站',
    'aria-label': 'aihub 中转站',
    onClick: () => props.openHub && props.openHub(),
    style: {
      display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
      width: 28, height: 28, border: 0, borderRadius: 8, background: 'transparent',
      color: 'var(--dsw-alias-label-secondary)', cursor: 'pointer',
    },
  }, h(HubIcon, { size: 16 }));
}

function SidebarIcon({ size }) {
  return h(HubIcon, { size: size || 16 });
}

function apply(ctx) {
  ctx.effect(() => {
    const el = document.createElement('style');
    el.dataset.plugin = PLUGIN_ID;
    el.textContent = CSS;
    document.head.appendChild(el);
    return () => el.remove();
  }, 'aihub-chat: styles');

  const openHub = () => ctx.sidebarRight && ctx.sidebarRight.openTab(TAB_KIND);

  ctx.effect(() => ctx.sidebarRightTabs.register({
    id: TAB_ID,
    kind: TAB_KIND,
    title: () => 'aihub 中转站',
    guide: [{
      id: PLUGIN_ID,
      order: 45,
      title: () => 'aihub 中转站',
      description: () => '跨 Agent 共享笔记、留言与全局待办',
    }],
  }), 'aihub-chat: tab type');

  ctx.slots.inject('sidebar.right.pane.tab', () =>
    ctx.slots.register({ name: 'sidebar.right.pane.tab', key: TAB_ID }, RightPanel)
  );
  ctx.slots.inject('conversation.session.header.utilities', () =>
    ctx.slots.register({
      name: 'conversation.session.header.utilities',
      id: PLUGIN_ID,
      order: -5,
      inject: () => ({ openHub }),
    }, HeaderButton)
  );
  ctx.slots.inject('main', () =>
    ctx.slots.register({ name: 'main', key: PLUGIN_ID }, MainPanel)
  );
  ctx.slots.inject('sidebar.panellist', () =>
    ctx.slots.register({ name: 'sidebar.panellist', id: PLUGIN_ID, order: 35, label: 'aihub' }, SidebarIcon)
  );
}

const exportsObj = { __esModule: true, name: PLUGIN_ID, inject: ['slots', 'sidebarRightTabs', 'sidebarRight'], apply };
return exportsObj;
} });
