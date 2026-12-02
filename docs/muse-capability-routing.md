# Teams 与 Muse 统一能力路由

## 行为

`skills/task-model-routing/scripts/capability-router.py` 是能力方向入口，不替代现有
Teams 执行器：

| 任务示例 | 路由 | 原因 |
|---|---|---|
| 生成一个 MP4 视频 | `muse_media → mxbridge` | 需要真实视频输出 |
| 生成一张产品海报 | `muse_media → mxbridge` | 需要真实图片输出 |
| 制作一段音频 | `muse_media → mxbridge` | 需要真实音频输出 |
| 写视频剪辑 Python 脚本 | Teams `coding_implementer` | 交付物是代码 |
| 生成视频脚本和字幕 | Teams 文本角色 | 交付物是文本 |
| 分析已有视频画面 | Teams/真实视觉工具 | 不是新媒体生成 |

“不要音频”“without audio”不会额外标记为音频需求。同时包含代码、文案和媒体目标时，
主代理先拆任务；分类器不会因为一句话提到视频就把整个软件项目交给 Muse。

## 只查看路由

```powershell
python skills\task-model-routing\scripts\capability-router.py `
  --prompt '生成一个3秒蓝底白圆的MP4视频' `
  --project 'C:\Users\25490\Documents\ChatGPT\编程综合体' `
  --task-id 'video-demo'
```

非媒体任务增加 `--team-role coding_implementer` 等角色，会调用现有 `model-router.py
--dry-run` 并返回实时模型选择。目录和 dry-run 仍不证明该模型已完成实际工作。

## 实际派发 Muse 媒体

仅发送本次明确的任务文本，不扫描或附加项目文件。主代理确认内容非敏感且本次允许发给
Muse 后执行：

```powershell
python skills\task-model-routing\scripts\capability-router.py `
  --prompt 'Generate a new 2-second MP4 video of a white circle on blue.' `
  --project 'C:\Users\25490\Documents\ChatGPT\编程综合体' `
  --task-id 'video-demo-r1' `
  --dispatch-muse --non-sensitive --approved-for-muse `
  --wait-seconds 600 --output '.task\video-demo-r1.json'
```

它创建带精确 `muse`、`media` 和输出类型标签的 `mxbridge` 任务，原始 prompt 逐字进入
`description`，随后调用 `mb_task_wait`。只有终态为 `completed` 且存在实际附件时，
`dispatch.accepted` 才为 `true`。文字回复、进程存活、HTTP 健康或旧媒体不算本次媒体成功。

结果不明的等待不会自动重发。错误会带上已创建的任务 ID，核实后只续查：

```powershell
python skills\task-model-routing\scripts\capability-router.py `
  --resume-task task_xxxxxxxxxxxx --wait-seconds 600
```

本机需要先运行 mxbridge HTTP 服务和真实 Muse worker，并保留已登录的可附着 Chrome。
安装 Codex MCP 与启动方法见 mxbridge 的 README。聊天结束后 Muse 不会主动唤醒 Codex；
主代理等待或续查后才能把结果展示到聊天。

## 2026-12-01 真实验收

- 同一入口对“写一个视频剪辑 Python 脚本”选择 Teams，实时编码候选为
  `deepseek-v4-pro`；这是路由证据，不是该代码任务已执行。
- 同一入口对 2 秒蓝底白圆 MP4 请求选择 Muse，实际任务 `task_b18c200d3bc9` 完成。
- 回传 MP4 `.codex/media/mx4rjwhf-il1e-3a5be68c-9078-41e5-9f43-95cb4195d14c.mp4`
  和 JPG 封面，附件记录含大小及 SHA-256；MP4 为 1280×720、2 秒、48 帧、H.264。
- 完整机器可读回执保存在 `.task/muse-capability-routing/live-video-result.json`。
- 首次真实派发后修正了“no audio/不要音频”的否定词分类；同一 prompt 的后续 dry-run
  只保留 `video`，记录在 `.task/muse-capability-routing/post-fix-dry-run.json`，未重发视频。

该验收证明当前文本提示到新媒体附件的链路，不证明图片编辑、附件上传、音频质量或所有
Muse 账号能力。其他媒体类型仍需按各自真实产物验收。
