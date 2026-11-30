# 上下文超限：现成项目核查

核查日期：2026-11-30。范围为上游官方仓库、接入文档、发布与问题记录；本次没有安装以下组件，也没有把本机聊天发给它们。下文推荐顺序是结合当前 Windows + Codex + 多模型 API 的判断，不是实测性能排名。

## 结论

优先评测 **context-mode 的工具输出索引**，保留现有 Task ID 检查点；如还需要跨会话的自动语义记忆，再评测 **OpenViking**。不要同时安装多个自动捕获、自动注入 Hook，也不要先迁移整个开发宿主。

提前压缩只能缓解边界问题。工具输出索引、长期记忆、可恢复任务状态分别解决不同问题；它们不会扩大上游模型的真实窗口，也不能修复网关隐藏换模型后的所有协议差异。

## 项目比较

| 项目 | 上游已有能力 | 对本项目的适合程度与限制 |
| --- | --- | --- |
| [context-mode](https://github.com/mksglu/context-mode) | Codex 插件、Hook、MCP；大工具结果存本地 SQLite，返回小结果，需要时检索；压缩后可恢复索引状态 | 优先候选。主要减少工具输出进入上下文，不是完整长期语义记忆系统。本地插件与其付费托管 Gateway 是两个产品，不能混为一谈 |
| [OpenViking Codex 插件](https://github.com/volcengine/OpenViking/tree/main/examples/codex-memory-plugin) | 自动召回、逐轮捕获、压缩前提交，MCP 搜索和原始工具结果引用 | 长期记忆候选。需要运行服务；当前 Codex 插件默认保留宿主历史管理，不接管全部压缩 |
| [Letta Code](https://github.com/letta-ai/letta-code) | 有状态编程代理、Git 跟踪的 MemFS、历史消息检索、模型切换、本地或云后端 | 完整替代宿主的候选，不是给当前 Codex 加一个小插件。需要迁移与重新验收；原生 Windows 的自动反思默认关闭 |
| [Mem0 Codex](https://docs.mem0.ai/integrations/codex) | 官方 Codex 插件可自动捕获与召回；也可仅接 MCP 工具 | 官方 Codex 接入默认依赖 Mem0 云账户与 API Key；开源自托管路线需要单独配置，不能把云插件当作全本地方案 |
| [LangGraph 持久化](https://docs.langchain.com/oss/python/langgraph/persistence) | Checkpointer 保存线程状态，Store 保存跨线程资料；支持本地 SQLite 检查点 | 若以后升级团队执行器，可借鉴或复用其持久化机制。它是框架组件，不能直接装进 Codex 就接管已有主聊天 |

## context-mode 核查

GitHub API 当次返回最新稳定发布为 [v2.2.4](https://github.com/mksglu/context-mode/releases/tag/v2.2.4)，发布日期 2026-11-25。核查 main 固定为 `521531e8b305116d056f0a928daefa955a5fc421`；这个 main 提交不是发布 tag 本身。

- [Codex 安装文档](https://github.com/mksglu/context-mode/blob/521531e8b305116d056f0a928daefa955a5fc421/docs/install/codex.md)明确包括插件安装、Hook 信任、重启和真实大文件调用检查，不能只以 MCP 握手成功作为完成。
- [安装要求](https://github.com/mksglu/context-mode/blob/521531e8b305116d056f0a928daefa955a5fc421/docs/install/README.md)：Node >=24.15.0；Windows 的 shell 工具需要 Git Bash。本机已查到 Node 26.13.1、MinGit 2.55.0 和 Codex 稳定启用的 hooks；常见路径没有找到 Git Bash，不能把 MinGit 当作满足该项。
- [Windows 工作目录问题 #1210](https://github.com/mksglu/context-mode/issues/1210)已于 11 月 4 日关闭；[Codex 数据库版本问题 #1425](https://github.com/mksglu/context-mode/issues/1425)当次 API 回读仍 open，报告涉及 2.2.4。问题记录不能证明本机必然复现，也不能忽略。
- README 的输出缩减率和时延来自作者选定基准，不是本机中文开发任务的准确率、token 或耗时承诺。
- 包声明为 Elastic-2.0，属于 source-available；下载使用与复制修改后再分发应分别审视，不能笼统称作所有用途都无条件的宽松开源代码。

## OpenViking 核查

GitHub API 当次最新稳定发布 [v0.5.6](https://github.com/volcengine/OpenViking/releases/tag/v0.5.6)，发布日期 2026-11-24。核查 main 为 `af5978f136f4ab789cd59dea19c7bea635a33561`，文档功能未必全部包含在该发布版中。

- [Codex 接入](https://github.com/volcengine/OpenViking/blob/af5978f136f4ab789cd59dea19c7bea635a33561/docs/en/agent-integrations/04-codex.md)已有自动捕获与召回，不需要我们从零发明同一套 Hook。
- [默认关闭工作记忆的迁移说明](https://github.com/volcengine/OpenViking/blob/af5978f136f4ab789cd59dea19c7bea635a33561/docs/en/guides/working-memory-default-off.md)明确：Codex 默认保留原生历史权威性，不能宣称安装后即替代所有主聊天上下文管理。
- [召回时延调优](https://github.com/volcengine/OpenViking/blob/af5978f136f4ab789cd59dea19c7bea635a33561/docs/en/agent-integrations/19-recall-tuning.md)说明查询扩展和结果压缩会增加模型调用。评测时可从 `OPENVIKING_RECALL_QUERY_EXPANSION=off`、`OPENVIKING_RECALL_COMPRESS=off` 开始，检索、预算和去重仍保留。该设置不表示整个记忆抽取/嵌入过程都没有模型成本。
- [上游 README](https://github.com/volcengine/OpenViking)提供 Windows x64 Beta 桌面端；其 shell 安装器面向 macOS/Linux。不能在 Windows 上直接照搬 curl 到 bash 的安装步骤。

## 建议的验收方式

先用独立数据目录与合成测试资料评测一个候选，保留现有 Codex 配置和可回退备份。不要从当前长聊天直接自动采集全部历史。

1. 工具输出：索引一份大日志，检查精确错误行、路径、数字能否完整找回，检查返回的来源引用能否读回原文。
2. 任务连续性：保存关键约束与 Task ID，再在新会话按需找回，验证文件哈希、未完成操作与测试证据；不能只检查它回答「我记得」。
3. 模型变化：在明确可控的候选间验证大小窗口预算；网关未暴露真实后端时，只记录请求模型/响应标识，不假称鉴定了真实后端。
4. 对照结果：同一任务比较正确率、原文找回、供应商 token、总耗时与失败恢复。计入索引、抽取、召回等额外调用，缺失用量保留未知。

在完成这些验收前，不能把候选项目称作「本机已接通」或承诺不会再超限。本次只完成在线核查和接入评估；已有配置修复另见 [Codex 提前压缩记录](codex-context-guard.md)。
