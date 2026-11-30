# AgentTeams v1.2.9 相关升级合同

这是 coding-hub 的本地功能升级，不是 AgentTeams 服务端升级或源码合并。参考 https://github.com/agentscope-ai/AgentTeams/releases/tag/v1.2.9 的状态推进、返工回执、真实健康探测和用量观测。Muse 不参与。主代理负责集成三个纯 Python 扩展，不更改认证配置。

## 成员 usage：team_usage.py

实现 `usage_report(state)`，返回 `{"rows": [...], "totals": {...}}`。

- 遍历 state.tasks，记录每个成员当前 attempts 和 history 中所有旧轮次的 attempts；再遍历 state.probes（每项含 id、role、attempts）。不能修改输入。
- 每次尝试输出一行：member、role、phase（task/health）、round、model、responseModel、outcome、durationMs，以及 usage 里的 inputTokens、outputTokens、totalTokens。缺失值为 None，不伪装为 0。role 优先 record.role，其次 attempt.role，最后 unknown。
- totals：attempts、reportedUsageAttempts（输入和输出都为非负整数的行数）、missingUsageAttempts（其他行数）、inputTokens/outputTokens/totalTokens（各自已知非负整数字段之和）、complete（没有 missingUsageAttempts 且所有行都有合法 totalTokens）。布尔值不是合法计数。缓存与 reasoning 已包含在供应商用量中，不重复累加。
- 这里只统计给定状态，不把当前聊天宿主或其他客户端调用凭空补入；可用 totals=0 但 complete=false/缺失计数明确边界。无行时 complete=true。
- 不读写文件、不网络、不额外导入项目模块。标准库可以使用。

## 成员 lifecycle：team_lifecycle.py

实现 `prepare_rework(state, tasks, task_id, reason, max_reworks=1)`，返回深拷贝，不修改输入。

- tasks 是通过计划校验后的 {id: task} 映射，task 含 kind、role、dependsOn、ownedFiles。task_id 必须存在且是 implement。reason 必须为非空字符串且 <=4000 字符；max_reworks 为整数 0..5。
- 只允许目标状态 failed、awaiting_review 或 succeeded；succeeded 只能在有依赖它的后代 review 为 rejected 时返工。拒绝达到 max_reworks 的目标。
- 计算目标及全部依赖它的后代。若任何任务在 running/applying/checking，或后代在 approved/awaiting_review，拒绝返工，不能绕过未知副作用或另一个提案审核。
- 对目标及后代：把当前记录（去掉 history 字段）深拷贝追加到 history；重置为 pending，attempts=[]，round=旧 round+1，role/kind 来自 tasks，reworkReason=reason。保留 history，不保留 approval、proposalManifest、proposalSha256、checks、result、error 等旧轮次字段。目标 reworkCount +=1，其余保留自己的 reworkCount。
- 保留 state.requestsUsed、files、baseline、settings 等，不能重置预算或改动文件哈希。成功且不依赖目标的任务保持不变。返回状态 status=pending，移除 preflightError。
- 集成层在项目锁内核验文件后才调用；每轮使用新的暂存/检查点路径，按现有审核门写入。回传 reworkReason 与被拒版本的 proposalSha256/文件哈希给模型（由主代理集成）。测试失败不无限循环；主代理用 rework CLI 自动处理一次，不要求用户逐项指挥。

## 成员 health：team_health.py

实现 `run_health_probe(invoke, *, role, project, task_id, budget, timeout, token_cap=128)`。

- 这是通过现有 RouterInvoker 的真实文本请求，不看进程存活或模型目录就宣称健康。invoke 调用签名为 `(task, prompt, project, task_id, budget, timeout, token_cap)`。
- budget 为整数1..3，token_cap 为整数16..1024，timeout 为正数。role/task_id 非空字符串。不符合条件抛 ValueError，且不调用 invoke。
- 创建仅用于探针的 task：id=health、role=传入、kind=review、inputFiles=[]、ownedFiles=[]、dependsOn=[]、goal=短探针。生成不可预测标记（uuid 标准库），prompt 要求原样只回复该标记。
- 只调用 invoke 一次；允许 RouterInvoker 内部在传入 budget 范围进行有限回退。不执行模型生成的命令或代码。
- 返回 role、healthy、attempts、status。healthy 只在 reply.status=succeeded 且 reply.text.strip() 完全等于标记时为 true；否则 false。attempts 必须是数组、长度不超过 budget、每项是 dict；成功返回却没有 attempts 或结构损坏须 ValueError。返回的 attempts 必须深拷贝以供用量统计；不要返回探针文本、prompt 或配置。不吞掉 invoke 抛出的异常，未知请求交给集成层处理。

各成员仅实现分配模块，不写命令行入口或改主路由器，不修改独立测试。输出完整文件提案，主代理审核后应用。不要增加外部依赖。
