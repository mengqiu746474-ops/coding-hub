# AgentTeams v1.2.9 相关功能升级（2026-11-30）

上游依据：[AgentTeams v1.2.9 发布说明](https://github.com/agentscope-ai/AgentTeams/releases/tag/v1.2.9)，发布提交 `cc02c2a1d5da436ef2c4266b51b7a8fc19fa046d`。本次在 coding-hub 本地团队上实现相关机制，没有部署或复制整套 AgentTeams 服务端。

## 新功能

- **版本化任务交接**：后续成员得到已验收依赖的摘要、轮次和产物 SHA-256，不只接收“完成”文字。
- **可核对的返工**：主代理通过 `rework` 退回失败或被拒的实现，保留旧提案、测试、批准和请求用量；只重置目标与后代，独立成功任务不重复执行，预算不清零。新轮次重新审核，不能复用旧批准。
- **真实健康探测**：通过 `health` 发出随机标记请求并核对实际回复。它证明当次文本链路，不证明代码、工具或视觉能力。未知回执保留 `pendingProbe`，阻止重放。
- **按成员统计用量**：每次模型尝试记录角色、请求模型、回复模型标识、耗时，以及网关 `usage` 的输入、输出、总 token。失败、空回复、返工和探针都纳入。供应商没有返回的值保持缺失，不补成 0。
- **报表导出**：`report` 输出 JSON 或 Markdown；拒绝覆盖状态文件和运行目录，覆盖既有普通报表须明确指定 `--overwrite`。

入口仍是自动技能 `coding-team-auto`。用户明确需求与方案后，主代理自动执行；提案审核、普通返工和报表导出不需要用户逐项操作。没有新增后台服务、发布权限或 Muse 路由。

## 主代理常用命令

```powershell
python skills/task-model-routing/scripts/team-runner.py rework --plan <plan> --state <state> --task <implement-member> --reason <concrete-failure>
python skills/task-model-routing/scripts/team-runner.py resume --plan <plan> --state <state>
python skills/task-model-routing/scripts/team-runner.py health --plan <plan> --state <state> --role fast_worker
python skills/task-model-routing/scripts/team-runner.py report --state <state> --format markdown
python skills/task-model-routing/scripts/team-runner.py report --state <state> --format json --output <new-report-outside-runtime>
```

默认每个实现成员最多返工一次。达到该限额后由主代理审查并接管或明确调整方案，不继续让模型无限重写。结果未知或文件漂移必须先核实，不能使用返工命令绕过。

旧原生 session 没有被强制迁移；任务状态、文件和回执继续是恢复依据。内部轮次以成员 ID 中不允许的点号分隔，避免成员 `build-r1` 与 `build` 第一轮返工的目录碰撞。健康探针也有独立检查点命名空间。

## 本次实战

用已安装技能启动三个实现成员：用量报表、生命周期返工、健康探测，主代理提供独立测试并负责集成；GPT 审查角色独立核验扩展和集成。实现成员实际通过动态路由调用 API，不是预填模型名后的 mock 成功。

初稿确实出现过缺陷：测试发现遗漏全队活动状态检查和空成功回执验证，触发真实返工；后续模型审查又发现历史角色归属、未知回执、路径命名、统计来源和报表防覆盖等边界。失败与拒收状态均保留，主代理接管小修正后通过回归测试；没有把原失败状态改写成成功。

小型随机标记健康请求与离线回归分开统计。审查结果中的 `approved` 表示业务验收；用量行的 `outcome=succeeded` 只表示 API 返回可提取文本，不代表代码已通过验收。

机器本地的计划、完整状态、提案和测试回执保留在 `.task/upgrade-v129-*`，不提交本机路径、完整聊天或认证信息。可分享的用量汇总和最终验收结论单独保存，不包含原始提示词或账号信息。

最终验收：91 项离线回归通过；实际独立回归审查批准，随机标记真实健康探针成功。10 次团队 API 尝试共 52,284 tokens（输入 41,346，输出 10,938），包含空正文、返工和审查请求。逐成员和逐模型的数字及失败状态解释见 [本次实报](upgrade-v129-20261130-usage.md) 和 [JSON账本](../reports/upgrade-v129-20261130-usage.json)。宿主聊天用量未覆盖。

审查后额外添加两项纯离线测试时，旧状态的文件基线按预期拒绝续接，退出码 2、前后请求数都为 2；没有把旧审查收据偷偷重新签成当前测试版本。当前生产模块与该审查版本相同，增补测试已由主代理审查并运行。

## 统计边界

API 用量以网关返回的 `usage` 为准，不是价格估算或官方扣费发票。缓存与 reasoning 是供应商计数中的子集，不再次累加。缺失的总 token 可在原始尝试中保留单独的 `derivedTotalTokens` 算术值，但不冒充供应商总数，导出的供应商总数字段仍为 null。

本机工具无法查询当前聊天主代理的精确模型路由和 token，也不统计本次范围以外的其他客户端请求；报表中明确标为未覆盖。模型请求/回复标识不能鉴定网关内部的真实模型身份。
