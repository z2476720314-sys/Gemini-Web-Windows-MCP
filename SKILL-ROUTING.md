# Skill 路由（_ROUTER.md 驱动）

每次收到用户对话或请求时，AI 先按本机 `_ROUTER.md` 匹配技能，再执行任务。这是把「凭技能名猜内容」变成「按意图查表」的机制。

## 三个新工具

| 工具 | 作用 | 何时用 |
| --- | --- | --- |
| `route_skill(request, limit=5)` | 把用户请求匹配到 `_ROUTER.md` 意图表，返回按分数排序的技能 | **每个请求的第一步** |
| `read_skill_router()` | 返回 `_ROUTER.md` 全文（意图索引 + 规则 + 清单） | 需要看完整决策规则时 |
| `skill_router_catalog()` | 报告文档与磁盘实况的差异（漂移审计） | 排查「表里有、实际读不到」 |

## 推荐调用顺序

```
用户请求
  → route_skill(request)            # 拿候选技能 + loadable 判定
  → read_skill(name)                # 读中选技能的 SKILL.md
  → 按该技能的流程执行任务
```

`route_skill` 会直接给出下一步：

```json
{"next": "Load it with read_skill(name='systematic-debugging') before acting."}
```

## 关键设计：不只读文档，还要对账

`_ROUTER.md` 是人工维护的，必然漂移。当前实测状态就存在这种不一致：文档第 8 节记录 44 个技能、标注 6 个损坏，而磁盘实际只有 38 个目录。

因此 `route_skill` 对每个候选做**实况校验**，分三类：

| 判定 | 含义 | 处理 |
| --- | --- | --- |
| `loadable` | 目录存在且 SKILL.md 无 NUL 污染 | 正常调用 |
| `host-provided` | 文档提到、目录里没有（如 `office`，由客户端自带） | 视为可用 |
| `not in the enabled catalog` | 文档提到、目录没有、客户端也不提供 | 降级到兜底 |

校验依据是宿主真实的加载规则：`SKILL.md` 前 8192 字节内出现 NUL 会被整份丢弃。

## 中文匹配

`_ROUTER.md` 的触发词是中文，而整词匹配对中文近乎失效（「页面太丑…落地页视觉」与「落地页/官网/作品集/首屏，嫌页面 AI 味」没有共同词元）。

实现为**整词 + 汉字二元组**混合评分：

- 整词命中权重 `3`，除以查询词总数做归一化；
- 汉字二元组每命中一个权重 `1.5`；
- 单个二元组（如「页面」「帮我」）视为噪音，**至少命中两个二元组**才算数。

实测 9 个用例：

| 请求 | 命中 |
| --- | --- |
| 页面太丑了，帮我重做落地页视觉 | `design-taste-frontend` |
| 接口报错 500，测试失败，找根因 | `systematic-debugging` |
| 我要做个新功能，先想清楚方案 | `brainstorming` |
| 写个 CI 脚本要能容错 | `bash-defensive-patterns` |
| 帮我审一下这段 UI 符合无障碍吗 | `web-design-guidelines` |
| 把模糊需求整理成给 AI 的精确指令 | `refining-prompts` |
| 做个 Excel 报表带透视表 | `office`（host-provided） |
| 有没有技能能帮我做视频 | `find-skills` |
| nothing relevant here at all | 0 条（正确不误报） |

## 别名问题与修复

`_ROUTER.md` 里目录名与调用名不一定相同：目录 `grilling`，调用名 `grill-me`。路由返回的是**调用名**，但原 `read_skill` 只认目录名，直接照着路由结果调用会报 `That local skill is not enabled.`

已让 `read_skill` 支持双向解析：先按目录名查，查不到再按别名映射回目录。现在 `grill-me` 与 `grilling` 都能读到同一份内容。

## 配置依赖

路由根来自 `.local/development.toml` 的 `[skill_catalog] roots`：

```toml
[skill_catalog]
roots = ['<本机 skills 目录>']
```

路由文件固定取该根目录下的 `_ROUTER.md`，上限 256 KiB。多个根时按顺序合并结果、按分数取最优，`read_skill_router` 取第一个可用文档。

## 权限

三个工具均为只读，已加入 `access_policy.py` 的 `_READ_TOOLS`，受 `file_read` 开关管理。

## 实测验收

- 工具注册：总数 66 → **69**，三个新工具均 `REGISTERED`
- 端到端：5 个真实请求全部「路由 → 加载正文」成功
- `read_skill_router`：返回全文 15729 字符（24930 字节）
- `skill_router_catalog`：`enabled=38 rows=42 documented=38 aliases={grilling: grill-me} unloadable=[]`
