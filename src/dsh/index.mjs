// DeepSeek Harness (dsh) Cordis backend plugin entry for aihub-chat.
import { defineTool } from '@deepseek-ai/dsh-tools';
import { createRoutes, createRuntime, createToolSpecs, defaultHomeDir } from './runtime.mjs';

export const name = 'aihub-chat';

const stringOut = {
  schema: { type: 'string' },
  render: (_args, value) => [{ type: 'text', text: String(value ?? '') }],
};

export function apply(ctx, config = {}) {
  const homeDir = config.homeDir || defaultHomeDir();
  const port = Number(config.port) || 8765;
  const rt = createRuntime({ homeDir, port });

  // Sync runtime files lazily without blocking or crashing DSH startup.
  try { rt.ensureSynced(); } catch (err) {
    console.warn('[aihub-chat] runtime sync skipped:', err?.message || err);
  }

  ctx.inject(['tools'], (scope) => {
    for (const spec of createToolSpecs(rt)) {
      const { execute, ...definition } = spec;
      scope.tools.register(defineTool({
        ...definition,
        output: stringOut,
        execute: (args, exec) => execute(args, { signal: exec?.signal }),
      }));
    }
  });

  ctx.inject(['systemPrompt'], (scope) => {
    scope.systemPrompt.context({
      name: 'aihub-chat:guide',
      order: 4900,
      interpolate: false,
      text: () => [
        '# AI 中转站（aihub）',
        '本机已启用 aihub 插件，你可以直接调用 `aihub_overview`、`aihub_note_search`、`aihub_note_get`、`aihub_note_save`、`aihub_message_send`、`aihub_message_inbox` 原生工具与 Claude Code、Codex、Antigravity 共享笔记和留言。',
        '- 开始复杂任务时可先调 `aihub_overview` 查看其他 AI 留下的背景与留言。',
        '- 不要往共享笔记或留言中存密码、密钥等敏感信息。',
      ].join('\n'),
    });
  });

  ctx.inject(['connection'], (scope) => {
    for (const route of createRoutes(rt)) {
      scope.effect(() => scope.connection.fetch.register(route), `aihub-chat: ${route.path}`);
    }
  });
}
