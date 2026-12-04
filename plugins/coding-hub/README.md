# Coding Hub 插件

把「自动团队 + 模型路由 + Muse + 原生 Codex 子代理」接入同一个本地运行控制台，实时显示正在工作的子代理、所用模型和对应项目，避免多套入口分开维护。

## 组成

- 运行时与遥测：`skills/task-model-routing/scripts/team_runtime.py`（共享 SQLite，不存 prompt / 凭据 / 文件内容）。
- 接线：`model-router.py`、`team-runner.py`、`capability-router.py` 通过 `hub_observer.py` 在真实请求期间登记活动。
- 控制台：`skills/task-model-routing/scripts/control_center.py` + `control-center/`（本机 loopback，默认 `127.0.0.1:8766`）。
- 统一入口：`plugins/coding-hub/scripts/coding_hub.py`，只负责发现并使用仓库核心运行时。
- 原生子代理：本插件 `hooks/` 下的 `SubagentStart` / `SubagentStop` / `PreModelRequest` / `PostModelRequest`。
- 本地技能：`skills/` 下的七个工作流技能。
- 角色模板：`templates/agents/` 下六个无模型绑定的 TOML 模板。
- 上游快照：仓库 `components/upstreams/` 下的八棵固定提交源码树。

插件依赖编程综合体仓库中的团队入口、团队执行器、模型路由、组件更新和控制台运行时。它不复制 `team_runtime.py`、`team-runner.py` 或 `model-router.py`，也不提供独立执行器；核心仓库仍是安装后运行这些入口的必要依赖。

## 统一 CLI

`scripts/coding_hub.py` 提供 `doctor`、`team`、`route`、`console`、`register`、`components`、`check`、`hooks`、`observe` 九个动作。根目录按 `--root`、`CODING_HUB_ROOT`、`CODEX_HOME/skills/coding-team-auto/hub-location.json`、插件源码树的顺序发现。

除 `doctor`、`components`、`hooks` 外，命令默认只输出预览，不启动子进程、不访问网络、不登记项目。只有显式加入 `--execute` 才执行底层动作：

- `team --execute` 只允许 `validate`、`run`、`resume`、`approve`、`status`、`report`、`rework`、`health` 作为首个团队命令；团队计划、审批、应用和测试仍由核心运行时负责。
- `route` 固定使用 `--offline --dry-run`，不访问实时模型目录，也不发送探针。
- `console` 只允许 loopback，并以前台进程运行。安装、信任 Hook 或打开 Skills 都不会自动启动它。
- `register` 只接受 loopback 控制台，项目登记必须显式执行。Token 只从 `CODING_HUB_TOKEN` 读取，预览与输出会脱敏客户端 Token。
- `check` 固定附加 `--no-write`，组件更新策略仍默认为手动。
- `hooks` 以 SQLite 只读模式查询历史证据，不创建遥测数据库；Hook 信任始终显示 `unknown`。
- `observe --execute` 默认启动 Codex、WorkBuddy、Claude Code 三个独立单实例采集器，也可用 `--harness codex|workbuddy|claude-code` 单独启动。Codex 复用当前桌面已注入的宿主连接，每约 2 秒读取聊天/子代理状态、约 4 秒同步侧栏项目名；不另启 app-server，不保存管道环境值。WorkBuddy 只读同步真实项目名，使用独立接线的官方任务/工具/子代理 Hook；未收到近期事件时保持未知，数据库历史状态不会补成活跃。Claude Code 使用官方 `claude agents --json`，未安装时明确显示原因，不自动安装或发起任务。执行团队或启动控制台时会尝试接入，连接情况以页面实际心跳为准。详见 [`实时同步说明`](../../docs/live-sync.md)。

示例：

```powershell
python plugins\coding-hub\scripts\coding_hub.py doctor
python plugins\coding-hub\scripts\coding_hub.py team status --state .task\example\state.json
python plugins\coding-hub\scripts\coding_hub.py route --role coding_reviewer
python plugins\coding-hub\scripts\coding_hub.py route --role coding_reviewer --execute
```

## 技能

控制台侧栏提供“审查设置”和“Muse 浏览器”。前者控制新团队最终审查的自动/手动模型选择，
模型无响应时在预算内改选合格候选；后者保存调试端口并显式唤醒 Chrome/Edge，分别显示
浏览器、登录和输入框状态。任务树按活跃/不活跃拆分，路由组件分别显示可用性与实时运行状态。
详见仓库的 `docs/review-settings.md`、`docs/muse-browser.md` 和 `docs/control-center.md`。

插件 manifest 通过 `skills/` 发布统一入口和以下本地工作流技能：

- `coding-hub`：统一入口、根目录发现、预览/执行边界和可选集成说明。
- `writing-plans`：把需求转成带文件所有权、依赖和验收的实施计划。
- `dispatching-parallel-agents`：只在获准且文件、状态独立时编排并行工作。
- `test-driven-development`：行为变化优先测试先行，低风险改动按实际风险选择验证。
- `systematic-debugging`：先复现并建立证据链，再验证根因和修复。
- `verification-before-completion`：完成声明必须对应当前命令、产物和差异证据。
- `subagent-driven-development`：主代理拆分与验收子代理工作，子代理不得继续递归委派。
- `executing-plans`：逐项执行已有计划，遇到计划缺口、文件漂移或超权副作用时暂停。

这些技能改编自 Superpowers 固定快照，按本项目规则修订；它们不会自动切换宿主模型、启动后台服务或授予额外操作权限。

## 角色模板

`templates/agents/` 提供 `manager`、`coding_implementer`、`coding_investigator`、`coding_reviewer`、`visual_planner` 和 `muse_text_delegate` 六个模板。模板只描述职责、工具边界和交付契约，均不包含 `model` 或 `model_reasoning_effort`，模型与推理档由宿主当前任务规则决定。

模板是供安装或编排时读取的源文件，放置在本目录不表示 Codex 已经自动注册角色。现有 `config/agents/` 配置不由本插件覆盖。

## 上游源码快照

Muse 浏览器的安全入口、运行驱动、许可及依赖锁另保存在 `integrations/muse-browser/`。
这是本机使用版本的必要运行源码，来源和逐文件校验见其中 `LOCAL_SOURCE.md`；浏览器登录数据不入仓库。

`components/registry.json` 登记八个固定提交，更新策略均为 `manual`：

| 组件 | 版本 | 快照提交 |
|---|---|---|
| Superpowers | `v6.3.0` | `b36e0829c6d0140e93cfef2ca599b1b07d4a7797` |
| VoltAgent Codex Subagents | `main@9abe3279` | `9abe3279a0aa4ee518381af800ca1062398f5433` |
| Ponytail | `v5.3.3+main@ebd8654` | `ebd8654c2c627f721eb8f9c0d1bd4090a29f9e10` |
| AgentTeams | `v1.2.9` | `cc02c2a1d5da436ef2c4266b51b7a8fc19fa046d` |
| context-mode | `v2.2.4` | `cd8c0d231998b7742e15c8dea9113b6f4471f90f` |
| Plugin Eval | manifest `0.1.2` / package `0.1.0` | `981b02c0c44058b595f3b4180002c3ae3c806d40` |
| Compound Engineering | manifest / package `3.40.0` | `2346bcd68bb2958fc6404e894ecf1f98ceb44e45` |
| Apple Design Skill | `main@ab027f02` | `ab027f02f51572fcf494cbc182dd26b888a1d2bd` |

各组件保留 `UPSTREAM.json` 和实际存在的根目录许可证；Plugin Eval 没有独立许可证正文，MIT 证据固定于其 manifest。源码树移除了 `.git`；Superpowers、AgentTeams 与 Compound Engineering 的符号链接按注册策略规范化。AgentTeams 的五个子模块固定到 `components/registry.json` 所列提交。来源、改编范围与许可证见仓库根目录 `THIRD_PARTY_NOTICES.md`。

Apple Design Skill 是 `dickwu/apple-design-skill` 的设计审查技能快照，以 Apple 人机界面
指南为基准审查界面可访问性、平台规范与视觉质量。它登记为 `componentType: "skill"`、
`skillName: "apple-design"`，源码保留在 `components/upstreams/apple-design-skill/source/`，
用于控制台界面设计和可访问性审查参考，MIT 许可、版权 Peilin Wu，不登记为 Codex 插件。

## 安装

本插件带 hook，Codex 会要求审查并信任 hook 后才会执行。安装或启用前请阅读 `.codex-plugin/hooks.json`、`hooks/record_native.py` 和相关控制台代码。hook 只尝试把固定遥测字段写入共享运行库，不读取 prompt、回复正文、请求头或文件内容；未信任时不得把原生覆盖标为已接入。

```powershell
codex plugin marketplace add C:\Users\25490\Documents\ChatGPT\编程综合体
codex plugin add coding-hub@coding-hub-local
codex plugin add context-mode@coding-hub-local
codex plugin add ponytail@coding-hub-local
codex plugin add superpowers@coding-hub-local
codex plugin add plugin-eval@coding-hub-local
codex plugin add compound-engineering@coding-hub-local
```

本地 marketplace 组合包含六套职责不同的插件：

- `coding-hub`：团队调度、模型路由、控制台和原生 Codex 子代理遥测。
- `context-mode`：本地上下文压缩、FTS5 检索和沙箱执行。它带 Hook 和 MCP，安装后需要分别审查并验证。
- `ponytail`：负责代码精简、缺陷审查和过度设计检查。它带 hook，安装后需要单独审查并信任。
- `superpowers`：负责计划、TDD、调试和交付工作流。它没有声明 hook。
- `plugin-eval`：负责插件基准配置与评测。manifest `0.1.2`、package `0.1.0` 分别保留；其 benchmark 会真实运行 `codex exec`、产生费用及 `.plugin-eval/runs/`，组件检查和更新不会执行 benchmark。
- `compound-engineering`：负责需求梳理、计划、执行、调试、审查与经验沉淀，固定 `3.40.0`，包含 38 个技能，原生 Codex manifest 未声明 Hook 或 MCP。

六套插件源码都保留在本仓库；五个上游插件源码位于固定快照中。VoltAgent、AgentTeams 与
Apple Design Skill 的源码快照分别用于角色资料、独立框架参考和设计审查，不登记为 Codex
插件。组件更新默认保持手动，并由统一组件更新流程展示来源与差异。若本机已经安装了其他
来源的 `context-mode`，不要重复安装；先核对缓存中的版本、Hook 信任和 MCP 启用状态。

安装后仍需单独审查和信任 Coding Hub、Context Mode 与 Ponytail 的 hook；manifest 带 `skills` 或源码出现在 marketplace 中都不等于 hook 已获信任。Context Mode 的 MCP 是否需要启用也必须单独验证。Codex 原生请求开始产生遥测后，`/api/snapshot` 的 `coverage.native` 才可能变为已接入；未信任时控制台应显示 `waiting_for_hooks`。

安装插件不会自动信任 Hook，不会启动控制台，不会登记项目，也不会改变组件自动更新策略。

## 可选外部集成

`context-mode` 已 vendoring 到 `components/upstreams/context-mode/source/`，并登记在 `components/registry.json` 的 `components` allowlist 和顶层 `optionalIntegrations`；同一源码目录也作为本地 marketplace 的 `context-mode` 条目，市场可见和实际安装仍分别判断。更新策略固定为 `manual`。固定来源、tag、npm integrity/shasum、许可证、Node 要求和离线恢复边界见 [`docs/context-mode-evaluation.md`](docs/context-mode-evaluation.md)。

该集成自带 Hook 和 MCP 服务，MCP manifest 使用 `"default_tools_approval_mode": "approve"`。源码快照存在或组件进入 allowlist 不代表它已在 Codex 运行时安装；运行时安装、Hook 信任、MCP 启用、默认工具批准和端到端验收必须分别检查，不能复用 Coding Hub 的安装或 Hook 信任状态。

## 启动控制台

```powershell
python skills\task-model-routing\scripts\control_center.py
# 或
.\Start-CodingHub.ps1
```

控制台只绑定 loopback。写入请求（例如登记项目）需要 `X-Coding-Hub-Token`，令牌在启动时生成并打印，或通过 `CODING_HUB_TOKEN` 指定。

在 Antigravity 宿主中，本插件另声明了原生侧栏扩展 [sidecar.json](sidecars/console/sidecar.json) 与零外部依赖的 MCP 工具服务 [mcp_config.json](mcp_config.json)（`coding_hub_custom_models_status`、`coding_hub_route`、`coding_hub_sync_powertools`、`coding_hub_set_split_policy`、`coding_hub_upsert_provider`、`coding_hub_toggle_provider`、`coding_hub_remove_provider`），可在对话里直接管理自定义渠道与双池分流，重启或重载插件后还可在 Antigravity 右侧辅助栏打开 `#custom-models` 视图，无需手动另启独立端口。

控制台 CLI (`coding_hub.py console`) 仍是显式前台进程，不会在纯 CLI 预览或安装时自动启动；Sidecar 只绑定 `127.0.0.1` 并校验证书令牌 `X-Sidecar-Token` 后代为转发 `X-Coding-Hub-Token`。遥测数据库只用于运行状态，不保存 prompt、回复正文、凭据或文件内容。需要停止时关闭对应进程或停用插件；启动脚本和控制台不负责信任 hook、修改认证或部署项目。

## 已知边界

- 原生子代理的存活依赖 hook 事件与 TTL 租约；两次模型请求之间若长时间只做 shell 工作且没有 hook 心跳，可能被标记为 unknown。owner 进程无法可信确认时以 TTL 为准。
- 遥测是最佳努力写入，观测失败不会改变模型请求次数、结果或团队审批流程。
