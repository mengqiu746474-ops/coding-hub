# AgentTeams 与跨模型恢复

2026-11-30 后续：已核对 [v1.2.9](https://github.com/agentscope-ai/AgentTeams/releases/tag/v1.2.9)，发布提交 `cc02c2a1d5da436ef2c4266b51b7a8fc19fa046d`。将其状态推进、返工回执、真实健康与 Trace 用量的相关做法用于本地 coding-hub；不是部署整个 AgentTeams 或直接合并上游代码。实际范围与验收见 [升级记录](../../../docs/agentteams-v129-upgrade.md)。下文保留原始核查版本，供历史复核。

## 核查范围

本文依据只读查看的 [`agentscope-ai/AgentTeams`](https://github.com/agentscope-ai/AgentTeams) 上游文档，核查时 `main` 为提交 [`92d2adcf79756e734d44724f142107613f1246be`](https://github.com/agentscope-ai/AgentTeams/tree/92d2adcf79756e734d44724f142107613f1246be)，并由 `git ls-remote` 复核远端提交一致。没有部署 AgentTeams，也没有修改其源码。

上游是持续变化的项目。部署前应固定提交或版本并重新阅读对应文档；不能把本次只读核查当成已经完成真实模型、工具、Docker 或业务验收。

## 两个问题的结论

### 模型会换

角色策略保存“偏好顺序”，不保存“必须存在的模型”。每次分配先读取当前 `/v1/models`，然后按以下顺序筛选：

1. 模型当前存在；图像生成模型不进入文本/编程角色。
2. 上下文、文本、工具和所需输入模态满足角色硬条件。
3. 模型/provider 健康状态不阻塞。
4. 在剩余候选中按显式偏好和评分选择。
5. 首选不可用时选择下一候选，并记录降级原因。

单模型 400、403、404、408、429 或 5xx 只冷却该模型。HTTP 401 表示 provider 认证失败，必须停止换模型并先修认证，否则会把同一个认证错误一地重试。

### 上下文会超

不能让所有模型真正共享无限长的原生聊天上下文。可靠目标是“任务连续”，而不是“聊天记录无缝共享”。

1. 能切换时，先选择窗口足够且配置正确的模型。
2. 接近窗口或必须换 Harness 时，先保存任务检查点。
3. 新模型恢复同一 Task ID，核验文件哈希和外部操作，再从剩余步骤继续。
4. 原生 session 只当缓存；失效时创建新 session，由检查点重建任务状态。

## 上游证据

- [模型切换 FAQ](https://github.com/agentscope-ai/AgentTeams/blob/92d2adcf79756e734d44724f142107613f1246be/docs/zh-cn/usage/troubleshooting/faq.md#L560-L570) 明确说明：切换窗口不同的模型时必须同步 `contextWindow` 和 `maxTokens`；配置不一致会让 OpenClaw 在接近上限时不知道何时压缩，可能导致 session 无法使用。出现 `model_context_window_exceeded` 时，先开新会话或换更大窗口模型，并确认配置符合供应商真实限制。
- [Runtime recovery 合同](https://github.com/agentscope-ai/AgentTeams/blob/92d2adcf79756e734d44724f142107613f1246be/docs/development/runtime-recovery-1631.md#L76-L113) 把 Task ID、checkpoint、execution generation 和操作证据作为恢复状态；started/unknown 操作必须核实，不能直接重跑。新原生 session 可以依据检查点重建。
- [OpenCode Harness](https://github.com/agentscope-ai/AgentTeams/blob/92d2adcf79756e734d44724f142107613f1246be/docs/development/opencode-harness.md#L17-L22) 写明 native sessions 是可选缓存，切换 Harness 时不进行原生 session 转换。

这些上游事实共同说明：稳定续接应依赖 Task/checkpoint，而不是假设旧模型 session 能迁移到每个新模型。

## 和本项目脚本配合

项目路由器：

```powershell
python skills/task-model-routing/scripts/model-router.py `
  --dry-run `
  --agentteams-provider '<Higress/APIG provider 名>' `
  --health-state .task/model-health.json `
  --output .task/agentteams-route.json
```

需要验证少量候选的实际文本响应时使用 `--probe`。探针成功仍不等于工具、代码、长上下文或视觉能力通过。

AgentTeams 中的 `spec.modelProvider` 应填写 Higress/APIG 配置的 provider 名，例如实际网关设置的 `codex-local`。Codex 本机配置中的 `codex_local_access` 是客户端内部名，不能直接照搬到 AgentTeams spec。路由器输出中的运行时 provider 是 `agentteams-gateway`。

切换成员模型时，以下值必须来自目标模型或网关当前真值，不能沿用原模型：

- 模型名。
- `contextWindow`。
- 最大输出 token（按 AgentTeams 当前字段填写）。
- provider 名和认证状态。
- 工具与输入模态能力。

建议把当前路由结果保存到项目的 `.task/`，但不写入 token、Cookie、授权头或未脱敏配置。

## 检查点流程

检查点 spec 示例：

```json
{
  "taskId": "T-001",
  "project": "C:\\path\\to\\project",
  "goal": "完成用户指定功能",
  "handoffSummary": "当前实现位置、关键决定和新 Worker 必须先看的证据",
  "constraints": ["保留现有未提交修改"],
  "completedSteps": ["已完成步骤及证据"],
  "remainingSteps": ["仍需执行的步骤"],
  "modifiedFiles": ["src/example.py"],
  "tests": [
    {
      "command": "python -m unittest",
      "result": "passed",
      "evidence": "关键输出摘要"
    }
  ],
  "unresolved": [],
  "rejectedApproaches": [],
  "operations": [
    {
      "id": "external-write-1",
      "state": "pending",
      "description": "可能产生外部副作用的操作"
    }
  ],
  "sourceWorker": {
    "provider": "old-provider",
    "model": "old-model"
  },
  "targetWorker": {
    "provider": "agentteams-gateway",
    "model": "new-model"
  }
}
```

保存与恢复：

```powershell
python skills/task-model-routing/scripts/task-checkpoint.py save `
  --checkpoint .task/T-001.json `
  --spec .task/T-001.spec.json

python skills/task-model-routing/scripts/task-checkpoint.py resume `
  --checkpoint .task/T-001.json `
  --format markdown
```

外部操作建议在开始前登记为 `started`，核实结果后再登记为 `verified` 并附 `--evidence`：

```powershell
python skills/task-model-routing/scripts/task-checkpoint.py operation `
  --checkpoint .task/T-001.json `
  --id external-write-1 `
  --state started

python skills/task-model-routing/scripts/task-checkpoint.py operation `
  --checkpoint .task/T-001.json `
  --id external-write-1 `
  --state verified `
  --evidence "已从目标系统读回并确认一次"
```

## 故障处理表

| 现象 | 处理 |
| --- | --- |
| 首选模型从目录消失 | 路由器换下一满足硬条件的候选；记录降级，不沿用旧配置 |
| 单模型 429/5xx | 冷却该模型并换候选；尊重 `Retry-After`，不无限重试 |
| HTTP 401 | 停止模型切换，检查/轮换 provider 凭据 |
| 模型窗口更小 | 选更大窗口或压缩检查点；同步 `contextWindow`/输出上限 |
| `model_context_window_exceeded` | 先切大窗口；仍失败就保存检查点、新 session、恢复同一 Task |
| session 损坏或 Harness 改变 | 把原 session 视为缓存；用 Task ID + checkpoint 重建 |
| 外部操作已经开始但结果未知 | 进入待核实状态；先查目标系统，禁止重复提交 |
| 文件在检查点后变化 | 先确认变化来源并保留用户修改，不能直接覆盖 |

## 验收边界

- 实时目录、最小文本探针、AgentTeams 文档和脚本单测是不同层级的证据。
- 模型角色是运行期选择，不保存为永久映射；模型目录、额度或网关变化后重新运行路由器。
- 检查点保证同一 Task ID 的任务连续性，不是跨模型真正无限长的共享聊天上下文。上下文超限时路由器只切到窗口严格更大的模型；没有这种候选就保存检查点并 `rebuildSession`。
- 外部操作处于 `started`、`pending` 或 `unknown` 时，路由器在核实前以退出码 5 阻止继续，不能重复提交可能已有副作用的操作。
- 没有在真实 AgentTeams 部署中完成模型切换、长上下文压缩、Task 跨 Harness 续接和业务副作用核验。
- 即使 AgentTeams 未来支持更多原生 session 复用，也仍需遵守 provider 认证、模型真实窗口和 Task checkpoint 合同。
- 截至 2026-11-28，Python 编译、40 项单元测试和 1 项 CLI 子进程故障转移测试（本地 mock 的 429、503、空回复切换）共 41 项通过；这不等于真实上游、实际额度切换、AgentTeams 部署或浏览器 Muse 聊天通过。
