# Gemini Web Windows MCP

通过 Gemini 的「自定义关联应用」操作自己的 Windows 电脑。可以读取和修改本机文件、检查 Git 项目、执行 Bash 或 PowerShell 7 命令，并跟踪后台作业。

## 安装和接入

1. 下载或克隆本仓库，把项目放到准备长期使用的目录。安装 [PowerShell 7](https://learn.microsoft.com/powershell/scripting/install/installing-powershell-on-windows) 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。要使用 Git 项目工具，还需要 [Git for Windows](https://git-scm.com/install/windows)。
2. 创建 `.local` 目录，将 `development.example.toml` 复制到 `.local/development.toml`。在项目目录生成此设备专用的 SSH 密钥。

   ```text
   ssh-keygen -t ed25519 -f .local/desktop_ed25519
   ssh -t -i .local/desktop_ed25519 -o IdentitiesOnly=yes -l link proxy.tunnl.gg
   ```

   首次连接请核对 [tunnl.gg 主机指纹](https://tunnl.gg/docs#verify-the-host-key)，然后在命令打开的绑定页面登记公钥。后台启动时，OpenSSH 需要能够读取已解锁的密钥。

3. 在 `.local/development.toml` 中启用以下配置，再双击 `start-desktop.vbs`。首次启动会准备 Python 3.14 和依赖。

   ```toml
   [desktop]
   identity = 'desktop_ed25519'
   ```

4. 打开 **Gemini → 关联应用 → 自定义**，粘贴 `.local/desktop-link.txt` 中的完整 HTTPS 地址。在对话中用 `@` 选择该应用，再发出任务。地址含本机连接密钥，请妥善保管。

本机默认监听 `127.0.0.1:18768`。双击 `stop-desktop.cmd` 停止后台服务。需要看到启动输出时，直接运行 `start.cmd`。后台启动错误查看 `.local/launcher.log`，服务日志查看 `.local/bridge.log`。

## 文件和开发工作

| 要做的事 | 工具 |
| --- | --- |
| 在工作区读取多个文件或指定行 | `read_files_batch`，单次最多 16 个文件 |
| 改动一段代码或配置 | `replace_text_block` 默认预览差异。设置 `preview=false` 应用前，会检查唯一匹配并保存原文件备份 |
| 搜索代码、应用补丁、查看 Git 改动 | `search_code`、`apply_patch`、`git_diff` |
| 查找和读取你配置的本机 Skill | `search_skills`、`read_skill` |
| 执行命令或批处理 | `run_bash`、`run_pwsh`、`start_job` |

要读取或修改工作区外的绝对路径，在 `.local/development.toml` 中启用以下设置并重启。之后可以用 `list_local_directory`、`read_local_text`、`write_local_text` 或相应的批量读取和编辑工具。项目任务仍使用其登记的工作区。

```toml
[local_files]
enabled = true
```

本机的读、写、命令权限可在 `.local/access.toml` 中分别设置，用 `get_local_access` 查询当前生效值。项目目录和 Skill 路径的配法见 [示例配置](development.example.toml)。

## 命令与后台作业

有 MSYS2 Bash 时优先使用它。默认安装位置以外的 Bash 可通过 `GEMINI_MCP_MSYS2_BASH` 指定。PowerShell 7 从 `PATH` 查找，也可通过 `GEMINI_MCP_PWSH_EXE` 指定。`start_job` 可用 `shell="pwsh"` 选择 PowerShell 7。

短命令直接返回输出和退出码。等候约 5 秒后仍在运行的命令会交回 `job_id`。已知耗时的脚本可以直接用 `start_job`。进程管理方式如下。

- `job_status(job_id, include_output=true)` 在一次调用里获取状态和输出。后续查询可传上一次的 `next_cursor` 读取新增内容。
- `list_jobs` 用于在新对话中找回作业。重试同一条命令时沿用 `request_id`，避免重复执行。
- `stop_job` 停止作业及其子进程。服务重启后可以查询近期回执，上次未完成的作业会显示为中断。

## 连接诊断和 OAuth

在项目目录运行以下命令，检查本机 MCP、原 HTTPS 入口和 OAuth 发现及授权响应。

```text
uv --cache-dir .runtime/uv-cache run --no-project --python 3.14 --with-requirements requirements.txt python mcp_control.py doctor
```

需要独立 OAuth 授权时，将末尾的 `doctor` 改成 `pair`，把命令给出的 `/mcp` 地址添加为 Gemini 自定义应用。客户端 ID 和密钥留空，在授权页面输入本机生成的一次性配对码。配对码十分钟内有效。`revoke` 撤销 OAuth 配对。

## 桌面与浏览器

Windows 桌面工具由 [CursorTouch Windows-MCP](https://github.com/CursorTouch/Windows-MCP) 提供，可查看当前窗口和截图，也可点击与输入。真实键鼠操作作用于你当前的 Windows 桌面。网页任务可以配置 `chrome_devtools` 的独立会话，默认在后台运行。


### 用同一份 Chrome 登录状态运行 Flow

如果已接入 `chrome_devtools`，继续使用现有的 `command`、`args`、`tools` 配置。一台新电脑先安装 Google Chrome 和 Node.js LTS，然后在项目目录安装 [Chrome DevTools MCP](https://github.com/ChromeDevTools/chrome-devtools-mcp)。

```text
npm --cache .runtime/npm-cache install --prefix .runtime/chrome-tools chrome-devtools-mcp
```

在 `.local/development.toml` 新增或更新现有 `chrome_devtools` 条目。用真实的本机绝对路径替换下列占位符。

```toml
[[mcp]]
name = 'chrome_devtools'
command = '<node.exe 的绝对路径>'
args = ['<项目根目录>/.runtime/chrome-tools/node_modules/chrome-devtools-mcp/out/Default/gen/src/bin/chrome-devtools-mcp.js', '--isolated', '--no-usage-statistics']
tools = ['new_page', 'navigate_page', 'list_pages', 'take_snapshot', 'click', 'fill', 'wait_for', 'close_page']
```

启动一次 MCP 以创建默认工作区。在项目目录执行以下命令，打开 Flow 的专用登录窗口。若启动时用了自定义工作区，执行时加上 `--workspace` 及同一目录。

```text
uv --cache-dir .runtime/uv-cache run --no-project --python 3.14 --with-requirements requirements.txt python mcp_control.py flow-login
```

看到 Flow 项目页后关闭这个专用窗口，再重启 MCP。程序会从同一条 `chrome_devtools` 配置启动无头 Chrome，使用 `.local/flow-chrome-profile` 持久保存登录。原有工具权限照常生效。登录失效时，先停止使用此 Profile 的 MCP，再运行 `flow-login` 重新登录。

如果需要恢复原启动方式，删除本机的 `.local/chrome-flow.enabled` 后重启。Profile 仍保存在原目录。

### 在 Gemini 中用 Flow 生图

启用专用 Chrome Profile 后，在 Gemini 对话中用 @ 选择这个关联应用。Flow 工具通过本机回环访问已登录的无头 Chrome，依赖由 requirements.txt 安装的 Playwright。首次登录后无需再打开 Chrome 窗口。

- `flow_generate` 在独立 Flow 项目中生成 1–4 张图片。可以指定模型、画幅、参考图、输出目录和费用上限。可用的模型和画幅以 Flow 页面为准。
- `flow_agent_images` 一次提交 2–4 个独立场景，使用 Flow Agent 的默认图像设置。结果包含场景编号、媒体 ID 和文件名，并保存一个原图 ZIP。
- `flow_wait` 用原作业 ID 继续查询。`flow_retry_download` 补下已生成的原图或 ZIP。生成工具需要请求 ID，重试同一请求时使用同一个 ID，避免重复生成。

默认保存到工作区的 flow-output。示例「用 Flow Agent 分别生成一张雨后的老街和一张清晨的河岸，打包保存到工作区。」
