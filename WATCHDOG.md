# 看门狗（Watchdog）运维说明

为 `bridge.py`（本机 MCP 服务，`127.0.0.1:18768`）提供进程级守护：健康探测、故障自动重启、崩溃熔断、暂停/恢复、开机自启。

## 组成

| 文件 | 作用 |
| --- | --- |
| `watchdog.py` | 守护主程序。单轮探测 → 判定 → 清理 → 重启。可前台运行，也可被 `watchdog_ctl.py` 以后台方式拉起 |
| `watchdog_ctl.py` | 控制面：`start` / `stop` / `stop-all` / `status` / `json` / `pause` / `resume` / `logs` |
| `watchdog.cmd` | Windows 薄封装，固定使用 `.runtime\service-venv` 的解释器 |
| `watchdog-silent.vbs` | 双击即静默拉起（纯 ASCII，WScript 按 ANSI 解析，不能写中文） |
| `install-watchdog-task.ps1` | 注册/卸载登录自启计划任务 |
| `.runtime/service-venv/` | 专用虚拟环境（Python 3.14.3 + 全部依赖），不依赖系统 `python.exe`，也不依赖 uv 缓存 |

## 运行时产生的状态文件（`.local/`）

| 文件 | 说明 |
| --- | --- |
| `watchdog.pid` | 守护进程 PID，用于幂等启动判断 |
| `watchdog.log` | 文本日志，只记录状态变化与重启 |
| `watchdog-events.jsonl` | 结构化事件流，最多保留 2000 行 |
| `watchdog-child.json` | 当前托管 bridge 根进程 PID，守护重启后据此重新接管 |
| `watchdog.pause` | 存在即暂停自动重启（守护本体继续存活） |
| `watchdog.stop` | 存在即让守护本体退出 |
| `bridge-console.log` | bridge 的 stdout/stderr 汇总 |

## 健康判定

探测 `GET /healthz`（该端点不需要 connection key），要求 HTTP 200 且响应体含 `ready`。启用桌面隧道时，若隧道线程遇到致命错误或持续断连超过 300 秒，`/healthz` 会返回 HTTP 503，由守护自动介入恢复；300 秒内的短暂断网则由隧道线程以 5–30 秒指数退避自行重连，不中断本机服务。连续 `--failures`（默认 2）次失败才判定为故障。bridge 刚启动后的 `--startup`（默认 35 秒）内只检查根进程是否存活，避免把慢启动误判为崩溃。

## 重启分层（只在必要时升级）

1. 向 bridge 写 `.local/stop-desktop.request`，等待 `--grace`（默认 12 秒）优雅退出。
2. 未退出则用 `taskkill /F /PID <根> /T` 终止整棵进程树。
3. 仍未退出则逐个 PID 强杀，并复查。

「根进程」通过沿端口持有者向上追溯祖先链求得，停止边界是守护进程自己的 PID，因此**不会牵连无关进程**。

## 熔断

5 分钟内重启达到 `--max-restarts`（默认 6）次后进入 `--backoff`（默认 120 秒）冷却，期间不再重启，并在日志与事件流中记一条 `cooldown`。这用于应对隧道不可达等持续性外部故障。

## 常用命令

```bat
watchdog.cmd start      :: 启动守护（幂等，已运行则无操作）
watchdog.cmd status     :: 守护状态 + bridge 状态 + 是否被托管
watchdog.cmd pause      :: 暂停重启（用于手工调试）
watchdog.cmd resume     :: 恢复重启
watchdog.cmd logs 80    :: 看最近 80 行日志
watchdog.cmd stop       :: 只停守护，bridge 继续运行
watchdog.cmd stop-all   :: 停守护，再停 bridge
```

## 开机自启

```powershell
# 注册（当前用户，登录时触发，无需管理员）
powershell -NoProfile -ExecutionPolicy Bypass -File .\install-watchdog-task.ps1

# 卸载
powershell -NoProfile -ExecutionPolicy Bypass -File .\install-watchdog-task.ps1 -Remove
```

任务名为 `GeminiWebWindowsMCP-Watchdog`。刻意使用**登录时触发**而非 SYSTEM 身份：bridge 启动时要拉起隧道（Tailscale Funnel 或 tunnl.gg SSH），需要当前用户会话下的身份与网络环境。

任务动作直接是 `pythonw.exe -B watchdog_ctl.py start --no-wait`，不经 `cmd.exe`、也不经 `wscript.exe`，因此登录时**零窗口、零闪框**。

## 无窗口运行

| 场景 | 做法 | 是否产生窗口 |
| --- | --- | --- |
| 守护本体 | `pythonw.exe` | 无 |
| bridge 子进程 | `pythonw.exe` | 无 |
| 登录自启 | 计划任务直调 `pythonw.exe` | 无 |
| 双击启动 | `watchdog-silent.vbs`（隐藏窗口） | 无 |
| 手动查状态 | `watchdog.cmd status` | 有（这是你自己开的终端） |

`pythonw.exe` 是 GUI 子系统程序，Windows **不会**为它分配控制台，这比 `CREATE_NO_WINDOW` 更彻底。代价是 `sys.stdout` / `sys.stderr` 为 `None`：

- `watchdog.py` 的 `run_windowless()` 把两者重定向到 `.local/bridge-console.log`；
- `watchdog_ctl.py` 统一走 `emit()`，没有 stdout 时静默跳过，不会抛异常。

验证方式：`Get-CimInstance Win32_Process -Filter "Name='conhost.exe'"` 中不应出现挂在这两个进程下的 conhost。

## 编码注意

`watchdog.cmd` 与 `watchdog-silent.vbs` 必须保持**纯 ASCII**。cmd 按当前代码页解析批处理，WScript 按 ANSI 解析 `.vbs`；写入 UTF-8 中文注释会导致语法错误（`800A0401 语句未结束`）或把注释当命令执行。说明性中文一律放在 `.md` 和 `.py` 里。

## 实测结论

| 场景 | 结果 |
| --- | --- |
| 冷启动（无服务） | 15 秒内就绪 |
| 强杀端口持有进程 | 14 秒恢复 |
| 强杀 bridge 根进程 | 15 秒恢复 |
| 强杀后守护接管既有实例 | 零中断，`supervised: yes` |
| 接管态下崩溃 | 16 秒恢复 |
| 暂停后杀死 bridge | 不重启（符合预期） |
| 恢复后重启 | 10 秒重新就绪 |
| 60 秒稳定性采样 | 12/12 通过 |
| MCP 功能（tools/list） | HTTP 200，工具正常返回 |
| 无窗口模式崩溃自愈 | 16 秒恢复 |
| 无窗口模式 conhost 数量 | 0 |

恢复耗时中有约 10–15 秒来自 bridge 启动时建立隧道（SSH `ConnectTimeout=10` / `STARTUP_TIMEOUT=15`，或 Tailscale Funnel 启动等待），属上游固定开销，不是守护层引入的延迟。

## 已知边界

- 守护进程自身被杀时，bridge **不会**被连带杀死（刻意设计），需下次 `start` 重新接管。
- 隧道不可达会让 bridge 启动失败；此时依赖熔断避免无限重启风暴，日志中会出现 `cooldown` 事件。
- 若外部以其他 Python 解释器手工启动 bridge，守护的健康探测仍然可用，但托管标识会显示 `supervised: no`；此时重启会先清理该实例再自行启动。
