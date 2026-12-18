# 编程综合体

按项目要求和模型实际侧重分配工作。主代理负责目标、分工、审查与交付；各模型和 Muse 保持独立调用方式。子体定义职责，模型在当前入口允许时于分配任务时选择，不设永久排名或必经模型。

## 仓库分支与安装指南（任务路由 vs 客户端汉化）

本仓库（`https://github.com/mengqiu746474-ops/coding-hub.git`）按功能拆分为两个分支，**默认克隆只会拉取 `main` 分支（不含 Antigravity 客户端汉化）**：

| 分支 | 定位 | 包含内容 | 安装 / 启动方式 |
| --- | --- | --- | --- |
| `main`（默认） | **任务路由（Coding Hub）** | 多模型路由、控制台（`127.0.0.1:8767`）、加密自定义 API 库、多线程团队运行器、多宿主插件 | `.\Start-CodingHub.ps1`（独立启动控制台）；安装插件运行 `Install-TeamSkill.ps1` |
| `prism-workbench` | **综合工作台（Anti-Claude Prism Suite）** | **Antigravity 客户端汉化**、内嵌 `Anti-Claude v3.1.20` 内核、顶栏「✦ 棱镜」扩展、八合一工作台与多账号接力 | 见下方 `prism-workbench` 安装命令 |

如需在朋友电脑上同时使用 **Antigravity 客户端汉化 + 综合工作台**，请单独拉取 `prism-workbench` 分支并执行安装：

```bash
git clone -b prism-workbench https://github.com/mengqiu746474-ops/coding-hub.git prism-workbench
cd prism-workbench
node install.mjs
```

- 安装完成后重启 Antigravity 桌面客户端即可生效（内置汉化默认开启）；
- 若将两个分支都部署在同一台机器上，在综合工作台点击「任务路由」或「嵌入工作台」时会自动检测并按需拉起 `http://127.0.0.1:8767/`。

## 可选子体

现已增加可自动触发的本地团队技能：安装 `Install-TeamSkill.ps1` 后，方案明确的本地开发任务由主代理自动拆分、启动执行并验收，用户无需逐次提醒分配模型。运行器按依赖自动校验提案、应用文件、执行检查和只读审查，失败在累计预算内自动返工一次；旧审核模式保留兼容。团队依赖宿主代理调用。见[自动团队说明](docs/automatic-team.md)和 `skills/coding-team-auto/SKILL.md`。

Coding Hub 控制台按“项目名称 → 聊天标题 → 子代理”展示模型与运行记录，并保留用户指定模型的标识。新版预览为 [127.0.0.1:8767](http://127.0.0.1:8767/)，可双击 `Open-CodingHub-Preview.url` 打开。历史记录与真实运行状态分别标明；使用方法和采集范围见[控制台说明](docs/control-center.md)。

### 强制任务路由开关（支持按收紧度分层）

Antigravity 插件支持按收紧度三档切换 **强制任务路由**（默认 **轻度强制路由** `light`），保存后下一轮对话即时生效，无需重启：

| 档位 | 值 | 行为说明 |
| --- | --- | --- |
| **关** | `off` | 不自动注入强制路由约束，也不拦截原生子代理 |
| **轻度强制路由**（默认） | `light` | 每轮开始前通过 `PreInvocation` 提示必须先调 `coding_hub_route` 并优先拆分给外接模型池；不硬拦截原生 `invoke_subagent` |
| **重度强制路由** | `strict` | 每轮注入更强约束，且通过 `PreToolUse` **硬拦截**未先走 `coding_hub_route` / `coding_hub_execute` / `team-runner.py` 的非浏览器 `invoke_subagent`（避免退回本地模型；`browser` 子代理与无外接池时自动放行） |

切换方式：
- **图形界面开关（推荐）**：打开控制台 `http://127.0.0.1:8767/` → **自定义模型** → **自定义池与本地自有池拆分策略** → 在 **「强制任务路由」** 下拉框选择 `关` / `轻度强制路由` / `重度强制路由` 并保存。
- **命令行 / MCP 开关**：调用 `coding_hub_set_split_policy` 传入 `forceRoutingMode: "off" | "light" | "strict"`，或运行 `python skills/task-model-routing/scripts/model-router.py set-split --force-routing-mode strict`。
- **临时环境变量覆盖**：设置 `CODING_HUB_FORCE_ROUTING_MODE=off|light|strict`（或 `CODING_HUB_FORCE_ROUTING=0|1`）。

控制台“审查设置”支持自动选择或手动指定最终审查模型，指定模型不可用时在请求预算内自动改选合格候选。项目任务按活跃和不活跃分组，同一项目中的不同聊天可分别显示；不活跃默认折叠，未知状态继续保留。见[审查模型设置](docs/review-settings.md)。

“Muse 浏览器”页可保存本机调试端口、选择默认浏览器或 Chrome/Edge，并按需唤醒专用登录窗口；浏览器、登录和输入框状态分别显示。它与云端文本、媒体路由分别接线。使用与恢复见[Muse 浏览器通道](docs/muse-browser.md)。

八个上游组件的完整源码、许可和固定提交保留在仓库中。组件页面提供中文用途、在综合体中的作用和基于真实 Git 差异生成的更新摘要，默认手动选择是否应用。详见[组件说明](docs/components.md)。

| 子体 | 主要任务 | 选择模型的依据 |
| --- | --- | --- |
| coding_implementer | 小功能、脚本、局部修复，也可接范围明确的完整实现 | 编辑、工具与检查可靠性；Luna、Reserve、Flash 或其他已验证编码模型 |
| coding_investigator | 跨模块定位、复杂实现前的证据与方案 | 调用链追踪、上下文与推理实测；Sol、DeepSeek、Kimi、GLM 等可用模型 |
| coding_reviewer | 独立检查回归、边界条件和测试缺口 | 按变更风险选择能核验的模型；复杂问题可考虑 Astra/Sol 或其他已验证模型 |
| visual_planner | 界面方案、参考图分析、截图验收 | 截图验收需实际查看像素，交互检查需浏览器工具；Terra 或其他已验证视觉模型 等只作候选 |
| muse_text_delegate | 将选定的非敏感文本交给 Muse 起草或审阅 | 实际调用 Muse MCP；不是把宿主模型设置为 Muse 或授予原生文件执行能力 |

这些是起点建议，第三方模型的工具、模态和项目表现需实测，不能凭名字或目录里的 image 标记下结论。luna_coder 和 Start-LunaCoding.ps1 保留为明确选择 Luna 时的兼容入口，不是默认路由。

## 工作流程

明确目标和验收 → 检查当前模型、工具及资料边界 → 选择直接完成或合适子体 → 实施 → 审查与必要测试 → 交付。一个任务可以只用一个模型，也可以分阶段调整；不为凑齐子体而拆任务。失败后依据原因调整模型、输入或执行方式，避免反复调用。

完整路由位于 [技能源文件](skills/task-model-routing/SKILL.md)、[路由参考](skills/task-model-routing/references/routing.md) 和 [AgentTeams 恢复参考](skills/task-model-routing/references/agentteams.md)。本次核对 Codex 数据目录为 D:\用户数据\Codex\.codex。全局 AGENTS.md 引导各项目读取技能，角色在其 agents/，源文件在本项目 config/agents/。目标项目规则和用户当前选择优先。已打开会话可能需重新开启以发现新增角色。

## 动态模型路由与跨会话恢复

2026-11-30 新增 [v1.2.9 相关升级](docs/agentteams-v129-upgrade.md)：依赖产物版本交接、保留历史与预算的 `rework`、随机标记真实 `health` 探针、按成员/模型记录供应商 token 的 `report`。空回复和返工消耗也会计入；未知请求和缺失用量不伪装为成功或零。自动技能继续负责调度，无需用户逐项指挥。

2026-11-28 补充真实验收：DeepSeek Flash 生成代码后，由本地测试发现缺陷；在隔离健康文件模拟首选模型冷却后，路由器选择 GLM Flash，从同一 Task ID 检查点续接并给出修复。修复后 248 个子用例通过，旧文件哈希也成功阻止继续请求。另修复了模型未声明输出上限时忽略调用方显式 token 限额的问题；项目现有 43 项测试通过。此处限流是演练注入，模型回复是真实 API 调用。范围和证据见[真实验收记录](docs/live-routing-acceptance-20261128.md)。

模型名称和账户可用性会变化，因此角色分配不写死模型。路由器实时读取 `/v1/models`，与本地 catalog 合并，并以上下文、文本、工具、视觉模态和健康状态为硬条件；首选模型消失后自动换下一个满足条件的候选。单模型 400/403/404/408/429/5xx 或空响应进入冷却并换候选；网络超时只对当前模型重试一次；HTTP 401 则停止换模型并先修 provider 认证。

```powershell
# 只查看当前路由，不发探针
python skills\task-model-routing\scripts\model-router.py --dry-run

# 验证少量候选的最小文本响应
python skills\task-model-routing\scripts\model-router.py `
  --role manager,coding_implementer,coding_reviewer `
  --probe --probe-limit 6 `
  --health-state .task\model-health.json `
  --output .task\route.json

# 完全不联网，只查看本地候选
python skills\task-model-routing\scripts\model-router.py --offline
```

2026-11-28 的只读实时目录读取到 36 个模型，其中 2 个图像生成模型不进入文本候选；当次没有发送文本探针，候选健康状态均为 `unverified`。实际角色映射以那次 `--dry-run` 的 `selected`、`fallbackUsed`、`degradation` 和 `candidates` 为准，不把某一天的命中写成永久配置。模型“列出”、最小文本探针成功和工具/代码/长上下文/视觉质量通过是四种不同证据。

模型窗口不同，无法让所有模型真正共享无限长的原生聊天上下文。可靠做法是在阶段完成、接近窗口、模型故障或切换 Harness 前保存同一 Task ID 的检查点，再由新模型核验文件哈希和外部操作后继续：

```powershell
python skills\task-model-routing\scripts\task-checkpoint.py save `
  --checkpoint .task\T-001.json `
  --spec .task\T-001.spec.json

python skills\task-model-routing\scripts\task-checkpoint.py resume `
  --checkpoint .task\T-001.json `
  --format markdown
```

任务连续性来自检查点和文件证据，不是把旧 session 强行迁移给新模型，也不等于跨模型真正无限长的共享聊天上下文。遇到上下文超限时，路由器只切到窗口严格更大的候选；没有这种候选就保存检查点并返回 `rebuildSession`。AgentTeams 必须同步目标模型真实的 `contextWindow` 和输出配置；其 `spec.modelProvider` 填 Higress/APIG 网关 provider 名，不能直接填 Codex 的 `codex_local_access`。详见 [AgentTeams 与跨模型恢复](skills/task-model-routing/references/agentteams.md)。

Codex 主聊天可使用[提前压缩工具](docs/codex-context-guard.md)设置保守阈值并保存回退备份。它与团队检查点分工不同，不接管宿主会话，也不提供无限聊天上下文。

现成替代方案见 [2026-11-30 上下文项目核查](docs/context-solutions-research-20261130.md)：比较 context-mode、OpenViking、Letta Code、Mem0 和 LangGraph 的接入能力、当前问题与验收边界。

本机已安装 context-mode 2.2.4，并通过本地检索、原生 Codex Hook 与 DeepSeek 实际工具调用验收；当前桌面聊天也已实测加载、检索、PowerShell 和 Git Bash 执行，最终自检 12 项全通过。详见 [安装、用量与回退记录](docs/context-mode-install-20261130.md)。

## 统一能力与 Muse 媒体路由

2026-12-01 新增 `capability-router.py`：明确要求生成新视频、图片或音频时，选择独立
`muse_media` 角色并通过 `mxbridge` 派发；代码、排障、文本及已有媒体分析继续走现有
Teams 动态模型路由。Muse 不是 `/v1/models` 中的模型，也不加入代码团队的模型提案流程。

```powershell
# 只判断能力路由，不创建 Muse 任务
python skills\task-model-routing\scripts\capability-router.py `
  --prompt '生成一个3秒蓝底白圆的MP4视频' --task-id 'video-demo'

# 已确认本次任务文本非敏感且允许发送后，实际派发并等待附件
python skills\task-model-routing\scripts\capability-router.py `
  --prompt '生成一个3秒蓝底白圆的MP4视频' --task-id 'video-demo' `
  --dispatch-muse --non-sensitive --approved-for-muse
```

结果不明的等待请求会保留已创建的任务 ID，用 `--resume-task task_xxx` 续查，不能重新
创建。完整参数、混合任务拆分和验收记录见 [Muse 能力路由说明](docs/muse-capability-routing.md)。
真实验收任务 `task_b18c200d3bc9` 已从该统一入口生成并回传 2 秒 H.264 MP4 和 JPG 封面。

## Muse 委派与在线排障

Muse 是独立外部文本入口。只有同时满足“本次选定的资料范围、内容非敏感、明确允许发送”三个条件时才可委派；用户只说“可以用 Muse”不构成发送其他项目资料的许可。Muse 的 HTTP 文本 MCP 与已打开浏览器的 MCP 是不同链路，不能用一条链路成功推断另一条可用。

浏览器入口只附着用户已经打开且带有效 CDP 的 `muse.ai` 标签，不创建新浏览器、不创建第二个标签、不导航、不重启。当前桥接工具按 `muse_new_chat_text` → `muse_chat` → HTTP `muse_delegate_text` 的优先级尝试；浏览器参数只允许本次 `prompt` 和 `timeout_sec`。管理台 `/healthz` 200、页面显示“已连接”、MCP 握手成功或工具列出成功，都不等于 Muse 真正回复；必须以收到一条真实回复作为聊天验收证据。

截至 2026-11-28，40 项单元测试和 1 项 CLI 子进程故障转移测试（本地 mock 验证 429、503、空回复后实际切换）共 41 项通过。测试覆盖 JSON-RPC 握手顺序、浏览器工具优先级、HTTP 文本 MCP 成功路径、严格参数、错误/空回复/超时/审批、凭据脱敏和异常关闭。真实上游额度、真实供应商限流切换、AgentTeams 部署和已有浏览器的 Muse 聊天仍未完成端到端验收。

MuseBridge 1.7.1 的 `/healthz` 和 `/dashboard` 可访问，但 `/readyz` 为 `ready:false`；当前 3 个账号中 0 个可用，2 个账号的 Muse 会话已失效，1 个账号已禁用。现有在线错误首先指向登录会话认证失效，尚不能归因于额度耗尽。安全浏览器 MCP 已注册为 `muse-browser-safe`，但需新会话才能载入；普通 Chrome 当前没有可附着的 CDP 端口，因此仍没有已打开的 `muse.ai` CDP 标签可用。此时应报告“前置条件未满足”，不能新开浏览器或第二个标签。超时要按层区分：CLI 1800 秒、浏览器 MCP 600 秒、旧 HTTP MCP 120 秒。

## 启动本地项目

```powershell
.\Start-ProjectTask.ps1 -ProjectPath 'D:\工作区\某项目'
.\Start-ProjectTask.ps1 -ProjectPath 'D:\工作区\某项目' -Model 'gpt-6-luna' -Prompt '修复指定脚本并验证'
.\Start-ProjectTask.ps1 -ProjectPath 'D:\工作区\某项目' -Preview
```

省略 Model 和 ReasoningEffort 时沿用目标项目和用户配置。脚本负责打开会话，子体与模型由具体任务的路由决定；技能文本不会自动切换当前聊天的模型。

## 能力记录（2026-11-21）

本机目录列出 OpenAI、DeepSeek、Kimi、GLM、MiniMax 等模型；列出不代表当前会话或上游全部可用。本次 Luna 已编写并验证通用启动脚本，GPT-6.2 Sol 已完成路由规则的独立只读审查；其他模型未逐一跑项目测试。Muse 文本接口存在，本次非敏感流程审阅 45 秒超时，已接管。Muse 图片生成、图片输入、复杂工具调用和账号级记忆隔离继续视为未验证。同步已有媒体不证明能生成媒体。

格式参照 [Codex 子代理文档](https://learn.chatgpt.com/docs/agent-configuration/subagents)。修改前的文件保存在 backups/；用户级主模型、凭据与提供方配置保持原有设置。



[2026-11-21 模型库核查与验证记录](audit/model-library-audit.md)：当前有效目录35项（33显示）；Gemini已不在当前目录。DeepSeek Flash、GLM 5.3、Kimi k3-1、MiniMax m3 均已通过本回合子代理shell读取测试；不代表代码、长上下文或视觉质量已验证。
