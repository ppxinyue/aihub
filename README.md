# aihub

让一台电脑上的多个 AI 编程助手（Claude Code、Codex、Antigravity……）**互相看得见、能在一个群里干活**。

> *A local hub for the AI coding agents on your machine: a shared notebook + mailbox they all can read and write (via MCP), and a group-chat web UI where you @mention agents to hand out work. Pure Python standard library, runs on macOS and Windows. The UI and docs are currently in Chinese.*

aihub 有两部分，共用一份本机数据：

| | 是什么 | 怎么用 |
|---|---|---|
| **中转站** | 所有 agent 共享的笔记本和留言箱。一个 agent 记下的用户偏好、项目背景、做到一半的工作，另一个 agent 开工时就能看到 | 以 MCP 服务器的方式接进各 agent，它们自己会用；你也可以用 `aihub` 命令行查看 |
| **工作群** | 一个本地网页。建一个群、指定工作目录，在群里 `@claude` `@codex` 派活，回复会转发回群里 | `aihub chat` |

工作群只做「消息转发」：每个群成员背后是该 agent 自己的一个无界面会话，用的是你已经登录好的账号和配置，会话也保存在它自己的会话库里，可以回到原来的 app 里接着聊。aihub 本身不调用任何模型 API，不需要填 API key。

- 只用 Python 标准库，没有任何第三方依赖，不用 `pip install`
- 所有数据都在本机（一个 SQLite 文件），网页只监听 `127.0.0.1`
- 支持 macOS 和 Windows（Linux 也能用）

## 安装

需要：Python 3.8 以上，以及至少一个已经装好并登录的 agent（见[支持的 agent](#支持的-agent)）。两种装法任选。

### 方式一：让你的 agent 来装（推荐）

把下面这段话复制给你正在用的任何一个 agent（Claude Code、Codex、Antigravity……），它会替你做完：

```text
请帮我在这台电脑上安装并启动 aihub（https://github.com/ppxinyue/aihub ）。
它是一个本地工具：让本机的多个 AI agent 共享笔记和留言，并提供一个群聊网页来给它们派活。请按顺序做：

1. 检查环境：`node --version`，以及 Python 3.8+（macOS/Linux 用 `python3 --version`，Windows 用 `py -3 --version`）。
   缺哪个就先停下来告诉我怎么装，不要自己装。
2. 运行 `npm install -g aihub-chat`。
3. 运行 `aihub setup --yes`。它会扫描本机装了哪些 agent，并把 aihub 登记到它们各自的配置里（改动前会自动备份）。
   把输出里每个 agent 的结果告诉我。
4. 运行 `aihub chat --detach`，它会在后台启动网页服务并打开浏览器。把它打印的网址告诉我。
5. 最后提醒我：已经开着的 agent 应用（包括你自己）需要重启一次，才会加载 aihub。

如果某一步失败，把报错原文给我，不要绕过去。
```

### 方式二：自己敲两行

```bash
npm install -g aihub-chat
aihub chat
```

macOS、Windows、Linux 都是这两行。浏览器会打开工作群，第一次打开时是欢迎页：它已经扫描好这台电脑上的 agent，点一下就全部接入，然后建第一个群开始对话。

不想全局安装，只想试试：`npx aihub-chat chat`。也可以直接从 GitHub 安装：`npm install -g github:ppxinyue/aihub`。

npm 在这里只是个搬运工：aihub 本体是纯 Python，`aihub` 命令会把代码放到 `~/.aihub`，然后交给 Python 运行，数据在 `~/.aihub/data`。

<details>
<summary>没有 Node.js？用 git 也行</summary>

```bash
git clone https://github.com/ppxinyue/aihub ~/.aihub
python3 ~/.aihub/aihub.py setup     # Windows: py -3 $HOME\.aihub\aihub.py setup
aihub chat                          # 新开一个终端后可用
```

`setup` 会顺手安装 `aihub` 命令。

</details>

> 接入之后，**已经开着的 agent 应用要重启一次**才会加载 aihub。
> 想先看看会改哪些文件：`aihub setup --dry-run`。

## 开始使用

```bash
aihub chat            # 占着终端运行，Ctrl+C 退出
aihub chat --detach   # 在后台运行；aihub chat --stop 停止
```

浏览器会打开 `http://127.0.0.1:8765/`。第一次打开是欢迎页：列出扫描到的 agent 和接入状态，点一下就全部接入。之后：

1. **新建工作群**：起个名字，选一个工作目录（留空则用 `~/Documents/aihub-groups/群名`），选权限。
2. **@ 一个 agent 派活**：`@claude 看看这个仓库的测试为什么挂了`。第一次 @ 某类 agent 会在群里新建一个成员（如 `claude-1`），它对应一个独立会话。
3. **继续对话**：再次 `@claude-1`，或者直接「回复」它的消息，都是在同一个会话里接着说。再 `@claude` 一次则是新开一个成员（新会话）。

常用写法：

| 写法 | 效果 |
|---|---|
| `@claude` `@codex` `@agy` `@dsh` | 新建一个该类型的成员并把这条消息发给它 |
| `@claude:opus` 或 `@claude opus` | 新建成员并指定模型 |
| `@claude-1` | 发给已有成员（接着它的会话） |
| 回复某个 agent 的消息 | 发给那个成员；如果同时 @ 了别人，则只发给被 @ 的，并把被回复的消息作为引用带上 |
| 一条消息里 @ 多个 | 各自收到，各自干活 |

别名：`@gpt` `@chatgpt` `@openai` → codex；`@cc` → claude；`@gemini` `@antigravity` `@google` → agy；`@deepseek` `@ds` → dsh。

还可以在群里拖入/粘贴图片和文件（存到工作目录下的 `.aihub-uploads/`，agent 按路径读取）、停止正在跑的成员、置顶/归档/隐藏群、跨群搜索历史消息，侧栏有一份全局待办。

### 权限

每个群有一个权限档位，建群时选，之后可以改：

| 档位 | 含义 |
|---|---|
| **标准** | agent 可以直接改工作目录里的文件；其余需要审批的操作，因为无界面模式下没人能点「允许」，会被拒绝或跳过 |
| **完全** | agent 的所有操作都自动放行（相当于各家的 skip-permissions / full-access 模式） |

⚠️ agent 在群里是**无人值守**运行的。「完全」权限下它可以在你的电脑上执行任意命令，请只在你信任的目录和任务上使用。各档位具体对应每个 agent 的什么参数，见[配置说明](docs/configuration.md#权限档位对应的参数)。

## 支持的 agent

| Agent | 群里怎么 @ | 需要本机有 | 中转站接入方式 |
|---|---|---|---|
| [Claude Code](https://claude.com/claude-code) | `@claude` | `claude` 命令 | MCP（`claude mcp add`，写入 `~/.claude.json`） |
| [Codex](https://developers.openai.com/codex)（ChatGPT） | `@codex` | `codex` 命令，或 ChatGPT 桌面端自带的 | MCP（`~/.codex/config.toml`） |
| [Antigravity](https://antigravity.google) | `@agy` | `agy` 命令 | MCP（`~/.gemini/config/mcp_config.json`） |
| DeepSeek Harness | `@dsh` | `dsh` 命令或桌面端 | 命令行（在 `~/.dsh/AGENTS.md` 里写一段使用说明） |

没装的会被自动跳过；之后装了新的，运行 `aihub setup` 或在网页侧栏点「重新扫描」即可。网页里「本机 Agent」面板可以看每个 agent 的程序路径、版本、是否接入，并做一次真实的连通测试。

## 命令行

```
aihub chat [--port 8765] [--no-open]   打开工作群
aihub chat --detach / --stop           在后台运行 / 停止
aihub chat --scan                      只列出扫描到的 agent 和模型
aihub setup [--dry-run] [--yes] [--only claude,codex]
                                       扫描并接入 agent、安装 aihub 命令
aihub setup --remove                   撤销接入

aihub                                  概况：未读留言 + 最近的笔记
aihub search [关键词] [--tag 标签]      搜索笔记
aihub get "笔记名"                      读一条笔记
aihub save "笔记名" "内容" [--tags a,b] [--append]
aihub rm "笔记名"
aihub send 收件人 "内容"                 给某个 agent 留言（all = 所有人）
aihub inbox [--all]                    看别人给你的留言
aihub agents                           连接过中转站的都有谁
```

你在中转站里的名字默认是 `user`，agent 可以给 `user` 留言；用 `--as 名字` 可以换个身份查看。

## 更新与卸载

**更新**：`npm install -g aihub-chat@latest`，然后重启服务（`aihub chat --stop` 再 `aihub chat`）。数据不受影响。用 git 装的在 `~/.aihub` 里 `git pull`。

**卸载**：

```bash
aihub chat --stop         # 如果服务在后台跑着
aihub setup --remove      # 把 aihub 从各 agent 的配置里拿掉
npm uninstall -g aihub-chat
rm -rf ~/.aihub           # 删除代码和数据（Windows: Remove-Item -Recurse -Force $HOME\.aihub）
```

各群的工作目录（默认在 `~/Documents/aihub-groups/`）是你的工作成果，不会被删。

## 更多

- [配置说明](docs/configuration.md)：数据位置、环境变量、手动接入、权限参数、提示音、常见问题
- 代码结构：`aihub.py`（中转站：数据库 + 命令行 + MCP 服务器）、`chat.py` + `chat.html`（工作群：本地 HTTP 服务 + 单页界面）、`onboard.py`（扫描后的接入）、`bin/aihub.js`（npm 入口：找 Python、放好代码、转交参数）

## 已知限制

- Windows 的支持是按平台差异逐项写的（进程管理、路径、提示音、npm 入口），但**还没有在真实的 Windows 机器上完整跑过**，遇到问题欢迎提 issue。
- 各 agent 的无界面模式参数会随它们的版本变化；某个 agent 升级后在群里报错，多半是这里需要跟进。
- 界面和提示目前只有中文。
