# 路由参考

## Muse 新媒体与 Teams 的统一入口

2026-12-01 起，先用 `scripts/capability-router.py --prompt ...` 判断能力方向。只有明确的
新媒体生成进入 `muse_media → mxbridge`；文本、代码、排障、教程和已有媒体分析继续走
下方 Teams 模型路由。实际派发仍需本次任务文本非敏感、范围明确且获准外发，并等待真实
媒体附件。`muse_media` 不进入模型 catalog，也不作为 `coding-team-auto` 的代码提案成员。
完整命令与真实视频验收见 `docs/muse-capability-routing.md`。

Coding Hub 插件的 `route --execute` 运行本地目录预览。需要核对实时目录时，直接运行下文的 `model-router.py --dry-run`。团队实际派发走 `team.py run`，使用当次目录和健康状态，并在任务记录中保留请求与响应的模型标识。

## 动态模型路由

先读取当次模型目录，再分配角色。固定模型表只能作为偏好顺序，不能覆盖“当前是否存在、窗口是否足够、是否支持工具和所需输入模态”。项目路由器会把实时 `/v1/models` 与本地 catalog 合并，并应用健康状态：

```powershell
# 读取实时模型列表，不发送文本探针
python skills/task-model-routing/scripts/model-router.py --dry-run

# 只检查主力角色，并对有限候选发送最小文本探针
python skills/task-model-routing/scripts/model-router.py `
  --role manager,coding_implementer,coding_reviewer `
  --probe --probe-limit 6 `
  --health-state .task/model-health.json `
  --output .task/route.json

# 完全不联网，仅查看本地候选
python skills/task-model-routing/scripts/model-router.py --offline

# 查看自定义模型、Powertools 同步状态与池拆分
python skills/task-model-routing/scripts/model-router.py custom-models status

# 将自定义渠道与宿主原生档位纳入候选预览
python skills/task-model-routing/scripts/model-router.py --dry-run --include-host-native
```

### 自定义模型与双池分流

- `custom-models.json`（位于 `CODING_HUB_STATE_DIR` 或 `~/.codex/coding-hub/`）保存手工新增渠道（OpenAI Chat / Responses、Anthropic、Gemini）、`modelMapping`（`别名=上游模型`）与 Powertools 引用；禁止持久化明文密钥，运行期仅在内存中读取环境变量 `tokenEnv` 或本机 Powertools `ai-providers.json`。
- **混合与回退规则**：路由器存在已启用的自定义 API 时，`auto` 模式会在满足角色硬条件与独立审查隔离前提下与本地模型一起混合分配任务（亦可按角色指定 `custom` / `local` / `local-gateway` / `host-native`）；路由器不存在可用自定义 API 时，自动默认分配本地模型（残余 `custom` 角色配置也会自动回退并给出告警）。
- `host-native/pro`、`host-native/flash`、`host-native/flash_lite` 标注为 `host-subagent` 传输方式，供主代理决策调用宿主内置子代理；纯 HTTP 团队执行器（`team.py` / `model-router.py execute`）不直接调用宿主内置模型。

选择顺序是：模型当前存在 → 满足上下文、文本、工具、图像输入等硬条件 → 未处于阻塞健康状态 → 首选顺序/评分。首选项消失或不符合硬条件时，输出中的 `selected`、`fallbackUsed`、`degradation` 和 `candidates` 会说明实际选择与降级原因。不要把输出当作永久配置；账户、模型名、窗口或网关路由变化后重新运行。

`--probe` 以完成的非空文本回复作为当次可用证据。探针输出上限耗尽时，保留未验证状态。实际执行收到空回复、失败终态或未完成回复时，会记录原因并按剩余预算改选候选。401 会立即阻止当前供应商的后续模型请求。执行使用 `store=False`，文本探针的结果仅覆盖当次文本链路。AgentTeams 网关的 provider 名应使用实际网关配置值。

## 当次观测

2026-11-28 对 `codex_local_access` 的只读目录读取得到 36 个模型，排除 2 个图像生成模型；当次没有发送文本探针，因此所有候选健康状态仍为 `unverified`。角色选择只以那一轮 `selected`、`fallbackUsed`、`degradation` 和 `candidates` 为准，不保存为永久映射。账户、模型名、窗口或网关路由变化后必须重新运行。

## 职责和候选

角色可搭配不同模型。下表是本机目录中的候选起点，不是性能排名、账户可用承诺或固定映射。

| 需求 | 角色 | 候选与选择条件 |
| --- | --- | --- |
| 总规划、分工与验收 | manager / team_leader | 上下文和工具足够、规划与整合实测可靠；Sol、DeepSeek Pro、Astra、Kimi Pro 等当前可用候选 |
| 跨文件实现、复杂变更或返工成本较高 | coding_implementer | 当前策略先评估 Astra，随后是 Sol、DeepSeek Pro、Kimi Pro 等合格候选。项目可按任务指定模型 |
| 跨模块定位、根因调查和大上下文 | 主代理或 coding_investigator | DeepSeek Pro、Sol、Kimi、GLM 等候选。按调用链、上下文和实际工具能力选择 |
| 难解方案、边界或高风险审查 | coding_reviewer 或主代理 | Astra、Sol 或其他本项目表现可靠的模型；按证据决定推理档，不自动最大档 |
| 小脚本、批量文本、低风险检查 | fast_worker | Flash、Mini 或 Terra 等当前可用轻量候选；仍需检查实际结果 |
| 截图理解、交互检查、视觉策划 | visual_planner | Terra 或其他当前入口可查看真实像素的模型。用浏览器核对 DOM 与交互 |
| 非敏感草案、备选方案、文本审阅 | muse_text_delegate | Muse 文本 MCP；其他文本模型也可承担 |
| 新位图、视频或音频生成 | `muse_media` 或其他真实媒体工具 | 先经统一能力入口；Muse 走已验收的 mxbridge，必须检查实际附件；名称、目录模态与同步不证明生成能力 |

例如一行确定的修复直接处理；明确验收的小脚本可交实现体；跨模块缺陷先定位证据再分配实现；网页变更结合代码检查与截图/交互验收；紧急任务 Muse 超时立即接管。均不是唯一正确路线。

## 能力证据

区分：已配置（目录）→ 本回合可选（工具枚举）→ 当前入口能调用 → 本任务验收通过。跨客户端、提供方或新版本不能沿用未经复核的结论。只验证当前工作需要的能力，避免大量探测消耗额度。

本次目录含 gpt-6.2-sol、gpt-6.2-astra、gpt-6.1-terra、gpt-6-luna、gpt-reserve、deepseek-v4.1-flash、deepseek-v4-pro，以及 Kimi、GLM、MiniMax 等；实际分配由当次路由器输出和入口可选模型取交集。具体适配器能力未逐一验证，不凭本表向模型提交资料。

## 上下文、压缩与恢复

不同模型的窗口和压缩阈值不同。切换模型必须同步使用目标模型真实的 `contextWindow` 与最大输出配置；沿用旧模型的参数会在接近上限时错误压缩，甚至让 session 无法继续。先切换到窗口足够的候选；如果仍出现 `model_context_window_exceeded`，保存检查点、创建新的原生 session，再恢复同一 Task ID。

检查点是任务连续性的权威状态，原生 session 更接近缓存。保存内容包括目标、范围、完成/剩余步骤、修改文件哈希、测试证据、拒绝方案、模型来源/目标和外部操作状态。恢复先检查项目是否存在、文件是否漂移，以及 `started/pending/unknown` 操作是否已有真实副作用；未核实前不能重跑，路由器会以退出码 5 阻止零模型请求继续。

这不等于把旧聊天全文注入新模型，也不提供跨模型无限长上下文。上下文超限时只切到窗口严格更大的候选；没有足够大的候选就保存检查点并返回 `rebuildSession`。需要完整历史时使用继承历史的主代理；需要跨模型工作时，交付经过验证的检查点与必要资料。

## Muse 独立路径

先读 D:\工作区\ChatGPT\电脑和NAS调试\muse-project-delegate\README.md。只有本次资料范围已选定、内容非敏感且明确允许发送时才委派；三个条件同时满足前不能调用。可用时通过 muse-delegate-text 的 muse_delegate_text 提交任务，使用独立 project_id/task_id，仅列本次选定文本/文件。approved_for_muse=true 是调用标记，不能代替用户授权。

HTTP 文本 MCP 与浏览器 MCP 是不同链路。浏览器入口按 `muse_new_chat_text` → `muse_chat` → HTTP `muse_delegate_text` 尝试，严格只传 `prompt`、`timeout_sec`，并识别 `isError`、空回复、`timedOut`、`needsApproval`、`error` 和 JSON-RPC 错误；错误中的凭据必须脱敏。浏览器链路只附着用户已有且带有效 CDP 的 `muse.ai` 标签，不创建浏览器、不创建第二个标签、不导航。

MuseBridge 1.7.1 当前 `/healthz` 和 `/dashboard` 可访问，但 `/readyz` 为 `ready:false`；3 个账号中 0 个可用，2 个会话失效，1 个已禁用。错误首先指向登录会话认证失效，尚未确认额度耗尽。`/healthz`、右侧显示“已连接”、MCP initialize/`tools/list` 成功和工具存在，都不是聊天成功证据。安全浏览器 MCP 已注册为 `muse-browser-safe`，但当前会话在启动时未载入该工具，需新会话生效。2026-11-28 当前没有可验证的 Muse CDP 端口，因此真实浏览器聊天未验收；最近一次真实 HTTP 请求返回 `takeover_required / delegate_error`。历史成功不代表此刻在线，单次超时也不证明永久不可用。CLI 超时 1800 秒、浏览器 MCP 600 秒、旧 HTTP MCP 120 秒，必须按实际链路解释超时。局域网为 HTTP；账号记忆隔离未验证。

muse-media-codex 仅按准确文件名同步已有媒体；本地目录隔离不等于服务端隔离。图片上传、生成、编辑、复杂工具调用需按当前入口分别验证。需要直接改文件时选已有编辑工具且获准访问目录的执行者。

## 权限和故障

主代理和子体遵守当前沙箱与项目授权；角色的只读说明是行为约束，不能冒充独立安全沙箱。不得提交凭据、Cookie、密钥或未选定的跨项目资料。保密项目只用已获准提供方；主代理也是远程模型，“自己处理”不等于资料必定留在本机。

缺工具或权限不盲换模型；认证与限流不循环重试；误解目标时补充有限证据和验收。相同输入无意义重发不能代替接管；接口、超时或质量不足时有限修正后换路由，主代理负责最终效果。

2026-11-28 核查：实时目录为 36 个模型，排除 2 个图像生成模型；当次未发送文本探针。Python 编译、40 项单元测试和 1 项 CLI 子进程故障转移测试（本地 mock）共 41 项通过，但真实上游额度、真实供应商故障切换、AgentTeams 部署和浏览器 Muse 聊天仍未完成端到端验收。更多 AgentTeams 规则见 [agentteams.md](agentteams.md)。
