# Gemini Web Windows MCP

Gemini 可以通过此 MCP 操作 Windows 文件、调用本机开发工具和运行命令。本机监听 `127.0.0.1:18768`，优先使用已安装的 MSYS2 Bash，其次使用 PowerShell 7。

## 安装

解压发布页的源码包，安装 [PowerShell 7](https://learn.microsoft.com/powershell/scripting/install/installing-powershell-on-windows)、[Git for Windows](https://git-scm.com/install/windows) 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。已有 Python 3.14 环境可先安装 `requirements.txt`，再用 `GEMINI_MCP_PYTHON` 指定其 `python.exe`。

- `GEMINI_MCP_MSYS2_BASH` 可指定 MSYS2 的 `bash.exe` 完整路径。程序也会识别系统盘 `msys64` 下的默认安装。
- PowerShell 7 优先从 `PATH` 查找，也可用 `GEMINI_MCP_PWSH_EXE` 指定其 `pwsh.exe` 完整路径。

## Windows 桌面端固定接入

1. 在程序目录使用 Windows OpenSSH。固定 HTTPS 地址由 tunnl.gg 提供，需要在其账户下登记专用 SSH 公钥。
2. 在程序目录创建 `.local`，再运行 `ssh-keygen -t ed25519 -f .local/desktop_ed25519` 生成这台电脑的专用密钥。启动隧道时，所用 SSH 客户端需要能通过 SSH Agent 读取已解锁的密钥，或直接读取可用于无人值守启动的密钥。
3. 运行 `ssh -t -i .local/desktop_ed25519 -o IdentitiesOnly=yes -l link proxy.tunnl.gg`，首次连接请核对[官方主机指纹](https://tunnl.gg/docs#verify-the-host-key)。打开命令显示的绑定页面，用自己的账号登记这把公钥。每台电脑使用自己的专用密钥。 [固定地址设置说明](https://tunnl.gg/stable-urls)
4. 将 `development.example.toml` 复制到 `.local/development.toml`，取消 `[desktop]` 和 `identity = 'desktop_ed25519'` 的注释。双击程序目录下的 `start-desktop.vbs` 在后台启动。依赖安装和启动器错误查看 `.local/launcher.log`，服务日志查看 `.local/bridge.log`。
5. 在 **Gemini 桌面端 → 关联应用 → 自定义** 粘贴 `.local/desktop-link.txt` 中的完整 HTTPS MCP 地址。地址的路径包含连接密钥。保留同一个身份和 `.local/connection-key`，重启后可以继续使用同一个关联应用。

## 本机开发配置

程序从 `.local/development.toml` 读取由本机使用者控制的配置。这个配置、MCP 可执行文件和桌面隧道私钥都放在所选工作区之外。Windows 版通过启动参数选择本次操作的项目目录。

- `[skill_catalog]` 的 `roots` 可加入本机 `.agent/skills` 或 `.agents/skills` 目录。MCP 从这些目录的一层子目录发现 `SKILL.md`。链接到目录外的已安装 Skill 可用 `[skills]` 单独配置；遇到同名时优先用这个显式配置。
- `list_skills` 查看可用项，`search_skills` 按名称或简短关键词匹配并返回说明，`read_skill` 从本机直接读取选中的 `SKILL.md` 或其目录内的相对引用文件。新增 Skill 目录后重启服务更新列表，已有 Skill 的文件内容在读取时获取。
- `[serena]` 的 `command` 指向本机 Serena 可执行文件。程序使用独立的 `.local/serena` 数据目录启动，只开放 `serena_find_symbol`、`serena_find_referencing_symbols`、`serena_get_diagnostics_for_file` 和 `serena_get_symbols_overview`。
- `[[mcp]]` 配置其他本机 MCP。可用绝对路径指定 stdio 程序，也可填写本机回环地址。`tools` 是必填白名单，工具名带配置项的前缀。`{workspace}` 会替换成所选项目目录，`env_vars` 仅指定需要传入的环境变量名称。
- `project_info` 读取项目说明。`search_code` 支持字面量或正则搜索，`read_lines` 按行读取，`apply_patch` 支持工作区内的文本补丁，`git_diff` 查看有根 `.git` 目录的项目差异。新建的未跟踪文件可用 `git status --short` 检查。
- `start_job` 启动后台命令并返回 `job_id`。使用 `job_status` 取退出码，`read_job_output` 按游标读取最近 64 KiB 的输出，`stop_job` 停止该任务的进程树。关闭本机 MCP 服务会回收它启动的后台任务。

## 访问工作区外的本机文件

在 `.local/development.toml` 加入以下配置后重启 MCP。工具使用运行 MCP 的 Windows 用户权限。

```toml
[local_files]
enabled = true
```

- `list_local_directory` 省略 `path` 时显示 Windows 盘符。填写本机绝对路径时列出对应目录。
- `read_local_text` 和 `write_local_text` 用于读取和写入 UTF-8 文本，单个文件上限 128 KiB。覆盖已有文件需要 `overwrite=true`。活动任务管理的工作树用任务 ID 写入。
- `copy_local_file`、`move_local_file` 和 `rename_local_file` 用绝对路径操作普通本机文件，适用于图片和 PDF。目标路径须空闲。跨盘移动报告目标已提交却保留源文件的情况。
- `inspect_local_media` 在本机识别图片中的文字，或按 `start_page` 和 `page_count` 提取 PDF 文本。一轮最多读取 4 页。图片 OCR 使用 Windows 已安装的语言包。没有可提取文本的 PDF 页面会返回空文本。
- `load_local_attachment` 将单个本机文件的原始内容作为工具结果传给当前对话。PNG、JPEG、GIF、WebP 使用 MCP 图像内容，其他文件使用带 MIME 类型的嵌入资源。附件区的显示和内容解析由 Gemini 客户端决定。大文件受可用内存、传输和 Gemini 客户端限制影响。

在 Gemini 中选中该关联应用后，可以让它用 `load_local_attachment` 读取你指定的图片。文件读取在后台执行。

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

开工时可用 `prepare_agent_task`，传入任务摘要和所选项目，一次取得任务 ID、工作树和 Git 状态。用同一个 `request_id` 重试可避免重复创建。已有任务可用 `task_id` 打开。项目规则用 `project_info` 读取，Skill 和检查点分别用 `read_skill`、`resume_task` 按需读取。

跑完测试后用 `review_agent_task`，传入 `task_id` 和实际测试作业 ID（`verification_jobs`）。它会一起返回暂存差异、未暂存差异、未跟踪文件状态和退出码。差异是查询当时的状态，作业退出码对应被选中的那次运行。用 `finish_task` 结束写入权。

在 `.local/development.toml` 的 `[projects]` 表中登记已经授权的项目目录。项目 ID 使用字母、数字、短横线或下划线。省略该表时，原启动工作区作为 `default` 项目。项目目录重叠时，任务使用独立的 Git 工作树。

```toml
[projects]
frontend = '<前端项目绝对路径>'
backend = '<后端项目绝对路径>'
```

1. 用 `list_projects` 选择已登记项目，再用 `start_task` 提交简短需求和有序的 `project_ids`。第一个作为主项目。预计修改多个文件时传 `multi_file: true`；Git 根目录有未提交改动时也会隔离。隔离从 `HEAD` 开始，`carry_files` 只携带你明确指定的文件。遇到需要隔离却包含受限链接或子模块的仓库时，工具会显示具体错误。
2. 文件读写、项目查找、Git 差异和命令工具都传 `task_id`。访问第二个项目时再传 `project_id`。在任务工作树里需要 Serena 时，用 `task_serena`。同一个工作树同时只有一个任务拥有托管写入权，分开的工作树可以各自运行后台命令。
3. 使用 `checkpoint_task` 记录简短进度、测试结果和下一步。用 `resume_task(project_id=...)` 查看并续做。只有一个未完成任务时返回该任务；多个时返回候选 ID。工具在重新打开任务时检查真实 Git 状态和已知后台任务。服务重启前已观察到的退出码会保留；仍未确认的旧作业会标记为中断。
4. 验证通过后把实际通过的后台作业 ID 传给 `finish_task` 的 `verification_jobs`，同时报告 Git 差异。该任务会进入待审查，工作树和记录保留供你决定是否合并。使用 `cancel_task` 结束写入权前，先让该任务的后台命令退出。

任务记录和隔离工作树保存在 `.local/agent-tasks`。命令以当前 Windows 用户身份运行，受 `.local/access.toml` 中的 `commands` 开关管理。

## 按任务使用本机 Skill

Gemini 选择本机 MCP 后，可通过 `search_skills` 查找本机已有的 Skill，再通过 `read_skill` 获取指令。`prepare_development_task` 按 `intent` 和 `allow_commands` 推荐已配置的调试、测试驱动开发和验证 Skill，以及当前可用的开发工具。MCP 仅在客户端调用工具时收到参数。需要明确指定该关联应用时，可用 `@` 选择。 [Gemini 自定义关联应用说明](https://support.google.com/gemini/answer/17209137)

## Chrome 网页接入

1. 将压缩包解到 D 盘或 E 盘。安装 [Git for Windows](https://git-scm.com/install/windows)、[uv](https://docs.astral.sh/uv/getting-started/installation/) 和 [MCP SuperAssistant Chrome 扩展](https://chromewebstore.google.com/detail/mcp-superassistant/kngiafgkdnlkgmefdafaibkibegkcaef)。
2. 双击 `start.cmd` 使用程序目录旁的 `workspace`，或把工作目录的完整路径作为第一个参数传入。首次启动用 uv 安装 Python 3.14 和依赖。
3. 在 Gemini 网页打开扩展侧栏，连接服务时选择 **Streamable HTTP**，输入启动窗口显示的 `MCP URL`。链接含本机访问密钥，只填入扩展设置。保持启动窗口和 Windows 用户桌面会话打开。
4. 在新聊天中用扩展的 **Insert** 按钮附加 MCP Instructions，再发任务。可先让它列出工作目录，然后新建并读回 `check.txt`。

## 能力和权限

- 桌面工具提供截图、窗口 UI 树、鼠标和键盘。它们作用于当前登录的桌面。给 Gemini 使用的文件内容、命令输出和桌面工具结果可能进入聊天。
- 文件工具在指定目录内列目录、读取和写入 UTF-8 文本，单文件最多 128 KiB。写入同名文件时需指定 `overwrite`。
- `run_bash` 和 `run_pwsh` 分别运行 MSYS2 Bash 和 PowerShell 7，返回退出码、标准输出和错误输出。
- 耗时命令使用 `start_job`，默认使用 Bash。需要 PowerShell 时传 `shell="pwsh"`。使用 `job_status`、`read_job_output` 和 `stop_job` 管理作业。
- 可直接运行 `python script.py` 或 `python -c "..."`。默认使用本机 MCP 所在的 Python 环境。
- Gemini 可能按自己的工具权限显示确认。系统权限和本机命令开关仍然生效。
- 后台服务默认使用 `18768`，可用程序目录下的 `stop-desktop.cmd` 停止。前台运行 `start.cmd` 时可按 `Ctrl+C` 停止。

桌面操作来自 [CursorTouch/Windows-MCP](https://github.com/CursorTouch/Windows-MCP)，网页扩展来自 [MCP SuperAssistant](https://github.com/srbhptl39/MCP-SuperAssistant)。Gemini 网页和扩展版本会影响截图或工具结果的传递方式。
