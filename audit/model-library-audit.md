# 模型库核查（2026-11-21）

核查来源：D:\用户数据\Codex\.codex\config.toml、其引用的 cockpit-model-catalog.json、本回合 spawn_agent 模型选项及下列只读探测。脱敏快照见 model-catalog-snapshot.json。仅保留模型声明，不读取凭据。

当前主配置为 deepseek-v4.1-flash / high，经 codex_local_access 入口。自定义目录共35项：33项 list、2项 hide。内置目录及11月17日缓存不是当前自定义目录的替代品。此次核查期间目录已有变化，应以每次任务读取的有效目录和当前工具交集为准。

| 家族 | 当前目录项 |
| --- | --- |
| OpenAI（13，含2隐藏） | 6.1/6.2 Sol、6.2 Astra、6.1 Terra、6 Astra/Sol/Luna、5.6 Sol/Terra/Luna、Reserve；隐藏 image-2.5、auto-review |
| DeepSeek（2） | v4.1-flash、v4-pro |
| GLM（5） | 5.3、5.3-flash、5.2、5.1、5v-turbo |
| Kimi（5） | k3-1、k2.8-preview、k2.7、k2.6、k3.1-pro |
| MiniMax（2） | m3、m3.1-flash |
| HY（5） | hy4-preview-f、hy3、hy4std、hy4flash-free、hy4flash |
| 其他（3） | space-bunny、step-5-preview、mimo-v2.6-pro |

Gemini 当前不在有效目录和当前子代理选项中，应取消之前基于旧目录的候选建议。Muse 是独立 MCP 文本委派，不计入这35个宿主模型。

## 声明不足以确定侧重

35项 model_specialty 全为空，多数 description 仅重复模型名。多数第三方模型共用272000上下文、text/image、parallel tool calls等字段，不能视为独立实测。DeepSeek Flash 声明100000，DeepSeek Pro 声明1048576，也仅是本地配置数值，不作上游容量承诺。

目录里的图片输入、音频输入不证明当前适配器支持，也不证明媒体生成。隐藏的 auto-review 不能据此用作普通代码审查器。模型名、别名、Flash/Pro/免费标记不证明底层真实版本、成本或性能。

## 本次验证范围

使用同一个公开性质测试文件 audit/model-probe.txt，要求模型实际调用 shell 读取未知 probe_code；无源码、凭据或其他项目资料，仅验证当前模型选择与工具读取。代码实现、边界测试、长上下文、截图、速度和价格未由此验证。具体结果在 probe-results.json。工具运行记录和返回值一致是本次通过依据，不能等同完整编程质量评测。

先前本聊天中 Luna 已实现并验证通用启动脚本，6.2 Sol 已完成规则只读审阅。Muse 通用文本审阅45秒超时，接管；未据此宣称永久不可用。

## 调整决定

保留按职责且不固定模型的五个子体；各任务先检查有效目录和工具可选项。DeepSeek、GLM、Kimi、MiniMax、HY及其他模型都是候选，不只围绕 OpenAI/Luna 分工。没有可靠表现证据的模型，在真正适合的任务用小范围验收评估，不一次性做全库耗时测试。

已知工具读取可用的模型可承担读取定位类工作；代码实现需要实际运行任务相关检查；图片任务另证实能读取像素；复杂跨模块任务依据当前项目成果与纠错表现选模型。角色、模型建议与性能证据分别维护，能力未验证时不写死用途，不因此排除候选。

