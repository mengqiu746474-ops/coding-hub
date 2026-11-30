# context-mode 本机安装与验收

日期：2026-11-30。按 [现成项目调研](context-solutions-research-20261130.md)，先接入 context-mode，保留现有 Task ID 检查点；本次不叠加 OpenViking。

## 已安装的内容

- 固定为官方 npm `context-mode@2.2.4`，下载时核验 registry 提供的 SHA-512 integrity。归档 SHA-256 为 `462366b21d631ad5a0da41b7af224c83164a1d87273f2a485f55807b3ecd79b5`。
- 工具与 runtime：`D:\工具\context-mode\2.2.4`。
- 正式数据目录：`D:\用户数据\context-mode`。
- 通过 Codex 的本地 marketplace 安装 `context-mode@context-mode`，随后用上游 `context-mode setup --agents codex` 配置本插件的 4 个 Hook 信任。最终 doctor 的解析、MCP、Hook 注册/执行/观测、技能检查全部 PASS。
- 原主模型、provider、账号配置、其他 marketplace、插件和既有压缩设置均保留。新安装和信任配置之外的 TOML 值已逐项对照原备份，未被改变。

上游 Git marketplace 拉取在 90 秒内未完成，因此使用已校验的官方 npm 包作为 Codex 支持的本地 marketplace。没有为重试而修改代理、账户或 Git 全局设置；该本地来源固定版本，不会自动跟随上游 main 更新。

## 修正的数据目录细节

仅设置用户环境变量还不够：本机 Codex 过滤 MCP 子进程继承的环境变量，第一次真实调用曾把 MCP 索引写到默认目录，而 Hook 写到 D 盘。

最终做了两处一致的声明：

1. 用户环境变量 `CONTEXT_MODE_DATA_DIR` 指向正式 D 盘目录，供新进程中的 Hook 使用。
2. 在本地安装源与 Codex 缓存的 `.codex-plugin/mcp.json` 内，为该 MCP server 显式设置同名 `env`。

```json
{
  "mcpServers": {
    "context-mode": {
      "env": {
        "CONTEXT_MODE_DATA_DIR": "D:\\用户数据\\context-mode"
      }
    }
  }
}
```

以上只是原有 server 声明中新增的字段，不能用这个片段覆盖原文件里的 `command`、`args` 等字段。上游 `server.mjs`、`hook.mjs`、`run.mjs` 和 `cli.mjs` 内容没有修改。这是一项机器本地 manifest 配置覆盖，不能声称整个安装目录与原包逐字一致。

改动 MCP manifest 后，Codex 会重新判定插件内容已变化，所以再次运行官方 setup 更新信任，随后重跑 doctor。升级或重装时需要重新保留该目录设置并核验信任；不要直接沿用旧摘要。

## 实际验收结果

| 层级 | 实际证据 |
| --- | --- |
| 本地 MCP | 11 项检查全通过：精确错误码/金额/行号、约束与 Task ID、证据标识、中文检索、PowerShell、恢复索引、重启后的新会话读取、越界路径拒绝、不同项目隔离、原文件未变、小索引回复 |
| 工具结果体积 | 合成日志 197808 字节；首次索引回复 71 字节；3 个精确查询合并回复 2429 字节。数据保留在索引中，后续可查询原文 |
| 本地时延 | 该次索引约 123 ms；4 次检索的中位数约 21.2 ms；PowerShell 子进程执行约 569 ms |
| 原生 Codex Hook | 使用真实 Codex 可执行文件与本地模拟 Responses 后端；大日志直接读取被 Hook 拦住，原始日志未进入后端 |
| 真实模型工具链 | 实时目录选出 fast_worker 候选 DeepSeek Flash；原生 Codex 实际调用 `ctx_index` 和 `ctx_search`，正确返回 `CX742`、`381.42`、`PILOT-T001`；约 19.7 秒完成 |
| 目录一致性最终复核 | 修改 manifest、刷新信任后，用正式配置的新 Codex 进程和本地模拟后端再次执行索引与大日志读取；确认索引写入 D 盘，Hook 拦截生效，原始日志未进入后端 |
| 数据库 | 正式新库 schema 7；本次干净安装未复现上游 #1425 的版本不一致，未测试旧库迁移 |

字节缩减率只描述这份日志的返回结果，不等于整个开发任务的 token 或耗时节省。上述 21.2 ms 也是小样本本地检索数据，不能当作长期延迟保证。尚未做完整软件开发任务的同模型 A/B 对照。

## 模型与用量

真实验收任务请求模型为 `deepseek-v4.1-flash`、reasoning low。选择来自当次实时目录，未请求 GPT 做此验收。请求名不能鉴定网关内部真实后端。

供应商经 Codex 返回的该任务累计用量：

| 项目 | tokens |
| --- | ---: |
| input | 54850 |
| cached input（input 子集） | 36352 |
| output | 494 |
| reasoning output（output 子集） | 316 |
| input + output | 55344 |

这是一项包含多轮工具交互的原生 Codex 验收任务，不等于只有一个 HTTP 请求；没有单独统计底层请求次数。前面的命令配置预检失败发生在加载阶段，未开始生成；本地 MCP 测试、模拟后端测试和最终目录复核均未调用付费模型。模拟接口中的示例 usage 不能计入真实用量。主聊天的用量不在这张表内。

## 生效边界与使用

后续已在当前桌面聊天实际调用 `ctx_resume`、`ctx_index`、`ctx_search` 和 `ctx_execute`：索引后查回合成标记 `CM-DESKTOP-6C81A2-20261130` 与金额 `739.26`，PowerShell 返回 `DESKTOP-PS-73926`。这确认了当前聊天的 MCP 加载、检索和 PowerShell 执行；桌面主聊天自动压缩和切换到更小窗口的完整流程仍未做端到端验收。

之后较大的日志、文件或网页结果应通过 `ctx_index` / `ctx_search` 或 `ctx_execute` 返回需要的部分；重要决定、待办、文件哈希和未知外部操作仍保存在原 Task ID 检查点。Windows 下已实测 `ctx_execute` 的 PowerShell 和 Git Bash 链路。

### Git Bash 补齐与桌面最终自检

`ctx_doctor` 最初只有 D11 失败：现有 MinGit 没有 Bash 入口。为保留当前 Git 版本及其配置，使用 [官方同版本 PortableGit 发布](https://github.com/git-for-windows/git/releases/tag/v2.55.0.windows.5) 补齐缺失文件：

- 官方包：`PortableGit-2.55.0.5-64-bit.7z.exe`，58960208 字节；下载到 `D:\工具\Git-Bash\2.55.0.5`，校验后才运行解压。
- 包 SHA-256：`5aa8a20f6e9abb2c755f0e73c91c687701a46b309ad84a0ca6509380fa4ae290`，与官方 release digest 一致。
- 解压到独立的 `portable` 子目录；现有 MinGit 与包内 25 个共有 DLL 的哈希全部一致，`cmd/git.exe` 一致，包内 Bash 与现有 `usr/bin/sh.exe` 也完全一致。
- 仅新增 `D:\Tools\MinGit\bin\bash.exe` 和 `D:\Tools\MinGit\usr\bin\bash.exe`；原有 365 个文件的哈希均未改变，没有修改 PATH、插件 manifest 或 Git 配置。
- 当前桌面聊天通过 `ctx_execute(language="shell")` 返回 `DESKTOP-BASH-73926`、Bash `5.3.15(2)-release`、Git `2.55.0.windows.5`，并通过 `grep` 精确查回 `739.26`。无需重启活跃 Codex。
- 最终 `ctx_doctor` 的 D1–D11（含 D5b）共 12 项全部 PASS，D11 识别 `D:\Tools\MinGit\bin\bash.exe`。自检通过不代替主聊天自动压缩与模型切换的端到端验证。

本次补齐、哈希比对及桌面验收由主代理直接执行，没有新增子代理或独立付费模型请求；宿主聊天 token 未纳入前面的供应商统计。

本机安装清单：`D:\工具\Git-Bash\2.55.0.5\bash-install-manifest.json`；原文件基线：同目录 `mingit-before.json`。清单和工具二进制只留本机。需要回退 Bash 时，先核对新增文件仍匹配清单，再仅删除这两个文件；如果期间已升级 Git 或文件发生变化，不按旧清单直接删除。独立解压目录可保留作恢复来源。

本地工具路径保护不等于操作系统安全沙箱；也没有扩大模型真实窗口、保证任意模型切换都不会超限，或替代 Codex 全部主会话管理。

## 备份、回退与后续升级

本机原配置和安装清单备份在 Codex 数据目录：

`backups/context-mode-20261130T145311Z/`

清单含配置前后 SHA-256、原数据目录环境变量、本地 MCP manifest 覆盖及原文件。备份可能包含本机配置，保持本地，不提交 Git。诊断原始输出也留在 D 盘本地，仓库只记录这份非敏感验收说明。

需要停用时，优先用 Codex 原生 `plugin remove context-mode@context-mode`，再移除 `context-mode` marketplace；检查并移除本插件残留的 Hook 信任项。用户环境变量仅在仍等于本次设置且没有其他应用依赖它时恢复清单中的旧值。保留索引数据，避免误删其他任务。

不要把旧 config.toml 整体覆盖到已有后续修改的配置上；先核对清单的 after hash，发生变化时只撤销本插件字段。升级时继续使用 D 盘版本目录、校验官方包、保留数据目录覆盖、重新验证信任和实际 Hook，不盲目运行会使用系统默认 npm prefix 的升级命令。

上游来源：[项目仓库](https://github.com/mksglu/context-mode)、[Codex 接入文档](https://github.com/mksglu/context-mode/blob/main/docs/install/codex.md)、[2.2.4 发布](https://github.com/mksglu/context-mode/releases/tag/v2.2.4)。
