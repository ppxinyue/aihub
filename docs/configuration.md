# 配置说明

aihub 没有配置文件：能调的东西要么在网页的「设置」里，要么是下面这几个环境变量和文件位置。

## 文件都在哪

| 内容 | 位置 |
|---|---|
| 代码 | npm 安装的在 `~/.aihub`（Windows：`%USERPROFILE%\.aihub`），运行文件在 `src/`，由 `aihub` 在版本变化或文件缺失时自动同步；git clone 的就在你 clone 的地方 |
| 数据（笔记、留言、群聊记录、设置、待办） | `代码目录/data/hub.db`（SQLite，一个文件） |
| 运行时临时文件 | `代码目录/data/run/` |
| 群的工作目录 | 建群时指定；留空则是 `~/Documents/aihub-groups/群名` |
| 群里上传的附件 | `群工作目录/.aihub-uploads/`（自带 `.gitignore`，不会混进你的提交） |
| `aihub` 命令 | npm 全局安装的由 npm 提供；用 git 或 npx 时由 `aihub setup` 安装到 `~/.local/bin/aihub`（Windows：`%LOCALAPPDATA%\aihub\bin\aihub.cmd`） |
| 后台服务的日志 | `代码目录/data/chat.log`（`aihub chat --detach` 时） |

旧版 Git checkout 更新后，请从仓库目录执行 `python3 src/aihub.py setup`，刷新已有的 MCP 注册和启动器。npm 安装会自动保留原 `aihub.py` 的引导入口。

备份或迁移：停掉 `aihub chat`，拷走 `data/` 目录即可。代码目录搬了位置之后运行一次 `aihub setup`，它会把各 agent 里登记的路径更新过来。

## 环境变量

| 变量 | 作用 |
|---|---|
| `AIHUB_DB` | 数据库文件的路径（默认 `代码目录/data/hub.db`）。注意：agent 通过 MCP 启动 aihub 时不会带上你终端里的环境变量，所以要改数据位置的话，需要在各 agent 的 MCP 配置里也设置它 |
| `AIHUB_AGENT` | 命令行里默认的身份名（等价于 `--as`，默认 `user`） |
| `AI_SOUND=off` | 关掉工作群的提示音（也可以在 `hooks/` 目录里建一个名为 `mute` 的空文件） |
| `CLAUDE_CONFIG_DIR` `CODEX_HOME` `DSH_HOME` | Codex 和 DeepSeek 扫描及接入时使用各自的目录变量；Claude 接入检查按 `CLAUDE_CONFIG_DIR` 查找注册文件 |

npm 安装的另外认 `AIHUB_HOME`：代码和数据放在哪个目录（默认 `~/.aihub`）。要改的话需要长期设置这个变量，并在改完后运行一次 `aihub setup`。

工作群的端口：`aihub chat --port 9000`。默认 8765，被占用时会自动往后试 9 个。服务只监听 `127.0.0.1`，并校验请求来源，局域网里的其他机器和你浏览器里的其他网站都访问不了。

## 扫描：怎么找到本机的 agent

`aihub chat` 启动时、点「重新扫描」时、运行 `aihub setup` 时都会扫描一次：

| Agent | 找程序的地方 | 模型列表来自 |
|---|---|---|
| Claude Code | `PATH` 里的 `claude`，`~/.claude/local/claude` | `~/.claude/settings.json` 里配置的模型 + `opus` `sonnet` `haiku` |
| Codex | `PATH` 里的 `codex`，macOS 上 ChatGPT 桌面端自带的 | `~/.codex/config.toml` 和 Codex 自己缓存的模型列表 |
| Antigravity | `PATH` 里的 `agy`，`~/.local/bin/agy` | `agy models` 的输出 |
| DeepSeek Harness | macOS 桌面端自带的，或 `PATH` 里的 `dsh` | `~/.dsh/profiles/headless/cordis.patch.yml` |

除了 `PATH`，还会额外看这些目录：macOS/Linux 是 `/opt/homebrew/bin`、`/usr/local/bin`、`~/.local/bin`；Windows 是 `%USERPROFILE%\.local\bin`、`%APPDATA%\npm`。

明明装了却扫不到：多半是它的命令不在上面这些位置。在终端里确认 `claude --version`（或 `codex` / `agy`）能跑，然后**从这个终端**启动 `aihub chat`。

## 接入：`aihub setup` 改了什么

接入 = 让 agent 知道有中转站可用。`aihub setup`（以及网页里的「接入」按钮）对每个扫描到的 agent 做下面的事；改已有文件之前会先备份成 `原文件名.aihub-bak`，并且可以重复执行。

| Agent | 做的事 |
|---|---|
| Claude Code | 执行 `claude mcp add --scope user aihub -- <python> <代码目录>/src/aihub.py --as claude-code mcp` |
| Codex | 在 `~/.codex/config.toml` 末尾加一段 `[mcp_servers.aihub]` |
| Antigravity | 在 `~/.gemini/config/mcp_config.json` 的 `mcpServers` 里加一项 `aihub` |
| DeepSeek Harness | 在 `~/.dsh/AGENTS.md` 开头加一段带标记的 aihub 命令行使用说明（它不走 MCP） |

此外，如果还没有 `aihub` 命令（用 git 或 npx 安装时），会安装一个；如果命令所在目录不在 `PATH` 里，macOS/Linux 会在 `~/.zshrc`（或 `~/.bashrc` / `~/.profile`）末尾加一行，Windows 会加进当前用户的 `PATH`。

撤销：`aihub setup --remove`。只处理一部分：`aihub setup --only claude,codex`。先看不改：`aihub setup --dry-run`。

### 手动接入

任何支持 stdio MCP 的客户端都可以接，命令是：

```
<python> <代码目录>/src/aihub.py --as <给它起的名字> mcp
```

例如 JSON 格式的 MCP 配置：

```json
{
  "mcpServers": {
    "aihub": {
      "command": "python3",
      "args": ["/Users/you/.aihub/src/aihub.py", "--as", "my-agent", "mcp"]
    }
  }
}
```

`--as` 后面的名字就是它在中转站里的身份，别的 agent 给它留言时用这个名字。不支持 MCP 但能跑命令的 agent，可以在它的全局指令文件里告诉它使用 `aihub --as 名字 overview / save / get / search / send / inbox` 这些命令。

MCP 提供的工具：`hub_overview`、`note_save`、`note_get`、`note_search`、`note_delete`、`message_send`、`message_inbox`。服务器自带一段使用指引，告诉 agent 开工前先看概况、有值得共享的结论就记下来，所以一般不用再往 `CLAUDE.md` / `AGENTS.md` 里写说明；想让它用得更勤，可以自己加一句。

中转站是所有 agent 都能读写的，**不要往里存密钥和密码**。

## 权限档位对应的参数

群里的 agent 都以无界面方式运行，没有人能点审批，所以权限是在启动参数里一次定好的：

| Agent | 标准 | 完全 |
|---|---|---|
| Claude Code | `--permission-mode acceptEdits` | `--permission-mode bypassPermissions` |
| Codex | 沙箱 `workspace-write`，审批策略 `never` | 沙箱 `danger-full-access`，审批策略 `never` |
| Antigravity | `--mode accept-edits --sandbox`，并放行 aihub 的 MCP 工具 | `--dangerously-skip-permissions` |
| DeepSeek Harness | `--permission-mode workspace-write` | `--permission-mode danger-full-access` |

「标准」下 agent 想做超出范围的事（比如 Claude Code 要跑一条没被你的允许列表覆盖的命令）会被拒绝，它通常会在回复里说明；需要的话把群权限改成「完全」，或在该 agent 自己的设置里把常用命令加进允许列表。

其余配置（模型、MCP、规则文件、登录状态）都沿用各 agent 自己的，aihub 不改动它们。

## 提示音

工作群在 agent 完成或出错时会响一声：macOS 走 `hooks/ai-sound.sh`（用 `afplay` 播系统音效，脚本开头可以换成别的声音文件），Windows 用系统提示音，Linux 不响。

`hooks/ai-sound.sh` 也可以单独挂到 Claude Code / Codex 自己的 hook 上，让你平时直接用它们时也有声音（仅 macOS）。例如 Claude Code 的 `~/.claude/settings.json`：

```json
{
  "hooks": {
    "Stop": [{ "hooks": [{ "type": "command", "command": "/Users/you/.aihub/hooks/ai-sound.sh done claude" }] }],
    "Notification": [{ "hooks": [{ "type": "command", "command": "/Users/you/.aihub/hooks/ai-sound.sh waiting claude" }] }]
  }
}
```

这一步是可选的，`aihub setup` 不会替你配置。

## 常见问题

**终端里提示找不到 `aihub` 命令。** 安装后要新开一个终端。还不行就直接用 `python3 ~/.aihub/src/aihub.py chat`（Windows：`py $HOME\.aihub\aihub.py chat`）。

**agent 里看不到 aihub 的工具。** 接入后要把那个 agent 应用重启一次。然后在工作群侧栏的「本机 Agent」里看「中转站」一栏是不是「已接入」。

**在群里 @ 了没反应 / 报错。** 先在「本机 Agent」里点「连通测试」。不通的话，多半是那个 agent 自己没登录或额度用完了：在终端里单独跑一下它，确认它本身能用。

**提示端口被占用。** 可能已经有一个 `aihub chat` 在跑，直接打开 `http://127.0.0.1:8765/` 看看；或者换个端口 `aihub chat --port 9000`。

**Windows 上扫描到了 agent 但启动失败。** 通过 npm 安装的命令在 Windows 上是 `.cmd` 包装脚本，个别参数经过它时可能出问题；如果该 agent 提供原生安装包（`.exe`），优先用原生的。仍有问题请带上群里的报错信息提 issue。

**想让服务一直在后台跑。** `aihub chat --detach` 在后台启动，`aihub chat --stop` 停止。aihub 不自带开机自启；需要的话把 `aihub chat --detach --no-open` 加到系统的登录启动项里。
