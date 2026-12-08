# 开发与 CI

开发环境通过 uv 管理。Python 运行时只使用标准库，npm 安装需要 Node.js 14+。运行 Git checkout 时，可以直接用 Python 3.8+ 执行 `src/aihub.py`。

```sh
uv sync --locked
uv run --locked ruff check src tests scripts
PYTHONPATH=src uv run --locked python -m unittest discover -s tests -v
uv run --locked python scripts/check_npm.py
```

PowerShell 中先执行 `$env:PYTHONPATH = "src"`，再执行测试命令的 `uv run` 部分。npm 检查会打包并在临时前缀中离线安装，不会使用本机已安装的 aihub 或数据库。需要覆盖率报告时，在 Python 3.10+ 环境中运行以下命令，并将 `PYTHONPATH` 设为 `src`。

```sh
uv run --locked coverage run -m unittest discover -s tests -v
uv run --locked coverage combine
uv run --locked coverage report -m
```

## 模块边界

| 位置 | 职责 |
|---|---|
| `src/aihub.py` | CLI、stdio MCP 和共享笔记／留言用例。CLI 与 MCP 复用同一个 `Hub` |
| `src/chat.py`、`src/onboard.py` | Web 服务启停和端口选择，以及 Agent 配置的接入、查询与撤销 |
| `src/aihub_runtime/http.py` | HTTP 路由、请求校验、文件传输和 SSE |
| `src/aihub_runtime/chat_service.py` | 群组、成员、消息、设置与待办，解析 @ 和回复目标，写 SQLite 后发布事件 |
| `src/aihub_runtime/sessions.py` | 每个成员的串行队列、取消和会话 ID 保存，成员之间可并行 |
| `src/aihub_runtime/agents.py` | 本机发现、Agent 子进程和命令参数、连接测试、JSON／JSON-RPC 输出解析 |
| `src/aihub_runtime/storage.py` | SQLite 连接、事务、两组表结构与群聊旧库迁移 |
| `src/aihub_runtime/attachments.py` | 附件存取和转发给 Agent 的提示词 |

群聊发送的调用链为 `HTTP → ChatService → Sessions → Agent 子进程`。已有的原生会话 ID 写回成员表，最终回复先落库再通过 SSE 更新页面。队列和 SSE 订阅归当前服务进程所有。CLI/MCP 与 Web 共用 SQLite 文件，持有各自的连接。旧表使用增量迁移，待办历史在同一写事务中补齐。

## CI 与发布

CI 对 PR 和推送到 `main` 的提交运行。七个任务覆盖 Python 3.8 至 3.14，每个 Python 小版本选择一个平台，合计覆盖 Linux、macOS 和 Windows。Linux 的 Python 3.14 任务运行 Ruff 和覆盖率，三平台各跑一次 npm 打包安装检查，其中 Linux 使用最低支持的 Node.js 14。

发布版本以 `package.json` 为准，npm 同步标记和 MCP 版本从该文件读取。`package.json` 的 `files` 决定 tarball 内容，`src/npm/aihub.js` 将运行所需的 Python 源码、页面、版本清单和提示音脚本同步到 `AIHUB_HOME`。修改运行文件后，用 `scripts/check_npm.py` 验证打包和同步清单。
