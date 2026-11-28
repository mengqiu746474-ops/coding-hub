# 团队任务格式

主代理将已明确的用户方案写为 UTF-8 JSON；用户无需手写配置。项目必须为现有绝对目录，文件列表使用项目相对路径。第一版只支持创建或整体更新文本文件，不支持删除。

```json
{
  "schemaVersion": 1,
  "project": "D:\\工作区\\coding-hub-team-demo",
  "taskId": "interval-demo",
  "goal": "实现并验收闭区间合并函数",
  "tasks": [
    {
      "id": "implement",
      "kind": "implement",
      "role": "fast_worker",
      "goal": "依照 requirements.md 实现 intervals.py，保留 tests 中的独立测试。",
      "dependsOn": [],
      "inputFiles": ["requirements.md"],
      "ownedFiles": ["intervals.py"],
      "checks": [["python", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"]]
    },
    {
      "id": "review",
      "kind": "review",
      "role": "coding_reviewer",
      "goal": "核对实现与需求，重点检查布尔值、输入不变性和相邻但不接触的区间。返回 approved 和 findings。",
      "dependsOn": ["implement"],
      "inputFiles": ["requirements.md", "intervals.py", "tests/test_intervals.py"],
      "ownedFiles": [],
      "checks": []
    }
  ]
}
```

代码角色返回 `{"summary":"...","files":[{"path":"intervals.py","content":"..."}]}`；审查角色返回 `{"approved":true,"findings":[]}`。执行器校验响应与整个提案后暂存为 `awaiting_review`。主代理读取 `proposalManifest` 的暂存文件进行代码审查，按状态提供的摘要执行 `approve` 后，再 `resume` 才应用代码和测试。批准由主代理在普通开发授权范围内完成，不需要用户逐项确认。只读模型审查发生在实现和本地测试之后，不代替执行前的主代理审核。

`checks` 是 argv 数组，不是 shell 字符串。检查在目标项目目录执行，代码本身不是沙箱隔离。超时只能确认直接子进程的结果，不能保证测试产生的所有后台进程已退出；涉及后台服务时先核实后续接。`allowCheckOutput` 默认为 false，不把本地检查输出发送给模型。既有的 `ownedFiles` 也应列入 `inputFiles`，让模型看到完整上下文；新文件的父目录须先创建。

状态默认保存在 `<project>/.task/<taskId>/team.json`。模型调用、文件提案、备份和测试证据保存在状态旁的运行目录中；这些是机器本地数据，不应盲目提交或外发。部署、发布、生产写入等不放入普通代码检查命令。

当一次调用的请求预算不足以完成全部任务时，先查看状态，按执行器支持的累计预算参数续接；不重跑已成功且哈希匹配的任务。运行中断和未知副作用不能靠增大预算绕过。
