# Gemini Web Windows MCP

Gemini 可以通过此 MCP 操作 Windows 文件、调用本机开发工具和运行命令。本机默认使用 MSYS2 Bash，PowerShell 7 可独立调用，监听地址为 `127.0.0.1:18768`。

功能包括：固定 HTTPS 入口（Tailscale Funnel / tunnl.gg 可选）、任务工作树与检查点续做、批量读写与精确编辑、Git 工具、后台作业与日志检索、外发密钥屏蔽、以及最近一次改动的快照撤销。可按白名单接入其他本机 MCP（例如 `chrome_devtools`）。

## 工具一览

| 分类 | 工具 |
| --- | --- |
| 工作区文件 | `list_directory`、`read_file`、`write_file`、`read_lines`、`read_files_batch`、`search_code`、`glob_files`、`file_stat` |
| 编辑与恢复 | `replace_text_block`、`replace_text_blocks`、`apply_patch`、`restore_text_backup`、`move_workspace_file`、`delete_workspace_file` |
| 本机绝对路径 | `list_local_directory`、`read_local_text`、`write_local_text`、`copy_local_file`、`move_local_file`、`rename_local_file`、`delete_local_file`、`inspect_local_media`、`load_local_attachment` |
| Git | `git_status`、`git_diff`、`git_log`、`git_blame`、`git_revert_file` |
| 任务 | `list_projects`、`start_task`、`prepare_agent_task`、`get_task`、`resume_task`、`checkpoint_task`、`review_agent_task`、`finish_task`、`cancel_task` |
| 命令与作业 | `run_bash`、`run_pwsh`、`start_job`、`send_job_input`、`job_status`、`list_jobs`、`read_job_output`、`search_job_output`、`stop_job` |
| 安全与撤销 | `get_local_access`、`list_changes`、`undo_last_change` |
| 自定义 MCP | `[[mcp]]` 白名单接入，工具名带 `name_` 前缀（示例：`chrome_devtools_*`） |

## Windows 桌面端固定接入

本机当前默认使用 **Tailscale Funnel** 作为固定 HTTPS 入口，地址形如 `https://<本机名>.<tailnet>.ts.net/<连接密钥>/mcp`。`tunnl.gg` SSH 隧道保留为可选提供方（`[desktop]` 的 `provider = 'tunnl'`）。

1. 将分发包解压到 D 盘或 E 盘，安装 [Git for Windows](https://git-scm.com/install/windows) 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。
2. 在程序目录创建 `.local`。使用 Tailscale 时无需生成 SSH 密钥；使用 tunnl.gg 时运行 `ssh-keygen -t ed25519 -f .local/desktop_ed25519` 生成这台电脑的专用密钥。
3. 将 `development.example.toml` 复制到 `.local/development.toml`，在 `[desktop]` 中设置 `provider = 'tailscale'`（tunnl.gg 则取消 `identity = 'desktop_ed25519'` 的注释）。可双击 `start-desktop.vbs` 在后台启动，或运行 `start.cmd --background`；停止后台服务双击 `stop-desktop.cmd`。后台日志写入 `.local/bridge.log`。
4. 启动 MCP 服务后，服务会把固定 HTTPS 地址写入 `.local/desktop-link.txt`。
5. 在 **Gemini 桌面端 → 关联应用 → 自定义** 粘贴 `.local/desktop-link.txt` 中的完整 HTTPS MCP 地址。地址的路径包含连接密钥。保留 `.local/connection-key`，重启后可以继续使用同一个关联应用。

### Tailscale Funnel（当前默认）

1. 安装 [Tailscale for Windows](https://tailscale.com/download/windows)，登录自己的 tailnet，并在管理后台为该 tailnet 启用 MagicDNS 与 HTTPS 证书。
2. 在 `.local/development.toml` 写入：

```toml
[desktop]
provider = 'tailscale'
```

3. 启动 MCP 服务。服务会执行 `tailscale funnel --bg --yes 18768` 把本机回环端口暴露到固定 HTTPS 地址，并把该地址写入 `.local/desktop-link.txt`；退出时关闭自己启用的 Funnel。
4. 在 **Gemini 桌面端 → 关联应用 → 自定义** 粘贴 `.local/desktop-link.txt` 地址（从 tunnl 切换时地址会变，需要重新粘贴一次）。

**后台与托盘**：Funnel 配置由 `tailscaled` 服务持久保存。Windows 上 Tailscale 默认需要登录会话中的 `tailscale-ipn` 界面进程维持在线，关闭托盘会导致 `NoState` 并丢失 Funnel 配置；执行一次 `tailscale set --unattended` 启用 Unattended Mode 后，`tailscaled` 会独立保持在线，关掉托盘或退出登录都不影响隧道（MCP 服务重新检测到 Tailscale 恢复后会自动重配 Funnel）。首次启用 Funnel 会打开浏览器要求确认，需用 tailnet 所有者账号批准；也可以用管理员终端提前执行 `tailscale funnel --bg --yes 18768`。`/healthz` 的 `tunnel` 字段同样反映 Funnel 状态。

### tunnl.gg SSH 隧道（可选）

`[desktop]` 的 `provider = 'tunnl'`（或仅写 `identity` 时）使用 SSH 密钥连接 tunnl.gg：

1. 运行 `ssh -t -i .local/desktop_ed25519 -o IdentitiesOnly=yes link@proxy.tunnl.gg`，首次连接请核对[官方主机指纹](https://tunnl.gg/docs#verify-the-host-key)，按提示在绑定页面登记公钥。
2. 将 `development.example.toml` 复制到 `.local/development.toml`，设置 `provider = 'tunnl'` 和 `identity = 'desktop_ed25519'`。
3. 启动后从 `.local/desktop-link.txt` 读取固定 HTTPS 地址，粘贴到 Gemini 桌面端。

## 连接诊断与 OAuth

用项目运行 Python 执行 `python mcp_control.py doctor`，分别核对本机 MCP、原 HTTPS 接口及 OAuth 发现信息。诊断会验证实际 MCP 协议和工具，报告中不含地址密钥。

可使用原 HTTPS 链接。要新增独立授权，在本机执行 `python mcp_control.py pair`，将输出的 `/mcp` 地址填入 Gemini 的自定义关联应用，客户端 ID 与密钥留空。授权页使用十分钟内的一次性配对码。`python mcp_control.py revoke` 撤销 所有 OAuth 配对。只有使用者主动运行配对命令时控制台才显示配对码。

## 本机开发配置

程序从 `.local/development.toml` 读取由本机使用者控制的配置。这个配置、MCP 可执行文件和桌面隧道私钥都放在所选工作区之外。Windows 版通过启动参数选择本次操作的项目目录。

- `[[mcp]]` 配置其他本机 MCP。可用绝对路径指定 stdio 程序，也可填写本机回环地址。`tools` 是必填白名单，工具名带配置项的前缀。`{workspace}` 会替换成所选项目目录，`env_vars` 仅指定需要传入的环境变量名称。
- `project_info` 读取项目说明。`search_code` 支持字面量或正则搜索，`read_lines` 按行读取，`apply_patch` 支持工作区内的文本补丁，`git_diff` 查看有根 `.git` 目录的项目差异。新建的未跟踪文件可用 `git status --short` 检查。
- `start_job` 启动后台命令并返回 `job_id`。使用 `job_status` 取退出码，`read_job_output` 按游标读取最近 64 KiB 的输出，`stop_job` 停止该任务的进程树。关闭本机 MCP 服务会回收它启动的后台任务。

## 外发密钥屏蔽

本机返回给 Gemini 的工具结果会自动经过脱敏中间件：OpenAI/Anthropic/Google/GitHub/AWS/Slack 等常见密钥、JWT、Bearer/Basic 认证头、`password=` 之类的赋值以及 PEM 私钥块会替换为 `[REDACTED:<类型>]`，再发送给模型。普通文本不会改动；需要查看原值时请直接在本机终端打开文件。

## 撤销最近一次改动

文件编辑、应用补丁、删除、移动、重命名、Git 还原以及后台命令执行前都会在系统临时目录 `%TEMP%/gemini-web-mcp-snapshots`（Windows 磁盘清理可自动回收）保存有界快照（单次最多 4000 文件 / 64 MiB）。调用 `list_changes` 查看最近一次可撤销的改动范围，调用 `undo_last_change` 将文件恢复到改动前状态并删除新建文件；每次撤销互不重复。快照自动清理：只保留最新 5 个范围、单范围最长 24 小时、总量不超过 256 MiB，超出时优先删除最旧的快照；服务启动时会清理崩溃遗留的孤立快照目录。

## 访问工作区外的本机文件

在 `.local/development.toml` 加入以下配置后重启 MCP。工具使用运行 MCP 的 Windows 用户权限。

```toml
[local_files]
enabled = true
```

- `list_local_directory` 省略 `path` 时显示 Windows 盘符。填写 `E:/生产图` 之类的绝对路径时列出目录。
- `read_local_text` 和 `write_local_text` 用于读取和写入 UTF-8 文本，单个文件上限 128 KiB。覆盖已有文件需要 `overwrite=true`。活动任务管理的工作树用任务 ID 写入。
- `copy_local_file`、`move_local_file` 和 `rename_local_file` 用绝对路径操作普通本机文件，适用于图片和 PDF。目标路径须空闲。跨盘移动报告目标已提交却保留源文件的情况。
- `inspect_local_media` 在本机识别图片中的文字，或按 `start_page` 和 `page_count` 提取 PDF 文本。一轮最多读取 4 页。图片 OCR 使用 Windows 已安装的语言包。没有可提取文本的 PDF 页面会返回空文本。
- `load_local_attachment` 将单个本机文件的原始内容作为工具结果传给当前对话。PNG、JPEG、GIF、WebP 使用 MCP 图像内容，其他文件使用带 MIME 类型的嵌入资源。附件区的显示和内容解析由 Gemini 客户端决定。大文件受可用内存、传输和 Gemini 客户端限制影响。

可以在 Gemini 中选中 `@Gemini Web MCP`，发送「用 `load_local_attachment` 读取 `E:/生产图/示例.png`，告诉我图中内容」。这条路径由后台读取，不占用鼠标或窗口。

## 撤销本机工具权限

在本机编辑 `.local/access.toml`。选择要撤销的权限并将对应值设为 `false`。每个新工具调用会读取保存后的配置。

```toml
[access]
file_read = true
file_write = true
commands = true
```

`get_local_access` 显示当前权限。已启动的命令可以用 `job_status` 查询、用 `stop_job` 停止。这些开关管理 MCP 工具的入口。已经获准运行的命令仍使用 Windows 用户自己的权限。

## 用任务组织开发

开工时可用 `prepare_agent_task`，传入任务摘要和所选项目，一次取得任务 ID、工作树和 Git 状态。用同一个 `request_id` 重试可避免重复创建。已有任务可用 `task_id` 打开。项目规则用 `project_info` 读取，检查点用 `resume_task` 按需读取。

跑完测试后用 `review_agent_task`，传入 `task_id` 和实际测试作业 ID（`verification_jobs`）。它会一起返回暂存差异、未暂存差异、未跟踪文件状态和退出码。差异是查询当时的状态，作业退出码对应被选中的那次运行。用 `finish_task` 结束写入权。

在 `.local/development.toml` 的 `[projects]` 表中登记已经授权的项目目录。项目 ID 使用字母、数字、短横线或下划线。省略该表时，原启动工作区作为 `default` 项目。项目目录重叠时，任务使用独立的 Git 工作树。

```toml
[projects]
frontend = 'D:/Projects/Frontend'
backend = 'E:/Projects/Backend'
```

1. 用 `list_projects` 选择已登记项目，再用 `start_task` 提交简短需求和有序的 `project_ids`。第一个作为主项目。预计修改多个文件时传 `multi_file: true`；Git 根目录有未提交改动时也会隔离。隔离从 `HEAD` 开始，`carry_files` 只携带你明确指定的文件。遇到需要隔离却包含受限链接或子模块的仓库时，工具会显示具体错误。
2. 文件读写、项目查找、Git 差异和命令工具都传 `task_id`。访问第二个项目时再传 `project_id`。同一个工作树同时只有一个任务拥有托管写入权，分开的工作树可以各自运行后台命令。
3. 使用 `checkpoint_task` 记录简短进度、测试结果和下一步。用 `resume_task(project_id=...)` 查看并续做。只有一个未完成任务时返回该任务；多个时返回候选 ID。工具在重新打开任务时检查真实 Git 状态和已知后台任务。服务重启前已观察到的退出码会保留；仍未确认的旧作业会标记为中断。对话因工具调用上限被截断时，回复「继续」前先调用 `resume_task`，按最新检查点的 `next_step` 接着做；建议每完成一个可验证步骤或启动长作业前先保存检查点。
4. 验证通过后把实际通过的后台作业 ID 传给 `finish_task` 的 `verification_jobs`，同时报告 Git 差异。该任务会进入待审查，工作树和记录保留供你决定是否合并。使用 `cancel_task` 结束写入权前，先让该任务的后台命令退出。

任务记录和隔离工作树保存在 `.local/agent-tasks`。命令以当前 Windows 用户身份运行，受 `.local/access.toml` 中的 `commands` 开关管理。

## Chrome 网页接入

1. 将压缩包解到 D 盘或 E 盘。安装 [Git for Windows](https://git-scm.com/install/windows)、[uv](https://docs.astral.sh/uv/getting-started/installation/) 和 [MCP SuperAssistant Chrome 扩展](https://chromewebstore.google.com/detail/mcp-superassistant/kngiafgkdnlkgmefdafaibkibegkcaef)。
2. 双击 `start.cmd` 使用程序目录旁的 `workspace`，或运行 `start.cmd "D:\Projects\MyProject"` 指定目录。首次启动用 uv 取得 Python 3.14 和依赖。已有安装了依赖的 Python 可以通过 `GEMINI_MCP_PYTHON` 指定其完整路径。
3. 在 Gemini 网页打开扩展侧栏，连接服务时选择 **Streamable HTTP**，输入启动窗口显示的 `MCP URL`。链接含本机访问密钥，只填入扩展设置。保持启动窗口和 Windows 用户桌面会话打开。
4. 在新聊天中用扩展的 **Insert** 按钮附加 MCP Instructions，再发任务。可先让它列出工作目录，然后新建并读回 `check.txt`。

## 批量文件与作业回执

- `read_files_batch` 一次读取多个 UTF-8 文件，可分别指定行范围。单项错误与其它结果一起返回。`replace_text_block` 默认预览唯一文本匹配及差异，设置 `preview=false` 后备份并提交。只有启用本机文件权限时才支持盘符绝对路径。
- `start_job`、`run_bash` 与 `run_pwsh` 的 `request_id` 供同一请求重试时复用。`list_jobs` 找回最近作业，服务重启后仍可查看状态。回执保留七天，不保存命令正文和输出；服务关闭时终止其管理的进程树。
- 名为 `chrome_devtools` 的独立 Chrome DevTools 连接默认使用后台无界面模式。需要首次可见登录时可显式配置 `--headless=false`，已有浏览器连接按原参数启动。

## 看门狗与运行状态

`watchdog.py` / `watchdog_ctl.py` 为 `bridge.py` 提供进程级守护：`/healthz` 健康探测、故障分层重启、崩溃熔断冷却、暂停/恢复和登录自启，可通过 `watchdog.cmd start|status|stop|stop-all|pause|resume` 操作，详见 [WATCHDOG.md](WATCHDOG.md)。后台运行时 bridge 的 stdout/stderr 写入 `.local/bridge-console.log`。

`/healthz` 始终返回本机服务状态，并在启用隧道时附带 `tunnel` 字段（`connected` / `disconnected` / `fatal` / `pending`）。外发工具的调用全部在 `127.0.0.1:18768` 本地处理，隧道仅负责把该端口映射到固定 HTTPS 地址。

## 能力和权限

- 文件工具在指定目录内列目录、读取和写入 UTF-8 文本，单文件最多 128 KiB。写入同名文件时需指定 `overwrite`。
- `run_bash` 和 `run_pwsh` 分别运行 MSYS2 Bash 和 PowerShell 7，返回退出码、标准输出和错误输出。
- 长命令短等后返回作业 ID，已知耗时的多步脚本可直接用 `start_job`。默认使用 Bash，PowerShell 7 传 `shell="pwsh"`。用 `job_status(job_id, include_output=true)` 一次查询状态和输出，下次传入上一次的 `next_cursor` 只读新增内容；运行中的长作业可传 `wait_seconds`（0–60）等待完成后再返回，减少重复查询。用 `stop_job` 停止作业。
- 可直接运行 `python script.py` 或 `python -c "..."`。默认使用本机 MCP 所在的 Python 环境。
- Gemini 可能按自己的工具权限显示确认。系统权限和本机命令开关仍然生效。
- 后台服务固定使用 `18768`，可用 `stop-desktop.cmd` 停止。前台运行 `start.cmd` 时可按 `Ctrl+C` 停止。

网页扩展来自 [MCP SuperAssistant](https://github.com/srbhptl39/MCP-SuperAssistant)。Gemini 网页和扩展版本会影响工具结果的传递方式。
