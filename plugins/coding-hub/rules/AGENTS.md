# Coding Hub 多平台插件规则

本插件为 Antigravity、Codex、Claude Code、WorkBuddy 与 Gemini CLI 提供统一的本地编程综合体接入入口、子代理角色与工程工作流技能，兼容 Windows、macOS、Linux 与 WSL。

- **统一 CLI**：优先调用本插件自带的 `scripts/coding_hub.py`（自动从 `--root`、`CODING_HUB_ROOT`、插件根目录 `hub-location.json` 及各宿主配置目录发现核心仓库），或通过 `coding-hub` 技能按“先只读诊断/预览，再加 `--execute` 显式执行”的原则操作。
- **平台边界**：本插件只提供入口、角色与只读生命周期遥测，不复制或改写核心仓库中的 `team_runtime.py`、`team-runner.py` 或 `model-router.py`；也不自动修改宿主全局认证与信任配置。在 Antigravity 中可通过内置 `sidecars/console` 侧栏面板（`sidecar://coding-hub/console/?view=custom-models`）与 `mcp_config.json` 工具访问本机控制台和双池路由。
- **双池分流**：路由器存在已启用的自定义 API 时，`auto` 模式自动与本地模型混合分配任务；无可用自定义 API 时自动回退默认分配本地模型。
- **角色与委派**：调用本插件提供的 `manager`、`coding_implementer`、`coding_investigator`、`coding_reviewer`、`visual_planner`、`muse_text_delegate` 时，遵循宿主当前规则与文件所有权边界；子代理禁止递归委派或覆盖他人未提交修改。
- **文档与规则兼容**：引用项目指令时兼容 `AGENTS.md`、`GEMINI.md` 与 `CLAUDE.md`。
