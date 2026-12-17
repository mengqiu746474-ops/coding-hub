# Coding Hub 多平台插件规则

本插件为 Antigravity、Codex、Claude Code、WorkBuddy 与 Gemini CLI 提供统一的本地编程综合体接入入口、子代理角色与工程工作流技能，兼容 Windows、macOS、Linux 与 WSL。

- **统一 CLI**：优先调用本插件自带的 `scripts/coding_hub.py`（自动从 `--root`、`CODING_HUB_ROOT`、插件根目录 `hub-location.json` 及各宿主配置目录发现核心仓库），或通过 `coding-hub` 技能按“先只读诊断/预览，再加 `--execute` 显式执行”的原则操作。
- **平台边界**：本插件只提供入口、角色与只读生命周期遥测，不复制或改写核心仓库中的 `team_runtime.py`、`team-runner.py` 或 `model-router.py`；也不自动修改宿主全局认证与信任配置。在 Antigravity 中可通过内置 `sidecars/console` 侧栏面板（`sidecar://coding-hub/console/?view=custom-models`）与 `mcp_config.json` 工具访问本机控制台和双池路由。
- **强制双池分流与主从分工**：宿主对话界面选中的模型**严禁直接包办**具体开发工作，仅负责**任务理解、规划拆分、集成与最终验收**。**除非工作台的外接/自定义模型池全部不可用或连续无响应，否则全部强制路由**：所有可拆分的分析、编码提案、文件改动、排障与代码审查工作，必须先调用 `coding_hub_route` 获取各角色当前路由结果并拆分派发给合适模型：
  - 当路由器选中 `custom` / `local-gateway`（`http-api`）且外部 Worker（`external_list_workers` 的 Powertools 或 Codex CLI）未就绪时，直接调用 `coding_hub_execute`（或对多文件开发计划运行 `team.py`）派发给对应路由模型执行并记录到控制台，不得因 Powertools 为空或主对话省事而一律留在当前对话模型执行；仅当 `external_list_workers` 明确有可用 Worker 时才走 `external_worker_run`。
  - 当子任务需要本机交互式 Shell/文件/浏览器操作且无外部 CLI Worker 可用时，调用宿主原生 `invoke_subagent` 并按角色难度差异化指定档位（如复杂调查/审查用 `pro`、轻量或浏览器用 `flash`），需要独立多模型意见或方案审查时可并配 `coding_hub_execute`。
- **宿主原生审查接力（严禁反代）**：严禁为 Antigravity 等宿主内置模型或订阅额度搭建反代或提取凭据。当审查设置指定了 `host-native/...`（例如 `host-native/claude-opus-5.5`）且当前处于对应宿主对话时，后台 `team.py` / `coding_hub_execute` 仍按现有机制降级使用 HTTP 池完成；主代理应在实现与测试完成后，亲自通过宿主原生 `invoke_subagent`（如 `coding_reviewer` 并显式选对应档位 `pro`/`flash`）执行一轮原生审查接力并最终验收。
- **角色与委派**：调用本插件提供的 `manager`、`coding_implementer`、`coding_investigator`、`coding_reviewer`、`visual_planner`、`muse_text_delegate` 时，遵循宿主当前规则与文件所有权边界；子代理禁止递归委派或覆盖他人未提交修改。
- **文档与规则兼容**：引用项目指令时兼容 `AGENTS.md`、`GEMINI.md` 与 `CLAUDE.md`。
