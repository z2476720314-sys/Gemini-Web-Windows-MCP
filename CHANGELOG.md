# 更新记录

## 0.3.19 · 2026-12-25

- **外发密钥屏蔽：** 新增 `secret_redaction.py` 中间件，工具结果中的常见密钥（OpenAI/Anthropic/Google/GitHub/AWS/Slack、JWT、Bearer/Basic 认证头、`password=` 等赋值、PEM 私钥块）在发送给模型前统一替换为 `[REDACTED:<类型>]`；`read_file` 等文本工具和结构化结果同样生效。
- **快照撤销 / undo：** 新增 `snapshot_store.py` 与 `list_changes`、`undo_last_change` 工具。文件编辑、应用补丁、删除、移动、重命名、Git 还原在改动前保存有界快照（单次最多 4000 文件 / 64 MiB），后台命令执行前记录工作区快照，存放在系统临时目录 `%TEMP%/gemini-web-mcp-snapshots`；一次撤销可恢复被改文件并删除新建文件。快照自动清理：保留最新 5 个范围、24 小时过期、总量 256 MiB 上限，超出时删除最旧范围，启动时清除崩溃遗留的孤立目录。
- **功能精简：** 移除本机 Skill 发现与路由（`skill_router.py`、`SKILL-ROUTING.md`、`CODE-REVIEW.md` 及 `list_skills` 等工具）、Serena 集成（`[serena]` 配置、`task_serena` 会话池）、Google Flow 生图（`flow_*.py`）、Windows MCP 桌面工具（`windows-mcp.toml`、`[surface]`），并从 `requirements.txt` 移除 `windows-mcp` 与 `playwright` 依赖；`[[mcp]]` 白名单方式的自定义 MCP 保留。
- **权限与版本：** `access_policy.py` 同步移除上述工具分类并加入 `list_changes`、`undo_last_change`；版本升至 `0.3.19`。

## 0.3.18 · 2026-12-25

- **桌面端入口已切换为 Tailscale Funnel：** 本机默认固定 HTTPS 地址改为 `https://<本机名>.<tailnet>.ts.net/<连接密钥>/mcp`，不再依赖 tunnl.gg SSH 隧道；`tunnl.gg` 保留为可选提供方。Funnel 配置由自动启动的 Tailscale Windows 服务持久保存，不需要保持 Tailscale 托盘或窗口打开。
- **Tailscale Funnel 隧道：** 新增 `tailscale_tunnel.py`，通过 `tailscale funnel --bg --yes <port>` 暴露本机回环端口，从 `tailscale status --json` 读取固定 `*.ts.net` 地址，并定期核对 Funnel 配置；检测到已有其他服务的 Funnel 时标记致命错误，退出时只关闭自己启用的 Funnel。`development_config.py` 的 `[desktop]` 新增 `provider = 'tunnl' | 'tailscale'`（未写 `provider` 但有 `identity` 时沿用 `tunnl`），`bridge.py` 按提供方启动对应隧道。`http_app` 新增 `public_host` 参数，把固定 HTTPS 域名加入 legacy 路由的 Host 白名单，修复 Funnel 转发下 MCP initialize 返回 421 的问题。
- **配置切换：** 本机 `.local/development.toml` 改用 `provider = 'tailscale'`，`development.example.toml` 与 README 补充 Tailscale Funnel 接入步骤和后台运行说明。

## 0.3.17 · 2026-12-25

- **等待写放大修复：** `job_status` 的 `wait_seconds` 等待循环只在作业状态变化和返回前更新任务作业记录，不再每 0.2 秒触发一次任务写事务。

## 0.3.16 · 2026-12-25

- **续做协议：** `bridge.py` 的 `TASK_INSTRUCTIONS` 明确工具调用上限或用户说「继续」后的流程：先 `resume_task` 读取最新 `next_step`，不重复已完成步骤；每个可验证里程碑、启动长作业前或结束未完成回合前调用 `checkpoint_task`。同步补充 `resume_task`、`checkpoint_task` 工具说明与 README。
- **减少轮询调用：** `job_status` 新增 `wait_seconds`（0–60），可在一次调用内等待运行中的作业完成后再返回状态与输出。

## 0.3.15 · 2026-12-25

- **隧道非致命启动：** `desktop_tunnel.py` 首次连接失败不再直接终止服务或让 `bridge.py` 启动退出；启动等待超时或致命 SSH 错误时返回空地址并继续在后台重连，`/healthz` 始终反映本机服务状态并附带 `tunnel` 字段，避免 watchdog 因隧道断线重启本机服务。首次就绪时通过 `on_ready` 回调写入 `.local/desktop-link.txt`，该文件在退出时保留供下次启动提前恢复 OAuth 地址。
- **权限默认拒绝：** `access_policy.py` 将未分类工具的默认权限改为要求 `file_read`、`file_write`、`commands` 全部开启，并补齐桌面工具与 `prepare_development_task`、`get_local_access` 的分类。
- **配置清理：** 移除本机 `.local/development.toml` 中不存在的 `lint-and-validate` Skill 路径。

## 0.3.14 · 2026-12-25

- **文件发现与元信息（第一步）：** 新增 `glob_files`（支持通配符、深度限制与忽略规则，优先调用 `rg` 并提供无 `rg` 时的防符号链接安全回退）和 `file_stat`（批量查看文件大小、行数、换行符、BOM 与二进制标识，拦截硬链接越界泄露）。
- **原子多块编辑与 Git 只读查询（第一步）：** 新增 `replace_text_blocks` 支持单文件 1–32 处非重叠字面量原子预览/替换并保留 BOM/CRLF；抽取公共安全上下文 `_git_repo_context`，新增结构化 `git_status` 与 `git_log`；修复 `bridge.py` 的 Bash 探测逻辑，在缺少 MSYS2 Bash 时自动回退到 Git Bash（`find_preferred_bash`）。
- **备份还原、文件管理与补丁增强（第二步）：** `_commit_text_edit` 新增 `meta.json` 校验元数据并暴露 `restore_text_backup`（支持冲突检测、强覆盖及恢复已删文件）；在工作区/任务树内新增 `move_workspace_file` 与 `delete_workspace_file`，在本机绝对路径侧新增带备份的 `delete_local_file`；扩展 `apply_patch` 支持文件删除与重命名（含纯重命名和空文件删除）。
- **全量作业日志检索、Serena 热复用与 DevTools 补齐（第三步）：** `jobs.py` 增加基于 `SpooledTemporaryFile` 的全量日志缓冲（上限 8 MiB）及 `search_job_output` 工具，突破 64 KiB 尾部窗口限制；`bridge.py` 新增 `TaskSerenaPool` 按 `(task_id, worktree)` 复用 `keep_alive=True` 的 Serena 会话，并在 `finish_task` / `cancel_task`（通过 `TaskRuntime.on_task_ended`）及服务退出时自动释放；`.local/development.toml` 为 `chrome_devtools` 白名单补充 `get_network_request`、`get_console_message`、`press_key`、`hover`、`handle_dialog`（保留 `--no-javascript-evaluation`）。
- **语义重构、工作区诊断、交互式作业、Git 闭环与工具面裁剪（第四步）：** 扩展 Serena 白名单支持 `find_declaration`、`find_implementations` 及 5 项语义重构（`rename_symbol`、`replace_symbol_body`、`insert_before_symbol`、`insert_after_symbol`、`safe_delete_symbol`），并在统一入口 `task_serena`（现支持省略 `task_id` 操作默认工作区）中新增批量 `get_workspace_diagnostics`；新增 `git_blame` 与带自动备份的 `git_revert_file`；`start_job` 新增 `interactive=true` 模式并暴露 `send_job_input` 支持向运行中进程写入标准输入与关闭 stdin（EOF）；`.local/development.toml` 为 `chrome_devtools` 补齐 `upload_file` 与 `evaluate_script`（移除 `--no-javascript-evaluation`）；新增 `[surface]` 配置段（`desktop_rpa`、`direct_serena`、`flow_images`）按场景裁剪工具面，本机默认关闭重复的顶层 `serena_*` 透传以降低上下文占用。
- **权限与回归验证：** 在 `access_policy.py` 为全部新增工具与 `task_serena` 读写操作补齐细粒度权限控制；新增 `test_project_upgrades.py`、`test_phase3_upgrades.py`、`test_phase4_upgrades.py`，全量 17 个测试文件全部通过。

## 0.3.13 · 2026-12-16

- **Skill 路由：** 新增 `skill_router.py` 与 `route_skill`、`read_skill_router`、`skill_router_catalog` 三个工具，按本机 `_ROUTER.md` 意图表匹配 Skill，支持中文整词与汉字二元组混合评分、别名双向解析及目录实况对账；新增 `CODE-REVIEW.md`、`SKILL-ROUTING.md` 说明。
- **看门狗：** 新增 `watchdog.py`、`watchdog_ctl.py`、`watchdog.cmd`、`watchdog-silent.vbs`、`install-watchdog-task.ps1` 与 `WATCHDOG.md`，为 `bridge.py` 提供健康探测、故障分层重启、熔断冷却、暂停/恢复和登录自启，支持无窗口后台运行。
- 修复 `tunnl.gg` SSH 隧道断线重连 3 次后永久退出导致公网 MCP 失效的问题，改为有上限指数退避持续重连，并在 `/healthz` 中联动上报隧道致命故障或超期断连状态。
- 新增 SSH 客户端异常崩溃（如 MSYS2 `0xC0000142`）自动回退到系统原生 OpenSSH 客户端的机制，并复用单个 `tunnl-ssh.conf` 避免临时配置堆积。
- 修复 `bridge.py` 命令行入口未启用 `--stop-file` 优雅停机监听的问题，并修复看门狗冷却期重复刷事件与每轮覆写 `watchdog-child.json` 的缺陷。

## 0.3.12 · 2026-12-09

- 新增 Google Flow Agent 多场景作业，按场景保留媒体 ID，在独立项目生成并下载一个原图 ZIP。
- Agent 作业可用原 job_id 续查和补下载。

## 0.3.11 · 2026-12-09

- Google Flow 普通生图支持后台提交、原任务续查和成品补下载。
- 复用 Flow 专用无头 Chrome Profile，按现有本地权限读取参考图和保存生成文件。
- 记录已存在的媒体与本次成品，保留部分成功和 Flow 页面错误。

## 0.3.10 · 2026-12-09

- Chrome DevTools 可沿用现有本机启动配置和工具权限，并使用独立持久 Chrome Profile 无头运行。
- 新增 Flow 首次登录命令，支持同一 Profile 在登录后继续后台访问。
- 文档补充其他 Windows 电脑的 Chrome DevTools 安装与 Flow 登录步骤。

## 0.3.9 · 2026-12-08

- 后台作业支持跨对话找回、请求标识去重和重启后回执。记录保留七天，历史作业不自动运行。
- 独立 Chrome DevTools 会话默认后台运行；Windows-MCP 0.9.1 的观察工具与鼠标键盘输入分开锁定。
- 新增多文件分段读取、精确文本编辑预览、备份和差异，覆盖项目路径和已授权的 Windows 绝对路径。
- 增加分层连接诊断和独立 OAuth 配对、续期及撤销。原 HTTPS 连接入口可继续使用。

## 0.3.8 · 2026-12-08

- Bash 和 PowerShell 7 命令短等后自动返回后台作业 ID，保留短命令的输出与退出码。
- 作业状态可同时返回增量输出，工具说明引导 Gemini 合并相关步骤并跟踪原作业。

## 0.3.7 · 2026-12-08

- 移除本机 Bash、PowerShell 7 和后台作业的 2,000 字符命令限制。命令正文通过标准输入传给解释器。

## 0.3.6 · 2026-12-07

- 首次公开发布。Windows 启动入口使用可移植的本地配置，后台启动和服务日志分别记录。
- 修复 PowerShell 命令内弯引号导致的解析错误。

## 0.3.5 · 2026-12-07

- 批量开工入口只返回任务、工作树和 Git 状态。项目说明、Skill 和检查点改为按需调用。

## 0.3.4 · 2026-12-07

- 新增 `prepare_agent_task`，集中返回工作树、项目说明、Git 状态和相关本机 Skill 的摘要。支持用任务 ID 续做。
- 新增 `review_agent_task`，集中返回暂存及未暂存差异、未跟踪状态和实际后台作业退出码。
- 已登记但路径缺失的可选 Skill 会跳过并记录日志，服务仍可启动。

## 0.3.3 · 2026-12-05

- 本机默认监听端口改为 `18768`。支持后台启动。
- 命令工具优先使用 MSYS2 Bash，同时提供 PowerShell 7。即时命令和后台作业沿用任务目录、命令权限开关、退出码和停止入口。

## 0.3.2 · 2026-12-03

- 新增本机文件复制、移动和重命名，保留二进制内容并保护已有目标文件。
- 新增 Windows 本机图片 OCR 和 PDF 分页正文读取。
- 新增本机 `access.toml`，可分别撤销文件读取、文件写入和命令执行。保存后，新调用即时使用最新权限。

## 0.3.1 · 2026-12-03

- 新增本机绝对路径工具。启用后，可列出磁盘目录、读写 UTF-8 文本，以及把原始文件作为 MCP 工具结果传给 Gemini。
- 保留 Windows 权限边界、连接凭据保护及活动开发任务的工作树写入锁。

## 0.3.0 · 2026-12-02

- 本机项目登记、多项目任务与 `HEAD` 工作树隔离，支持只携带点名的原工作区改动。
- SQLite 保存任务、检查点和后台作业结果，按项目恢复并重新核对 Git 状态。
- 为文件、补丁、Git 差异、Serena 和命令加入任务范围。托管写入按工作树独占，任务交付时保留工作树供审查。

## 0.2.2 · 2026-12-02

- 通过 MCP 发现和检索本机 `.agent` 或 `.agents` 中已有的 Skill，匹配后从原路径读取文件。

## 0.2.1 · 2026-12-02

- 提供可在 Gemini 中启用的「本机开发」Skill。
- 增加只读 `prepare_development_task`，根据结构化意图和命令限制选用本机 Skill 和开发工具。

## 0.2.0 · 2026-12-02

- 增加项目说明读取、代码搜索、按行读取、文本补丁和 Git 差异。
- 支持选择本机 Skill、隔离接入 Serena，以及按工具名单转发其他本机 MCP。
- 后台命令支持任务 ID、增量日志、退出码和进程树停止。
- 支持配置已注册的 tunnl.gg 专用 SSH 身份，使用固定 HTTPS 入口连接 Gemini 桌面端。

## 0.1.1 · 2026-12-02

- Git Bash 本机对话框可按次批准，或为同一启动目录连续批准 10 分钟。
- 增加显式启动参数 `--unattended-bash`，并让 Git Bash 中的 `python` 使用本机 MCP 的运行环境。
- Windows-MCP 在后台通过 `pythonw.exe` 启动，保留 MCP 管道和诊断输出。

## 0.1.0 · 2026-12-02

- 提供 Gemini Web 的 Windows 回环 MCP、桌面截图与操作、工作目录读写和 Git Bash 执行。
- 提供 Windows 启动脚本和跨电脑分发包。
