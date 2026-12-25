# 代码审查走 Serena MCP

当用户提出**审查代码**类需求时，`route_skill` 会自动识别，并指示调用方 AI 直接调用 Serena MCP 工具，以符号级证据审查，而不是通读整个文件。

## 触发判定

需要**同时**满足「审查动词」和「代码名词」，避免把界面评审误判成代码审查。

| 类别 | 词元 |
| --- | --- |
| 审查动词 | 审查、评审、审一下、审下、审阅、检查、排查、复核、review、audit、inspect |
| 代码名词 | 代码、code、函数、方法、类、模块、实现、逻辑、分支、提交、commit、diff、改动、变更、补丁、patch、pr、漏洞、bug、缺陷、重构、质量、规范、边界、异常 |
| 否决词 | ui、ux、无障碍、样式、视觉、配色、排版、设计稿、界面 |

否决词命中时，除非同时明确提到「代码 / code / diff / commit」，否则不判为代码审查。

### 实测判定

| 请求 | 结果 |
| --- | --- |
| 帮我审查一下这段代码 | ✅ 命中 |
| review this diff before I merge | ✅ 命中 |
| 这个模块的逻辑有缺陷吗，帮我排查 | ✅ 命中 |
| 检查一下这个函数的实现质量 | ✅ 命中 |
| 帮我审一下这次提交的改动 | ✅ 命中 |
| 帮我审一下这段 UI 符合无障碍吗 | ✅ 不命中（→ `web-design-guidelines`） |
| 这个页面样式和视觉不行，重做设计稿 | ✅ 不命中（→ `pixel-twin-lab`） |
| 我要做个新功能，先想清楚方案 | ✅ 不命中（→ `brainstorming`） |
| 做个 Excel 报表带透视表 | ✅ 不命中（→ `office`） |

## route_skill 的返回

命中时 `code_review` 字段携带完整流程，`next` 直接指向 Serena：

```json
{
  "code_review": {
    "detected": true,
    "tool": "serena",
    "serena_available": true,
    "tools": ["serena_find_symbol", "serena_find_referencing_symbols",
              "serena_get_diagnostics_for_file", "serena_get_symbols_overview"],
    "workflow": [...],
    "path_rule": "...",
    "do_not": [...]
  },
  "next": "Code review detected: call the Serena MCP tools above directly, ..."
}
```

## 审查工作流（参数按实测 schema）

| 步骤 | 工具 | 参数 |
| --- | --- | --- |
| 1. 摸清符号 | `serena_get_symbols_overview` | `relative_path` |
| 2. 定位定义 | `serena_find_symbol` | `name_path_pattern`, `relative_path` |
| 3. 找出调用方 | `serena_find_referencing_symbols` | `name_path`, `relative_path` |
| 4. 拿诊断 | `serena_get_diagnostics_for_file` | `relative_path` |

**注意参数不一致**：`find_symbol` 用 `name_path_pattern`，`find_referencing_symbols` 用 `name_path` 且 `relative_path` 也是必填。凭记忆写会触发 pydantic 校验失败。

## 路径规则（易错点）

`relative_path` 相对的是**项目根**，即配置的 workspace 目录，**不是服务安装目录**。

```
项目根 = <配置的 workspace 目录>
✔ apply-glass-theme.py
✘ workspace/apply-glass-theme.py   （会被拼成 ...\workspace\workspace\...）
```

## 审查纪律

- 符号查询能回答的问题，不要通读整个文件；
- 不下没有依据的结论——缺陷必须有诊断或调用方引用作为证据；
- 本项目当前是 Python 脚本，`get_diagnostics_for_file` 返回 `{}`，此时以符号位置与调用方引用作为证据。

## prepare_development_task 新意图

新增 `intent="review"`：

```
skills: ['requesting-code-review', 'review-agent']
tools : ['project_info', 'list_directory', 'read_lines',
         serena_find_symbol', 'serena_find_referencing_symbols',
         'serena_get_diagnostics_for_file', 'serena_get_symbols_overview',
         'git_diff', 'read_files_batch']
```

Serena 工具在 `review` 意图下**不受 `allow_commands` 限制**，因为它们只做只读符号分析，不执行 shell。

## 环境基线

- Serena 版本：**2.1.0**（由 `[serena]` 配置指向本机 `serena.exe`）
- 启动方式：由 `[serena]` 配置项指向可执行文件，bridge 以 stdio 拉起
- 暴露工具：`serena_find_symbol`、`serena_find_referencing_symbols`、`serena_get_diagnostics_for_file`、`serena_get_symbols_overview`，外加 `task_serena`
- 全部为只读，已列入 `access_policy.py` 的 `_READ_TOOLS`

## 实测验收

- 意图判定：5/5 命中、4/4 正确放过
- 端到端四步全部返回真实数据：
  - 符号表：13 个常量 + 4 个函数 + 2 个变量
  - `find_symbol(js_escape)` → 第 462–463 行
  - `find_referencing_symbols(js_escape)` → `strip_block` 内 467/468 两处引用
  - `get_diagnostics_for_file` → `{}`（Python 无 LSP 诊断，属预期）
