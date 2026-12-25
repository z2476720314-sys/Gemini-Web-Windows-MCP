# Gemini Web Windows MCP

通过 Gemini 的「自定义关联应用」或网页扩展操作自己的 Windows 电脑：读写文件、检查 Git 项目、执行 Bash / PowerShell 7 命令并跟踪后台作业，还可以用桌面 RPA、Chrome DevTools 和 Google Flow 生图。本机默认监听 `127.0.0.1:18768`。

## 特性

- **固定 HTTPS 入口**：默认使用 Tailscale Funnel，无需 SSH 密钥和自有域名；`tunnl.gg` SSH 隧道保留为可选提供方。
- **任务工作树**：`prepare_agent_task` / `resume_task` / `checkpoint_task` / `finish_task` 管理多项目任务，自动隔离 Git 工作树并记录检查点，适合长任务续做。
- **文件与编辑**：批量读取、按行读取、精确文本替换（预览/备份/还原）、统一补丁、文件发现与元信息、Git 状态/日志/差异/责备/还原。
- **后台作业**：命令短等后转后台，支持增量日志、全量日志检索、交互式输入、退出码回执与进程树停止。
- **本机开发**：发现并读取本机 Skill、按意图路由、接入 Serena 符号工具和任意白名单 MCP。
- **权限开关**：`.local/access.toml` 分别控制 `file_read` / `file_write` / `commands`，未知工具默认要求全部权限。
- **看门狗**：`watchdog.py` 提供健康探测、分层重启、熔断冷却和登录自启，无窗口后台运行。

## 安装和接入

1. 下载或克隆本仓库，把项目放到准备长期使用的目录。安装 [Git for Windows](https://git-scm.com/install/windows)、[uv](https://docs.astral.sh/uv/getting-started/installation/) 和 [Tailscale for Windows](https://tailscale.com/download/windows)。首次启动会用 uv 准备 Python 3.14 和依赖。
2. 在项目目录创建 `.local`，将 `development.example.toml` 复制为 `.local/development.toml`，并写入：

   ```toml
   [desktop]
   provider = 'tailscale'
   ```

3. 登录 Tailscale（管理后台需为 tailnet 启用 MagicDNS 与 HTTPS 证书），建议执行一次 `tailscale set --unattended`，让 `tailscaled` 在关闭托盘或退出登录后仍保持在线。
4. 启动服务：双击 `start-desktop.vbs` 在后台启动，或运行 `start.cmd --background`；需要看输出时直接运行 `start.cmd`。后台日志写入 `.local/bridge.log`，可用 `stop-desktop.cmd` 停止。
5. 服务会把固定地址 `https://<本机名>.<tailnet>.ts.net/<连接密钥>/mcp` 写入 `.local/desktop-link.txt`。打开 **Gemini → 关联应用 → 自定义**，粘贴该完整地址。地址含本机连接密钥，请妥善保管。
6. 在对话中用 `@` 选择该应用，或直接发送任务。

### 使用 tunnl.gg SSH 隧道（可选）

在 `.local/development.toml` 设置 `provider = 'tunnl'` 和 `identity = 'desktop_ed25519'`，然后生成并登记本机专用密钥：

```text
ssh-keygen -t ed25519 -f .local/desktop_ed25519
ssh -t -i .local/desktop_ed25519 -o IdentitiesOnly=yes link@proxy.tunnl.gg
```

首次连接请核对 [tunnl.gg 主机指纹](https://tunnl.gg/docs#verify-the-host-key)，然后在命令打开的绑定页面登记公钥。后台启动时，OpenSSH 需要能够读取已解锁的密钥。

### 后台与托盘

Funnel 配置由 `tailscaled` 服务持久保存。Windows 上 Tailscale 默认依赖登录会话中的 `tailscale-ipn` 界面进程维持在线，关闭托盘会进入 `NoState` 并丢失 Funnel 配置；执行 `tailscale set --unattended` 后 `tailscaled` 独立保持在线，关闭托盘或退出登录都不影响隧道。首次启用 Funnel 会打开浏览器要求确认，需用 tailnet 所有者账号批准；也可以用管理员终端提前执行 `tailscale funnel --bg --yes 18768`。`/healthz` 始终反映本机服务状态，并附带 `tunnel` 字段（`connected` / `disconnected` / `fatal` / `pending`）。

### 连接诊断和 OAuth

在项目目录运行以下命令，检查本机 MCP、HTTPS 入口和 OAuth 发现及授权响应。报告中不含地址密钥。

```text
uv --cache-dir .runtime/uv-cache run --no-project --python 3.14 --with-requirements requirements.txt python mcp_control.py doctor
```

需要独立 OAuth 授权时，将末尾的 `doctor` 改成 `pair`，把命令给出的 `/mcp` 地址添加为 Gemini 自定义应用。客户端 ID 和密钥留空，在授权页面输入本机生成的一次性配对码（十分钟内有效）。`revoke` 撤销 OAuth 配对。

## 文件和开发工作

| 要做的事 | 工具 |
| --- | --- |
| 在工作区读取多个文件或指定行 | `read_files_batch`，单次最多 16 个文件；`read_lines` |
| 改动一段代码或配置 | `replace_text_block` / `replace_text_blocks` 默认预览差异，`preview=false` 时备份并提交 |
| 搜索代码、查看文件信息、应用补丁 | `search_code`、`glob_files`、`file_stat`、`apply_patch` |
| 查看 Git | `git_status`、`git_diff`、`git_log`、`git_blame`、`git_revert_file` |
| 还原编辑或管理文件 | `restore_text_backup`、`move_workspace_file`、`delete_workspace_file` |
| 查找和读取本机 Skill | `route_skill`、`search_skills`、`read_skill`、`list_skills` |
| 执行命令或批处理 | `run_bash`、`run_pwsh`、`start_job` |

要读取或修改工作区外的绝对路径，在 `.local/development.toml` 启用以下设置并重启。之后可以用 `list_local_directory`、`read_local_text`、`write_local_text`、`copy_local_file`、`move_local_file`、`rename_local_file`、`delete_local_file`、`inspect_local_media`、`load_local_attachment`，以及批量读取和精确编辑工具。项目任务仍使用其登记的工作区。

```toml
[local_files]
enabled = true
```

本机的读、写、命令权限可在 `.local/access.toml` 中分别设置，用 `get_local_access` 查询当前生效值。项目目录、Skill 路径和其他 MCP 的配法见 [示例配置](development.example.toml)。

## 用任务组织开发

开工时用 `prepare_agent_task` 传入任务摘要和项目，一次取得任务 ID、工作树和 Git 状态；重试时复用同一个 `request_id` 避免重复创建。已有任务用 `task_id` 打开，项目规则用 `project_info` 读取。

1. 用 `list_projects` 选择已登记项目，再用 `start_task` 提交需求和有序的 `project_ids`。预计修改多个文件时传 `multi_file: true`；Git 根目录有未提交改动时也会隔离。隔离从 `HEAD` 开始，`carry_files` 只携带你明确指定的文件。
2. 文件读写、项目查找、Git 差异和命令工具都传 `task_id`；访问第二个项目时再传 `project_id`。在任务工作树里使用 Serena 时用 `task_serena`。同一个工作树同时只有一个任务拥有托管写入权。
3. 用 `checkpoint_task` 记录进度、测试结果和下一步，用 `resume_task` 查看并续做。对话因工具调用上限被截断时，回复「继续」前会先调用 `resume_task`，按最新检查点的 `next_step` 接着做。
4. 验证通过后用 `review_agent_task` 传入 `task_id` 和实际测试作业 ID，一起返回暂存/未暂存差异、未跟踪状态和退出码。用 `finish_task` 结束写入权，工作树和记录保留供审查；`cancel_task` 结束写入权前需先让后台命令退出。

任务记录和隔离工作树保存在 `.local/agent-tasks`。

## 命令与后台作业

有 MSYS2 Bash 时优先使用它，默认安装位置以外的 Bash 可通过 `GEMINI_MCP_MSYS2_BASH` 指定；否则回退到 Git Bash。PowerShell 7 从 `PATH` 或标准安装目录查找，也可通过 `GEMINI_MCP_PWSH_EXE` 指定。`start_job` 可用 `shell="pwsh"` 选择 PowerShell 7。

短命令直接返回输出和退出码。等候约 5 秒后仍在运行的命令会交回 `job_id`；已知耗时的脚本可以直接用 `start_job`。

- `job_status(job_id, include_output=true)` 在一次调用里获取状态和输出；运行中的长作业可传 `wait_seconds`（0–60）等待完成后再返回，减少轮询。
- 后续查询传上一次的 `next_cursor` 只读新增内容；`search_job_output` 可检索完整保留日志（最多 8 MiB）。
- `list_jobs` 用于在新对话中找回作业；重试同一条命令时沿用 `request_id`，避免重复执行。
- `start_job` 设置 `interactive=true` 后可用 `send_job_input` 向运行中的进程写入标准输入或关闭 stdin。
- `stop_job` 停止作业及其子进程。服务重启后仍可查询近期回执，上次未完成的作业会显示为中断。

## 本机 Skill、Serena 与其他 MCP

- `[skill_catalog]` 的 `roots` 可加入本机 `.agent/skills` 或 `.agents/skills` 目录；`[skills]` 可单独配置链接到目录外的 Skill。`route_skill` 按本机 `_ROUTER.md` 意图表匹配 Skill，`read_skill_router` 读取完整决策表，`skill_router_catalog` 核对文档与目录实况。
- `[serena]` 的 `command` 指向本机 Serena 可执行文件。程序使用独立的 `.local/serena` 数据目录启动，开放符号查询、引用追踪、诊断与语义重构，统一入口为 `task_serena`。
- `[[mcp]]` 配置其他本机 MCP：可用绝对路径指定 stdio 程序，也可填写本机回环地址；`tools` 是必填白名单，`{workspace}` 会替换成所选项目目录，`env_vars` 仅传入指定环境变量。
- `[surface]` 可关闭 `desktop_rpa`、`direct_serena` 或 `flow_images` 以裁剪工具面。

## 桌面、浏览器与 Flow

Windows 桌面工具由 [CursorTouch Windows-MCP](https://github.com/CursorTouch/Windows-MCP) 提供，可查看窗口和截图、点击与输入，作用于当前登录的桌面。网页任务可配置 `chrome_devtools` 的独立会话，默认在后台无界面运行。

### 用同一份 Chrome 登录状态运行 Flow

先安装 Google Chrome 和 Node.js LTS，然后在项目目录安装 [Chrome DevTools MCP](https://github.com/ChromeDevTools/chrome-devtools-mcp)：

```text
npm --cache .runtime/npm-cache install --prefix .runtime/chrome-tools chrome-devtools-mcp
```

在 `.local/development.toml` 新增或更新 `chrome_devtools` 条目，用真实的本机绝对路径替换占位符：

```toml
[[mcp]]
name = 'chrome_devtools'
command = '<node.exe 的绝对路径>'
args = ['<项目根目录>/.runtime/chrome-tools/node_modules/chrome-devtools-mcp/out/Default/gen/src/bin/chrome-devtools-mcp.js', '--isolated', '--no-usage-statistics']
tools = ['new_page', 'navigate_page', 'list_pages', 'take_snapshot', 'click', 'fill', 'wait_for', 'close_page']
```

启动一次 MCP 创建默认工作区后，执行以下命令打开 Flow 的专用登录窗口：

```text
uv --cache-dir .runtime/uv-cache run --no-project --python 3.14 --with-requirements requirements.txt python mcp_control.py flow-login
```

看到 Flow 项目页后关闭专用窗口并重启 MCP。程序会从同一条 `chrome_devtools` 配置启动无头 Chrome，使用 `.local/flow-chrome-profile` 持久保存登录。需要恢复原启动方式时删除 `.local/chrome-flow.enabled`。

### 在 Gemini 中用 Flow 生图

- `flow_generate` 在独立 Flow 项目中生成 1–4 张图片，可指定模型、画幅、参考图、输出目录和费用上限。
- `flow_agent_images` 一次提交 2–4 个独立场景，使用 Flow Agent 默认图像设置，保存包含媒体 ID 的原图 ZIP。
- `flow_wait` 用原作业 ID 续查，`flow_retry_download` 补下载已生成的成品。生成工具需要请求 ID，重试同一请求时使用同一个 ID。

默认保存到工作区的 `flow-output`。示例：「用 Flow Agent 分别生成一张雨后的老街和一张清晨的河岸，打包保存到工作区。」

## 看门狗

`watchdog.py` / `watchdog_ctl.py` 为 `bridge.py` 提供进程级守护：健康探测、故障分层重启、熔断冷却、暂停/恢复和登录自启，可通过 `watchdog.cmd start|status|stop|stop-all` 操作，详见 [WATCHDOG.md](WATCHDOG.md)。

## Chrome 网页接入

1. 安装 [Git for Windows](https://git-scm.com/install/windows)、[uv](https://docs.astral.sh/uv/getting-started/installation/) 和 [MCP SuperAssistant Chrome 扩展](https://chromewebstore.google.com/detail/mcp-superassistant/kngiafgkdnlkgmefdafaibkibegkcaef)。
2. 运行 `start.cmd` 使用程序目录旁的 `workspace`，或运行 `start.cmd "D:\Projects\MyProject"` 指定目录。已有安装好依赖的 Python 可通过 `GEMINI_MCP_PYTHON` 指定完整路径。
3. 在 Gemini 网页打开扩展侧栏，连接服务时选择 **Streamable HTTP**，输入启动窗口显示的 `MCP URL`（含本机连接密钥，只填入扩展设置）。保持启动窗口和 Windows 用户桌面会话打开。
4. 在新聊天中用扩展的 **Insert** 按钮附加 MCP Instructions，再发任务。

## 能力和权限

- 桌面工具作用于当前登录的桌面；给 Gemini 使用的文件内容、命令输出和桌面结果可能进入聊天。
- 文件工具在工作区或授权绝对路径内读写 UTF-8 文本，单文件上限 128 KiB；写入同名文件需指定 `overwrite`。
- `run_bash` 和 `run_pwsh` 分别运行 MSYS2 Bash（无 MSYS2 时回退 Git Bash）和 PowerShell 7；命令以当前 Windows 用户身份运行，受 `.local/access.toml` 的 `commands` 开关管理。
- Gemini 可能按自己的工具权限显示确认；系统权限和本机命令开关仍然生效。

桌面操作来自 [CursorTouch/Windows-MCP](https://github.com/CursorTouch/Windows-MCP)，网页扩展来自 [MCP SuperAssistant](https://github.com/srbhptl39/MCP-SuperAssistant)。Gemini 网页和扩展版本会影响截图或工具结果的传递方式。
