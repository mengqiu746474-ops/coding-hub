---
name: task-model-routing
description: 在本地项目需要选择模型、分配子代理或使用 Muse 时，按任务难度、模型侧重、实际工具模态、隐私与时效规划执行和验收。适用于编程、排障、审查及相关视觉策划；简单任务可直接完成。
---

# 按任务选择模型与子体

把模型侧重当作候选依据，结合本项目表现与当前接口能力决定；不固定 Muse/Luna 优先，不要求多模型参与。本文不自动切换宿主模型。模型列表会变化，旧分配只代表当时的快照，不是永久映射。

## 先作判断

- 明确项目、完成标准、修改范围、已有改动与用户指定模型。任务很小且委派成本更高时直接完成。
- 对照当前会话可调用的代理、模型和工具。目录只说明已配置；账号可用、文件工具、图像/音频输入及质量需分别确认。没有证据标为未验证，不编造价格、速度或能力排名。

## 统一能力入口

需要判断“交给 Teams 还是 Muse 做媒体”时，先运行：

```powershell
python skills/task-model-routing/scripts/capability-router.py `
  --prompt '<本次任务>' --project '<项目绝对路径>' --task-id '<独立任务ID>'
```

它只对明确的新视频、图片或音频生成选择 `muse_media → mxbridge`；视频脚本、代码、
教程、提示词、已有媒体分析等仍走 Teams。混合任务先拆成独立子任务，不把代码和媒体
目标混在一次 Muse 请求里。`muse_media` 是外部能力角色，不属于 `/v1/models`，也不要
填进 `coding-team-auto` 的模型提案计划。

只有本次任务文本已选定、非敏感且用户明确允许发送时，才增加 `--dispatch-muse
--non-sensitive --approved-for-muse`。该入口不自动附加或扫描项目文件。真实完成必须
有终态任务和实际媒体附件，并检查产物；文字标记不算媒体成功。等待结果不明时用输出
中的 `--resume-task task_xxx` 续查，不重新创建。详见 [Muse 能力路由](../../../docs/muse-capability-routing.md)。

- 涉及多模型、长任务或 API 模型会变化时，先运行实时路由器；不要直接照抄文档中的模型名：

  ```powershell
  python skills/task-model-routing/scripts/model-router.py --dry-run
  ```

路由器读取当前 `/v1/models`，与本地 catalog 及 `custom-models.json` 中已启用的自定义渠道/模型映射合并，以模型真实存在、上下文窗口、文本/工具/视觉输入和健康状态为硬条件。当路由中存在可用自定义 API 时，默认（`auto`）与本地模型一起混合分配任务；未配置可用自定义 API 时默认分配本地模型。可用 `--pool`、`--include-host-native` 与 `custom-models` 子命令管理自定义渠道、Powertools 同步与池拆分；首选模型消失时自动使用下一候选，并在 `degradation` 中说明原因。单模型 400/403/404/408/429/5xx 或空响应冷却后换候选，网络超时只对当前模型重试一次；HTTP 401 停止当前供应商请求并在多供应商间按隔离健康状态切回可用候选或修复认证。`--probe` 只对少量本地网关候选发送最小文本请求；成功不等于长上下文、工具或视觉质量已验收。
- 选择满足质量和权限要求、总耗时与返工成本合适的执行者。代码、长上下文或视觉侧重应来自实际结果或可信资料，不能仅看名称。需要角色细分、Muse 和失败处理时读 [routing.md](references/routing.md)。

## 分配与执行

可选 coding_implementer、coding_investigator、coding_reviewer、visual_planner、muse_text_delegate。角色不固定 model 或推理档；只有当前入口允许覆盖模型/档位时才显式选择，不指定则按入口规则继承。若覆盖需要 fork_turns=none，则提供已获准的最小独立任务说明；任务必须继承完整历史时使用继承模型或主代理，不绕过工具限制。工具不支持角色名时，把职责作为内置子代理的任务说明传入。

说明项目绝对路径、目标和验收、允许修改的文件、项目约定、已有改动、依赖输入、资料外发许可、结果格式与检查方式。并行只分配无冲突文件或独立只读工作，子体不得撤销他人修改。可委派全部实现，主代理保留整合、审查和交付责任。

Muse 是独立外部文本入口，只有同时满足本次资料范围已选定、内容非敏感、明确允许发送三个条件时才提交。不要把 muse-chat 当作未经验证的宿主模型。HTTP 文本 MCP 与已打开浏览器的 MCP 属于不同链路；浏览器链路只附着已有 `muse.ai` CDP 标签，不创建浏览器或第二个标签。媒体生成/图片分析应选真实支持所需输入输出的工具，完成需查看产物。

## 验收与接管

按风险审查实际文件/diff，运行必要项目检查；复杂或高风险逻辑可加独立审阅，小改不强制二次委派。注明未运行测试的原因，代理说完成不等于验收通过。

单模型出现 400、403、404、408、429 或 5xx 时，将该模型记入冷却并换下一满足硬条件的候选；这不是无限重试。HTTP 401 表示整个 provider 认证失败，应停止换模型并先修凭据。网络超时只在有具体恢复依据且符合时效时重试一次。结果缺陷可作一次有针对性的纠正，仍不合格则换模型或主代理接管，不循环转交。告知用户影响结果的切换与限制。

## 上下文与跨模型续接

任务连续性不等于聊天上下文共享。模型窗口、压缩阈值和 session 格式不同；切换模型或 Harness 时，新模型不能可靠继承旧模型的原生聊天记录。阶段完成、上下文接近限制、模型故障或切换 Harness 前，用 [task-checkpoint.py](scripts/task-checkpoint.py) 保存同一 Task ID 的检查点：

```powershell
python skills/task-model-routing/scripts/task-checkpoint.py save `
  --checkpoint .task/T-001.json `
  --spec .task/T-001.spec.json

python skills/task-model-routing/scripts/task-checkpoint.py resume `
  --checkpoint .task/T-001.json `
  --format markdown
```

检查点记录目标、范围、完成/剩余步骤、文件 SHA-256、测试证据、拒绝方案、模型交接和外部操作状态。新 Worker 恢复同一 Task ID；先核验文件漂移，并把 `started/pending/unknown` 外部操作查清，未核实前禁止重跑。上下文超限时只切到窗口严格更大的模型；没有这种候选就保存检查点并返回 `rebuildSession`，再重建 session 恢复任务。检查点保证任务连续，不保证跨模型共享无限长的原生聊天上下文。详见 [AgentTeams 与跨模型恢复](references/agentteams.md)。

Muse 验收同样分层：MCP 初始化成功、工具存在或页面显示“已连接”都不是回复成功。浏览器 Muse 必须在已有有效 CDP 的 `muse.ai` 标签上收到真实回复；没有这样的端口时报告前置条件未满足，不另开浏览器。HTTP Muse 则必须区分 `isError`、空回复、超时、审批请求和 JSON-RPC 错误，并对错误中的凭据脱敏。

必要路由说明保持简短：子任务、模型/工具、选择理由、验收结果。只有任务值得跟踪时才在目标项目保存非敏感记录，不收集全量项目与聊天日志。

