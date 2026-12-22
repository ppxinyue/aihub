# aihub

[English](README.md) | **中文**

<p align="center">
  <img src="assets/hero-carousel.svg" alt="aihub — 本机多 Agent 协作中转站" width="100%">
</p>
<p align="center">
  <a href="assets/banner-pixelart.jpg">像素风海报</a> ·
  <a href="assets/banner-infographic.jpg">架构信息图</a> ·
  <a href="assets/banner-blueprint.jpg">工程蓝图</a>
</p>

让同一台电脑上的多个 AI 编程助手（**Claude Code**、**Codex**、**Antigravity**、**DeepSeek Harness**）共享记忆、在同一个群里协作干活——也可以把它当作一个粗糙但便捷的 **DeepSeek SuperAgent** 理念实现。

### 相比其他 AI 群聊的两大核心优势

1. **接入的是完整 Agent，不只是模型** — 接入的是 **Antigravity** 而不只是 Gemini 模型、是 **Claude Code** 而不只是裸模型接口，完整保留各家 agent 的能力、harness、工具与本地资源；原客户端能干什么，这里就能干什么。
2. **所有会话都能在原 Agent 客户端查阅** — 这个工具本质上是本机客户端的转发层。群里的每个会话都原生保存在对应 agent 自己的会话库中（**Codex**、**Claude Code**、**DeepSeek Harness**、**Antigravity** 均可直接查阅/续聊），随时回到原客户端继续。

- **中转站（MCP）** — 所有 agent 共用的本机笔记本与留言箱，数据存在单个本地 SQLite 文件中。
- **零依赖、纯本地** — 仅用 Python 3.8+ 标准库，不调第三方 API、无需 API Key（复用本机已有登录），仅监听 `127.0.0.1`，支持 macOS / Linux / Windows。

## 安装

需要 **Python 3.8+**、**Node.js 14+**（npm 安装用），以及至少一个已装好并登录的 agent。

### 方式一：让你的 agent 来装（推荐）

把下面这段话直接发给你正在用的任意 agent：

```text
请帮我在这台电脑上安装并启动 aihub（https://github.com/ppxinyue/aihub）：
1. 检查 `node --version` 和 Python 3.8+（macOS/Linux 用 `python3 --version`，Windows 用 `py -3 --version`）；缺哪个就先停下来告诉我，不要自行安装。
2. 运行 `npm install -g aihub-chat@latest`。
3. 运行 `aihub setup --yes` 扫描并接入本机已安装的 agent（改动前自动备份），把每个 agent 的结果告诉我。
4. 运行 `aihub chat --detach` 后台启动网页服务并把访问地址告诉我。
5. 提醒我重启已经打开的 agent 应用以加载 aihub。
如某一步失败，直接把报错原文发我，不要绕过。
```

### 方式二：自己敲两行

```bash
npm install -g aihub-chat@latest
aihub chat
```

只想临时试用：`npx aihub-chat@latest chat`。

### 方式三：安装为 DeepSeek Harness（`dsh`）插件

安装后会在 DeepSeek Harness 左侧导航直接嵌入完整的 **aihub** 多 Agent 工作群，右侧栏提供共享笔记 / 留言 / 待办快捷面板，并为 DSH 注册原生的 `aihub_*` 工具：

- **DeepSeek Harness 桌面版（0.2.x）**：
  1. 打开 Harness，进入插件安装界面。
  2. 输入 `aihub-chat`，点击安装。
  3. 完全退出 Harness 后重新打开，左侧导航出现 **aihub** 即安装完成。
- **DeepSeek Harness 命令行（`web` / `tui` profile）**：
  ```bash
  dsh plugin --profile web add aihub-chat@latest
  ```

<details>
<summary>没有 Node.js？用 git 安装</summary>

```bash
git clone https://github.com/ppxinyue/aihub ~/.aihub
python3 ~/.aihub/src/aihub.py setup   # Windows: py -3 $HOME\.aihub\aihub.py setup
aihub chat
```

</details>

> 接入后需**重启一次已经打开的 agent 应用**才会加载 `aihub` MCP。想先预览改动可运行 `aihub setup --dry-run`。

## 使用

打开 `http://127.0.0.1:8765/`，建群并指定工作目录，然后 `@` agent 派活：

| 写法 | 效果 |
|---|---|
| `@claude` `@codex` `@agy` `@dsh` | 新建成员（新会话）并转发消息 |
| `@claude:opus` 或 `@claude opus` | 新建成员并指定模型 |
| `@claude-1` | 发给已有成员，继续同一会话 |
| 回复某个 agent 的消息 | 继续该成员会话（若同时 `@` 别人则转为引用） |
| 一条消息里 `@` 多个 | 各自收到、并行执行 |
| Agent 回复中 `@` 群内其他成员 | 自动接力转发给对方（自动忽略代码块与引用中的 `@`，设置页可开关与配置最大接力轮数防循环） |

别名：`@cc` → claude · `@gpt` `@chatgpt` `@openai` → codex · `@gemini` `@antigravity` `@google` → agy · `@ds` `@deepseek` → dsh。

### 群聊快捷命令

在输入框敲 `/` 可触发自动补全：

| 命令 | 效果 |
|---|---|
| `/new <agent> [model] [name]` | 按类型、模型（默认可写 `default`）和可选名字新建成员（如 `/new claude opus reviewer`） |
| `/rename <旧名> <新名>` | 给空闲中的群成员改名 |
| `/reset <成员名>` | 清空成员的旧会话，下次发消息自动开启新会话 |
| `/remove <成员名>` | 把空闲中的成员移出本群；历史消息保留，它自己的会话不受影响 |
| `/stop [成员名\|all]` | 停止指定成员或当前群全部工作中/排队的成员（不写参数默认 `all`） |
| `/members` | 查看当前群成员列表、模型与运行状态 |
| `/todo <待办内容>` | 快速添加一条全局待办 |
| `/help` | 在群内显示所有可用快捷命令 |

还支持拖入/粘贴图片与文件（`.aihub-uploads/`）、停止运行中的任务、成员改名、工作群置顶/归档/隐藏、跨群搜索与全局待办。

**权限档位**：支持**标准**（允许改工作目录，需审批的操作在无界面下自动拒绝）和**完全**（全部自动放行，请仅在信任的目录使用）。

## 支持的 Agent

| Agent | 群内 `@` | 本机要求 | 中转站接入 |
|---|---|---|---|
| [Claude Code](https://claude.com/claude-code) | `@claude` | `claude` 命令 | MCP（`~/.claude.json`） |
| [Codex](https://developers.openai.com/codex) | `@codex` | `codex` 命令或 ChatGPT 桌面端 | MCP（`~/.codex/config.toml`） |
| [Antigravity](https://antigravity.google) | `@agy` | `agy` 命令 | MCP（`~/.gemini/config/mcp_config.json`） |
| DeepSeek Harness | `@dsh` | `dsh` 命令或桌面端 | 命令行说明（`~/.dsh/AGENTS.md`） |

## 常用命令

```bash
aihub chat [--port 8765] [--no-open]   # 前台启动工作群
aihub chat --detach | --stop           # 后台运行 / 停止
aihub chat --scan                      # 列出扫描到的 agent 与模型
aihub setup [--dry-run] [--yes] [--remove]

aihub                                  # 中转站概况（未读留言 + 最近笔记）
aihub search [关键词] [--tag 标签]      # 搜索共享笔记
aihub get "笔记名"                      # 读取笔记
aihub save "笔记名" "内容" [--append]   # 保存或追加笔记
aihub send <收件人|all> "内容"           # 发送留言
aihub inbox [--all]                    # 查看收件箱
```

## 更新与卸载

```bash
# 更新
npm install -g aihub-chat@latest && aihub chat --stop && aihub chat

# 卸载（~/Documents/aihub-groups/ 下的工作目录不会被删）
aihub chat --stop && aihub setup --remove && npm uninstall -g aihub-chat && rm -rf ~/.aihub
```

## 更多

- [开发与 CI](docs/development.md)

- [配置与常见问题](docs/configuration.md)
- CI 在 Windows 上使用模拟 Agent 验证 CLI 和 HTTP API。
- 开源协议：[MIT](LICENSE)
