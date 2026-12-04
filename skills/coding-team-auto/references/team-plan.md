# 团队任务格式

主代理将已明确的用户方案写为 UTF-8 JSON；用户无需手写配置。项目必须为现有绝对目录，文件列表使用项目相对路径。第一版只支持创建或整体更新文本文件，不支持删除。

## 按最小完整改动规划

规划和委派采用 Ponytail 的核心取舍：先确认受影响的调用者、测试、配置和现有可复用实现，再确定完整修改范围。按实际独立职责拆任务，避免为了团队形式增加成员、预留功能、依赖或抽象；原生子代理也应收到这些要求。正确性、安全、必要验证和用户要求优先于代码行数。

API 成员只会收到计划明确选择的文件和依赖结果，没有仓库搜索或执行测试的工具。主代理应提供所需调用链和测试上下文，把必要改动列入 ownedFiles，把相称的检查列入 checks；缺少上下文或权限时由成员在 summary/findings 中报告，再由主代理核实、补充计划。成员不能自行扩展文件范围、改检查命令或声称已经运行测试。

执行器按任务类型注入实现或只读审查规则，首次请求和返工共用同一入口。规则不增加响应字段：实现仍返回 summary/files；审查仍返回 approved/findings，按正确性、安全、已知负载、测试、性能和必要性给出有证据的发现。来源与许可见仓库 THIRD_PARTY_NOTICES.md。

```json
{
  "schemaVersion": 1,
  "project": "D:\\工作区\\coding-hub-team-demo",
  "taskId": "interval-demo",
  "goal": "实现并验收闭区间合并函数",
  "tasks": [
    {
      "id": "implement",
      "kind": "implement",
      "role": "fast_worker",
      "goal": "依照 requirements.md 实现 intervals.py，保留 tests 中的独立测试。",
      "dependsOn": [],
      "inputFiles": ["requirements.md"],
      "ownedFiles": ["intervals.py"],
      "checks": [["python", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"]]
    },
    {
      "id": "review",
      "kind": "review",
      "role": "coding_reviewer",
      "goal": "核对实现与需求，重点检查布尔值、输入不变性和相邻但不接触的区间。返回 approved 和 findings。",
      "dependsOn": ["implement"],
      "inputFiles": ["requirements.md", "intervals.py", "tests/test_intervals.py"],
      "ownedFiles": [],
      "checks": []
    }
  ]
}
```

代码角色返回 `{"summary":"...","files":[{"path":"intervals.py","content":"..."}]}`；审查角色返回 `{"approved":true,"findings":[]}`。新计划默认自动校验响应、提案、路径与文件基线，记录绑定摘要的收据后应用并运行检查，再执行依赖的只读审查；检查失败或审查拒绝时，在累计预算内自动返工一次。主代理回读实际结果后交付。`--manual-review` 及旧暂停状态只作兼容：`awaiting_review` 由主代理审查 `proposalManifest` 后自行 `approve`、`resume`，不要求用户逐项确认。自动校验不等于源码已经获得独立语义审查。

若全局 `review-settings.json` 或计划 `reviewSettings.council` 启用了多模型议会复审开关（默认关闭），在本地 `checks` 已通过但被只读审查员否决后（按 `trigger` 开关决定立即或返工 1 次后），执行器会按 `selectionMode` / `seatCount` / `seats` 与实时健康状态预选议员团只读投票，并在 `maxRequests` 共享预算内支持宕机替补、恢复回切与无替补时的临时削减席位；按 `passRule`（`majority` / `unanimous`）决定放行，或汇总全部具体修改建议带入返工与最终状态。

`checks` 是 argv 数组，不是 shell 字符串。检查在目标项目目录执行，代码本身不是沙箱隔离。超时只能确认直接子进程的结果，不能保证测试产生的所有后台进程已退出；涉及后台服务时先核实后续接。`allowCheckOutput` 默认为 false，不把本地检查输出发送给模型。既有的 `ownedFiles` 也应列入 `inputFiles`，让模型看到完整上下文；新文件的父目录须先创建。

子任务可选字段 `pool`（支持 `auto` / `custom` / `local` / `local-gateway`，默认为 `auto`；禁止在纯 HTTP 的 `team.py` 计划中填写 `host-native`）。当路由器存在可用自定义 API 且任务为 `auto` 时，执行器会自动在自定义渠道与本地模型之间混合分配各子任务；若不存在可用自定义 API，则自动默认分配本地模型。

状态默认保存在 `<project>/.task/<taskId>/team.json`。模型调用、文件提案、备份和测试证据保存在状态旁的运行目录中；这些是机器本地数据，不应盲目提交或外发。部署、发布、生产写入等不放入普通代码检查命令。

当一次调用的请求预算不足以完成全部任务时，先查看状态，按执行器支持的累计预算参数续接；不重跑已成功且哈希匹配的任务。运行中断和未知副作用不能靠增大预算绕过。

## 返工、健康与用量

`rework --plan <plan> --state <state> --task <实现成员> --reason <失败原因>` 保留旧轮次的提案、检查和请求账单，默认每个目标只返工一次。目标及其后代回到 pending；独立成功任务不动，累计请求数不清零。新轮次重新生成、审核、应用、测试，旧批准不复用。实现已成功时，只有后代 review 拒绝才允许返工；待审核提案可以由主代理基于具体缺陷退回。未知运行或文件漂移拒绝操作。

`health --plan <plan> --state <state> [--role fast_worker]` 在剩余预算内最多两次尝试，通过真实模型回复随机标记判断可用。结果与每次尝试的 token 进入 state.probes；仅证明当次文本链路，不证明编码、工具、长上下文或视觉能力。探针结果未知时保留 pendingProbe 并阻止后续请求，不能重发冒充结果已知。

`report --state <state> --format json|markdown [--output <path>]` 导出成员、角色、阶段、轮次、请求模型、回复模型标识、耗时及供应商输入/输出/总 token。失败和返工都计入；无 usage 的请求计数不伪装为 0。报表只覆盖该状态文件，宿主聊天及其他工具调用用量不可凭空汇入。缓存和 reasoning 是供应商计数的子集，不再重复加到总数中。
