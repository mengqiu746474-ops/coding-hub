---
name: coding-hub
description: 通过统一入口发现并操作本地 Coding Hub，包括自动团队、离线路由、控制台、项目登记、组件检查和 Hook 状态；默认只预览，显式执行才产生副作用。
---

# Coding Hub 统一入口

使用 `plugins/coding-hub/scripts/coding_hub.py` 操作本地 Coding Hub。不要复制、修改或替代仓库中的团队运行时、团队执行器、模型路由器和遥测实现。

## 发现根目录

按以下顺序确定编程综合体根目录：

1. 命令行全局参数 `--root`。
2. 环境变量 `CODING_HUB_ROOT`。
3. `CODEX_HOME/skills/coding-team-auto/hub-location.json` 中的 `hubRoot`。
4. 从插件源码树向上推断。

根目录必须包含 `skills/task-model-routing/scripts/model-router.py`。不要对无效路径做写入或回退猜测。

## 默认预览

除 `doctor`、`components` 和 `hooks` 外，命令默认只输出将执行的参数、工作目录和是否联网，不启动进程，也不登记项目。只有明确加入 `--execute` 时才执行：

```text
doctor
team
route
console
register
components
check
hooks
observe
```

- `team` 只转发给仓库核心的 `skills/coding-team-auto/scripts/team.py`。计划生成、任务审批、文件应用、测试和状态记录仍由该运行时负责。`--execute` 后的首个子命令只允许 `validate`、`run`、`resume`、`approve`、`status`、`report`、`rework`、`health`；团队操作可能访问模型 API。
- `route` 固定调用 `model-router.py route --offline --dry-run`，不访问实时模型目录，也不发送文本探针。
- `console` 只允许 loopback 主机，以前台进程运行；安装、配置或预览不会自动启动控制台。
- `register` 只允许 loopback 目标，项目目录必须存在。Token 只从 `CODING_HUB_TOKEN` 读取，不接受命令行令牌；预览和响应中的客户端 Token 会被脱敏。
- `check` 调用固定组件更新检查并强制附加 `--no-write`，不修改注册表、快照或更新策略。
- `hooks` 只读取 Hook 配置和遥测库中的历史原生事件证据，并以只读方式打开数据库；它不会创建遥测库。
- `observe --execute` 默认启动 Codex、WorkBuddy、Claude Code 三个独立的只读单实例采集器，也可用 `--harness codex|workbuddy|claude-code` 选择来源。Codex 复用当前合法桌面连接，每约 2 秒同步聊天/子代理状态、约 4 秒同步侧栏项目名称，不另启 app-server，不保存连接环境值。WorkBuddy 只读同步本地真实项目名，任务状态源未接通时保持未知；Claude Code 使用官方 `claude agents --json`，没有客户端时显示“未安装”，不自动安装或发起任务。执行团队或启动控制台时会尝试接入，监控故障不影响任务执行。快照有 12 秒有效期，采集范围与连接状态以实际来源为准，不凭部分采样认定整机零活跃。

## 信任与集成边界

控制台的“审查设置”可自动选择或手动指定新团队的最终审查模型，执行器固定本次设置，
失效或超时后按现有累计预算选择其他合格候选，最终模型审查仍须完成。
“Muse 浏览器”页读取共享调试端口设置；只有显式唤醒动作才打开窗口或固定 Muse 标签，
普通状态读取不启动浏览器。Coding Hub 独立浏览器路由使用保存端口，当前桌面 MCP 仍沿用启动配置。
任务树按活跃/不活跃分组，组件可用不等于正在执行。

Hook 配置存在、历史事件存在或插件 manifest 已声明 Hook，都不能证明当前会话已信任 Hook。`hooks` 的 `trust` 始终报告 `unknown`，除非宿主另有可验证的信任回读；不要自行改写信任状态。

`context-mode` 已 vendoring 到 `components/upstreams/context-mode/source`，并已进入组件自动更新 allowlist。源码快照、运行时安装、Hook 信任、MCP 启用和实际验收是相互独立的状态；MCP 清单声明的默认批准模式也不等于当前已启用或已验收。详细固定信息见 `docs/context-mode-evaluation.md`。

在 Antigravity 宿主中，启用本插件后会随插件生命周期挂载 `sidecars/console` 侧栏 Web UI（默认入口 `/?view=custom-models`）与 MCP 工具 `coding_hub_custom_models_status`、`coding_hub_route`、`coding_hub_sync_powertools`、`coding_hub_set_split_policy`、`coding_hub_upsert_provider`、`coding_hub_toggle_provider`、`coding_hub_remove_provider`。只有在侧栏后台实际运行后才为用户提供 `[Coding Hub 控制台](sidecar://coding-hub/console/?view=custom-models)` 入口。

## 操作顺序

先使用只读动作检查现状，再预览目标动作。涉及模型请求、进程启动、项目登记、Hook 信任、MCP 自动批准或外部资料外发时，确认当前用户授权和目标项目规则，并保留仓库中他人的未提交改动。完成后回读实际状态、命令退出码和受影响的文件，不能以预览成功代替执行验收。
