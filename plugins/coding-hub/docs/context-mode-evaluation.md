# context-mode 固定快照与接入评估

`context-mode` 已作为第五个上游组件 vendoring 到
`components/upstreams/context-mode/source/`，并进入
`components/registry.json` 的 `components` allowlist。保存源码、进入 allowlist、
安装到 Codex 缓存、信任 Hook、启用 MCP 服务和完成端到端验收是不同状态。当前查询只核对
本地固定快照和可发现的安装缓存，不能仅凭任何一项证明其他状态。

## 固定来源与版本

| 项目 | 固定值 |
|---|---|
| Git 来源 | `https://github.com/mksglu/context-mode.git` |
| 包版本 | `2.2.4` |
| Git tag | `v2.2.4` |
| annotated tag object | `4e748d14c0e284b0b39875ed3466ce6a347fa687` |
| tag 解引用后的 commit | `cd8c0d231998b7742e15c8dea9113b6f4471f90f` |
| vendored 源码路径 | `components/upstreams/context-mode/source/` |
| 源码文件数 | `880` |
| 源码总字节数 | `28628438` |
| 源码树 SHA-256 | `f6b537fff27154405f4d12a65a6e7b909706e6093124da6aeb069ec4b175e536` |
| 许可证 | `Elastic-2.0` |
| 许可证 SHA-256 | `92f11a867c41c9e575ccb978ff205ae2011c244a14aa3c576e914e537105caa0` |
| npm integrity | `sha512-/1qxpxGH412BjqXIQAFxq6tUs7d2r6l114t88ByezIlB6GhvCncnrdCrtpXO+WSz4ZNuoySUgzZV/genvAJS9g==` |
| npm shasum | `b6f1d8e2fdffa0e94116b3f6703df7a41cc37920` |
| npm `gitHead` | `311f2ee5446a465d731b6d4787fc3877564810b4` |
| Node.js 要求 | `>=24.15.0` |

该组件继续跟踪上游 `refs/heads/main`，但仓库中的快照固定到完整 commit
`cd8c0d231998b7742e15c8dea9113b6f4471f90f`，更新策略为 `manual`。更新前必须展示来源
commit、提交说明、文件变化分类、许可证变化和对本地适配的影响；只有明确更新后才替换
`source/`。整个过程不运行上游脚本、不启动其服务，也不自动提交、推送或部署。

源码树摘要在排除了 `.git` 后，按相对路径、可执行位和文件内容计算。查询会拒绝符号链接、
Windows reparse point、硬链接、大小写冲突、异常文件类型以及超出 registry 限制的文件数或
总字节数，并把结果写入 `treeSafe` 和 `treeIssue`。该摘要与组件更新器使用的算法一致。
它只证明当前 vendored 快照与 `UPSTREAM.json` 的固定记录一致，不证明 npm tarball 与该 Git
快照相同。

## Git 快照与 npm 包

npm 元数据中的 `gitHead`
`311f2ee5446a465d731b6d4787fc3877564810b4` 与 tag 解引用后的 commit
`cd8c0d231998b7742e15c8dea9113b6f4471f90f` 不同。现有证据不能证明 Git tag 源码可以
逐字节重建已发布的 npm 包，因此不能把这两个对象描述成同一源码树，也不能只凭 tag 声称
离线 npm 包可精确重建。

需要 npm 包时，应固定到 `context-mode@2.2.4`，分别核对 tarball 的 npm integrity、
shasum、包内 `package.json` 和可用的 `SHA256SUMS`。需要 Git 源码时，应固定到上述 tag
commit，并核对源码树摘要、文件数、字节数和许可证摘要。npm 字段与 Git 快照字段不可互相
替代。

## 四类独立状态

`coding_hub.py doctor` 和 `coding_hub.py components` 会分别报告以下信息：

- vendoring：`bundled`、`vendored`、`registryAllowlisted`、registry 与
  `UPSTREAM.json` 的版本和 commit、`sourceVersionMatches`、`commitMatches`、
  `digestMatches`、`fileCountMatches`、`bytesMatch`、`licenseMetadataMatches` 以及
  汇总的 `metadataMatches`。
- 运行时安装：`installPath`、`installed`、`installedVersion` 和
  `installedVersionMatchesPinned`。只有 Codex 缓存目录中存在名称和版本有效的
  `package.json` 或 `.codex-plugin/plugin.json` 时，`installed` 才为 `true`；这不表示
  MCP 已加载。
- Hook 信任：`hasHooks`、`sourceHasHooks`、`trust` 和 `hookTrust`。仅发现 manifest
  或缓存文件不能建立信任，当前统一返回 `unknown`，直到宿主提供可回读的可信状态。
- MCP 启用与批准：`hasMcp`、`sourceHasMcp`、`mcpDefaultApproval`、`mcpEnabled` 和
  `mcpVerified`。仅发现 manifest 不能证明服务已启用或工具已验收，当前
  `mcpEnabled` 为 `unknown`、`mcpVerified` 为 `false`。

只读状态查询产生 `sideEffects: []`。source 存在但 Codex 缓存在目标环境为空时，预期结果是
`installed: false`；snapshot 检查成功也不能把 Hook 信任、MCP 启用或真实工具调用标为已完成。

## MCP 默认批准声明

上游 `.codex-plugin/mcp.json` 设置了
`"default_tools_approval_mode": "approve"`。该字段只描述上游 manifest 声明的默认工具批准
策略，不证明 MCP 当前已启用，不证明任何工具已经实际批准或调用成功，也不能作为端到端验收。
启用前需要单独核对工具清单、数据目录、文件访问、网络能力、会话隔离和默认批准的影响。

## 许可证与运行边界

该版本使用 `Elastic-2.0`（ELv2），版权通知为
`Copyright 2026 Mert Koseoglu`。许可证限制包括不得把软件作为 hosted 或 managed service
提供给第三方，且该服务提供其大部分功能；还包含 license key、notices、专利、终止和免责
声明等条款。完整条款见
`components/upstreams/context-mode/source/LICENSE`，仓库根目录
`THIRD_PARTY_NOTICES.md` 同时保留完整声明。文档摘录不替代许可证原文，也不构成法律意见。

包声明 Node.js 要求为 `>=24.15.0`。宿主或部署环境是否满足该约束需要单独检查；源码存在
不代表目标环境已经具备运行条件。当前不运行上游安装脚本或其服务。

2026-12-02 的只读回读结果如下：

| 状态 | 回读结果 | 能证明的边界 |
|---|---|---|
| vendored 源码 | `metadataMatches: true`，`treeSafe: true` | 快照与 `UPSTREAM.json` 的固定元数据一致 |
| Codex 安装缓存 | `installed: true`，`installedVersion: 2.2.4`，与固定版本一致 | 缓存中存在有效版本；不证明 Hook 或 MCP 已加载 |
| Hook 信任 | `trust: unknown`，`hookTrust: unknown` | 当前没有宿主信任状态的可信回读 |
| MCP 默认批准声明 | `mcpDefaultApproval: approve` | 只反映上游 manifest 的声明 |
| MCP 启用与验收 | `mcpEnabled: unknown`，`mcpVerified: false` | 尚未验证服务启用或工具调用 |
| Node.js | `v26.13.1`，满足 `>=24.15.0` | 只证明当前命令回读到的版本满足声明 |

本次没有运行上游安装脚本或其服务，也没有执行 Hook 真实触发、MCP 工具调用、默认批准行为、
网络与数据边界或升级回归验收。这些事项仍是本组状态之外的独立验收边界；不得用缓存存在、
manifest 字段或只读查询替代真实执行证据。
