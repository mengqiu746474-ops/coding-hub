# 动态路由与检查点真实验收（2026-11-28）

## 本次结果

本地 CLI 已完成“实时目录 → 真实代码回复 → 本地验证 → 冷却后选择另一模型 → 检查点恢复 → 修复后重测”。Muse 不参与。

本次只发送自编的区间合并任务及其检查点摘要，没有发送用户项目源码、凭据或聊天记录。API 使用现有配置，没有更改账户、默认模型、provider 或全局健康状态。

| 检查 | 实际证据 | 结论 |
| --- | --- | --- |
| 当前目录 | `/v1/models` 列出 36 个模型 | 目录读取通过，不证明每个模型都能响应 |
| 第一次真实请求 | `fast_worker` 选择 `deepseek-v4.1-flash`，返回 Python 实现 | 真正收到代码，非 mock 回复 |
| 独立本地验收 | 3 个测试方法、248 个子用例，初次 42 个子用例失败 | 检测到把相邻但不接触的区间错误合并的缺陷 |
| 冷却切换演练 | 只在本次隔离健康文件中注入首选模型的 429 冷却状态，TTL 600 秒 | 验证调度跳过冷却模型；不是供应商真实限流 |
| 第二次真实请求 | 自动选择 `glm-5.3-flash`；同一 Task ID，文件哈希匹配后附加检查点 | 无原生聊天历史也能恢复任务摘要 |
| 恢复核验 | 回复包含只存在检查点中的 `RCV-7284-INTERVAL`，并给出正确条件 | 证明恢复摘要进入了请求并被后续回复使用 |
| 修复 | 主代理审查后将 `start <= merged[-1][1] + 1` 改为 `start <= merged[-1][1]` | 248 个子用例全部通过 |
| 文件变化保护 | 使用旧检查点再执行时 `checkpoint_unverified`，退出码 5、attempts 0、driftCount 1 | 文件变化不会被静默接受；未向模型发起生成请求 |
| 确认文件变化 | 主代理审查该修改后保存检查点版本 2 | 文件哈希重新匹配 |
| 第三次真实请求 | GLM 请求明确发送 `max_output_tokens=256`，成功返回恢复标记 | 显式输出上限与检查点更新后的续接通过 |

“DeepSeek / GLM”指请求中的模型标识和网关返回的结果；没有独立证明网关内部实际后端的模型身份。

## 验收发现并修复的缺陷

`build_execution_request` 原先在模型没有声明 `maxOutputTokens` 时，会忽略调用方明确设置的 `--max-output-tokens`。因此前两次请求虽然 CLI 设置了限额，实际请求没有该字段。不能把它们记作已受 token 硬上限控制的请求。

修复后的规则：

- 已知模型输出上限时，取模型上限和调用方上限的较小值。
- 模型输出上限未知、调用方显式给定时，发送调用方的值；供应商仍可能拒绝不支持的参数或限制。
- 两者均未给定时继续省略，不从其他模型继承数值。
- 显式非正数上限拒绝执行。

新增回归测试覆盖未知上限模型切换后仍保留调用方限额，以及不超过已知模型上限。项目 43 项测试全部通过（含本地 mock 的 CLI 429/503/空回复故障转移）。

## 可复核的本地证据

本次原始结果保留在项目忽略目录 `.task/live-acceptance-20261128/`，没有提交机器路径、完整 API 目录和本地检查点到仓库：

- `routes.json`：本次实时路由快照。
- `implement.prompt.txt`、`implement-result.json`：第一次请求与回复。
- `solution.py`、`test_solution.py`：隔离任务最终代码及本地测试。
- `resume.prompt.txt`、`resume-result.json`：第二次真实请求，含检查点哈希核验结果。
- `drift-result.json`：旧哈希拒绝续接，零次模型生成请求。
- `checkpoint.spec.json`、`task.json`：经审查更新的本地检查点。
- `cap.prompt.txt`、`cap-result.json`：修复输出上限后的真实请求。
- `health.json`：仅用于本次演练；其中 DeepSeek 的 429 状态是人为注入，不能作为账户额度故障记录。

离线复核命令：

```powershell
python -m unittest discover -s tests -p 'test_*.py'
python -m unittest discover -s .task/live-acceptance-20261128 -p test_solution.py
python skills/task-model-routing/scripts/task-checkpoint.py resume --checkpoint .task/live-acceptance-20261128/task.json --format markdown
```

第二、三条依赖本机保留的验收目录，新克隆仓库不包含这些运行产物。

## 仍未覆盖

没有故意耗尽额度，没有制造真实供应商 429/503；本次切换验证的是本地冷却调度与真实备选模型回复。真实 HTTP 错误处理由本地 mock 回归测试提供证据。

没有进行 AgentTeams 部署、模型原生工具执行、超长输入压力测试或真实损坏 session 恢复。此处的模型执行是文本 API 生成代码，由主代理审查落盘并运行测试。检查点恢复证明任务摘要可跨请求及模型标识续接，不证明无限共享上下文，也不会接管当前 Codex 聊天的模型切换。

如需复现真实请求，沿用 README 的 `model-router.py execute` 参数并使用新的 Task ID 和隔离健康文件；不要把本次注入的限流状态复制进日常配置。
