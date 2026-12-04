# 自托管上游组件

`components/registry.json` 是本仓库允许读取、检查和更新上游仓库的唯一 allowlist。组件完整
源码保存在 `components/upstreams/<id>/source/`，许可证、来源记录和必要的 NOTICE 保存在
组件根目录。更新器不会把上游源码直接覆盖到 `skills/`、`control-center/`、`plugins/` 或
其他本地适配文件。

当前共有八个完整源码快照：

| 组件 | 版本 | 固定提交 | 源码子目录 | 跟踪 ref | 更新策略 |
|---|---|---|---|---|---|
| Superpowers | `v6.3.0` | `b36e0829c6d0140e93cfef2ca599b1b07d4a7797` | 仓库根目录 | `refs/heads/main` | `manual` |
| VoltAgent Codex Subagents | `main@9abe3279` | `9abe3279a0aa4ee518381af800ca1062398f5433` | 仓库根目录 | `refs/heads/main` | `manual` |
| Ponytail | `v5.3.3+main@ebd8654` | `ebd8654c2c627f721eb8f9c0d1bd4090a29f9e10` | 仓库根目录 | `refs/heads/main` | `manual` |
| AgentTeams | `v1.2.9` | `cc02c2a1d5da436ef2c4266b51b7a8fc19fa046d` | 仓库根目录 | `refs/heads/main` | `manual` |
| context-mode | `v2.2.4` | `cd8c0d231998b7742e15c8dea9113b6f4471f90f` | 仓库根目录 | `refs/heads/main` | `manual` |
| Plugin Eval | manifest `0.1.2` / package `0.1.0` | `981b02c0c44058b595f3b4180002c3ae3c806d40` | `plugins/plugin-eval` | `refs/heads/main` | `manual` |
| Compound Engineering | manifest / package `3.40.0` | `2346bcd68bb2958fc6404e894ecf1f98ceb44e45` | 仓库根目录 | `refs/heads/main` | `manual` |
| Apple Design Skill | `main@ab027f02` | `ab027f02f51572fcf494cbc182dd26b888a1d2bd` | 仓库根目录 | `refs/heads/main` | `manual` |

八者均跟踪上游 `refs/heads/main`，但仓库中的快照始终固定到表中完整 commit，而不是浮动的
分支头或普通版本号。`manual` 表示更新检查不会自动应用，更新预览必须展示来源提交、
提交说明、文件分类与具体文件变化、许可证变化、执行风险和本地适配影响。只有明确选择更新
后才替换上游快照；上一版本保存在 `versions/`，可用于回退。

Plugin Eval 是 `openai/plugins` 仓库内的子目录快照，因此更新和差异预览只读取
`plugins/plugin-eval`。它的 manifest 版本是 `0.1.2`，`package.json` 版本是 `0.1.0`；
两个版本分别记录，不用其中一个代替另一个。该子目录没有独立许可证正文，MIT 许可证据来自
`.codex-plugin/plugin.json` 的 `license` 字段，并固定该 manifest 的 SHA-256。

Plugin Eval 的 `benchmark` 会真实启动 `codex exec`，可能产生模型费用，并在目标目录写入
`.plugin-eval/runs/`。组件检查和更新流程都不会执行它，也不会运行上游安装脚本或测试。
用户需要基准测试时，应在独立目标目录中显式审查生成的 `benchmark.json` 后再运行。

Compound Engineering 来自 `EveryInc/compound-engineering-plugin`，保留完整 MIT 正文、
2255 个文件（20245472 字节）及 38 个原生 Codex 技能。其 Codex manifest 与 `package.json`
均为 `3.40.0`；原生 manifest 未声明 Hook 或 MCP。九个仓内符号链接按现有快照策略保存为
包含目标字符串的普通文件，并在 `UPSTREAM.json` 记录原 Git mode、目标和摘要。
首次固定时的 manifest 版本、SHA-256、技能数量与 Git blob 核对证据放在绑定该提交的
`vendorAudit` 中；通用更新器继续分别维护当前版本、package 版本与源码树摘要。
源码路径集合与每个 Git blob 均已和固定提交比对；Git tree 是
`1a0f7609377b77c302ca677f3348451751fa5ad1`，本机源码树 SHA-256 是
`45343c13aaca6a0ac1c66e2d6c4ac3a4c441aba658305a85370be709af1de010`。

Apple Design Skill 来自 [dickwu/apple-design-skill](https://github.com/dickwu/apple-design-skill)，
是以 Apple 人机界面指南（HIG）为基准的 AI 设计审查技能，审查移动与桌面 UI 的可访问性、
平台规范、视觉质量和跨平台（Flutter / React Native / SwiftUI 等）适配。快照固定
`ab027f02f51572fcf494cbc182dd26b888a1d2bd`，共 137 个文件（1300156 字节），含 123 页 HIG
指南文本；MIT 许可，版权人为 Peilin Wu。它登记为 `componentType: "skill"`、
`skillName: "apple-design"`，本仓库用于控制台界面设计和可访问性审查参考（技能资料与
控制台实现分别维护），源码保留在 `components/upstreams/apple-design-skill/source/`，不登记
为 Codex 插件，更新策略固定为 `manual`。

本地 Codex marketplace 有六个有效条目：Coding Hub、Superpowers、Ponytail、context-mode、
Plugin Eval 和 Compound Engineering。VoltAgent 是角色资料，AgentTeams 是独立运行框架，
Apple Design Skill 是设计审查技能快照，三者保留源码快照但不登记为 Codex 插件。市场可见、
实际安装和运行验收分别判断。

默认流程是自动提案、校验、应用、检查和只读审查；失败自动返工一次，第二次失败阻断。
`manual_review` 仅用于兼容旧计划，不表示逐文件人工批准。

更新检查不会运行上游脚本，也不自动提交、推送或部署本仓库。保存和校验源码快照不等于验证
了新版本的运行、工具调用、Hook 信任、MCP 启用或 AgentTeams 部署。

```powershell
python skills\task-model-routing\scripts\component-updater.py list
python skills\task-model-routing\scripts\component-updater.py check
python skills\task-model-routing\scripts\component-updater.py check --id agentteams
python skills\task-model-routing\scripts\component-updater.py check --id context-mode
python skills\task-model-routing\scripts\component-updater.py check --id plugin-eval
python skills\task-model-routing\scripts\component-updater.py check --id compound-engineering --no-write
python skills\task-model-routing\scripts\component-updater.py update `
  --id agentteams --commit <完整-40-位-提交>
python skills\task-model-routing\scripts\component-updater.py policy `
  --id context-mode --policy manual
python skills\task-model-routing\scripts\component-updater.py ignore `
  --id context-mode --commit <完整-40-位-提交>
python skills\task-model-routing\scripts\component-updater.py rollback --id context-mode
```

恢复上游快照时，应分别核对：

- registry 与 `UPSTREAM.json` 的上游 URL、跟踪 ref、完整 commit、版本和更新策略。
- 源码树 SHA-256、文件数、总字节数和许可证 SHA-256。
- 快照中的 `.git` 已排除；Superpowers、AgentTeams 与 Compound Engineering 的安全仓内符号
  链接记录为普通文件；Windows reparse point、硬链接、异常类型和大小写冲突
  已按组件策略拒绝或规范化。
- AgentTeams 的五个子模块固定到 registry 所列完整 commit。
- context-mode 的 Git tag commit 与 npm `gitHead`、npm tarball integrity/shasum、源码树
  摘要和许可证摘要分别核对；这些对象不能用单项校验互相替代。

来源、完整许可证和版权声明见仓库根目录
`THIRD_PARTY_NOTICES.md`。`vendir` 的声明式 lock/fetch/update 思路和 `git-subrepo` 的
嵌入式上游思路仅用于设计核对，未引入其运行时或 shell 工具。
