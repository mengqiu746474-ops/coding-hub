# 实时项目与代理同步

Codex 适配器通过已安装的官方 `codex-app-tools` MCP 包装器读取现有桌面的状态。
它复用当前会话合法注入的本机连接，不创建另一份 app-server，也不要求修改 Hook 信任。
聊天和子代理状态约每 2 秒采集，侧栏项目名称约每 4 秒更新；控制台每 2 秒刷新。
源状态到页面通常有一轮采集加一轮页面刷新延迟。

`observe --execute` 默认启动 Codex、WorkBuddy、Claude Code 三个独立的后台单实例采集器。
可用 `--harness codex|workbuddy|claude-code` 选择来源。某个软件缺少连接不会阻止其他来源采集。
快照只含项目 ID/名称/目录、聊天标题、
父子 ID、角色、状态和模型记录，不保存正文、答案、preview、summary、凭据或管道环境值。
模型从持久化元数据取得时标为“配置记录”；有实际模型事件时才显示“实际模型”。

当前采集近期 50 个普通聊天及置顶项，活跃父聊天的每级近期子代理有每父 30 个、
全局 60 个上限，已知仍活跃的孩子优先复查。采集范围不是全量，因此完整性字段为 false，
指标显示 `≥N`；没有观测到正值时显示 `—`，不会凭部分采样认定整台电脑为零活跃。
页面同时显示实际因上限省略的候选数量。

12 秒没有有效状态即过期。慢轮次不能给旧状态续租；失败不会刷新心跳。
桌面应用关闭或连接失效后，连续失败达到上限会退出并回收自己的 MCP 子进程。
重启应用后，由新的 Codex 会话启动 `observe --execute` 重新交付当前合法连接。
自动团队技能及插件的团队执行/控制台入口已包含接入步骤。

更换 Codex 内的模型或子代理角色，不会改变聊天所属项目。更换软件时按独立 harness
隔离项目和线程身份，即使两个软件使用同样 ID 也不会混在一起。

## 软件来源与当前边界

| 软件 | 名称来源 | 运行状态来源 | 模型信息 |
|---|---|---|---|
| Codex | 当前桌面侧栏项目与聊天元数据 | 现有官方桌面连接，约 2 秒采集 | 持久化记录标为“配置记录”，不冒充每轮实际模型 |
| WorkBuddy | 本地数据库白名单中的真实 space 名称与可见会话标题 | 官方任务/工具/子代理 Hook 事件；独立检测软件运行状态 | 主模型以来源区分事件与配置；子代理缺少自身模型证据时未知 |
| Claude Code | 官方 Agent View 的工作目录，匹配已登记名称或目录名 | 官方 `claude agents --json` 的 busy / waiting / idle | 当前接口未提供时保留未知 |

“软件实时连接”面板分别显示已连接、未运行、未安装、接口未接通或采集错误。
WorkBuddy 的数据库 `active` 只用于筛选有效项目，不代表任务正在运行。
Claude Code 需要本机安装支持 Agent View 的官方客户端；没有客户端时只显示“未安装”，
采集器不会自动安装软件、发起任务或修改认证。

## WorkBuddy 事件接线

`workbuddy_hook.py` 使用官方 `UserPromptSubmit`、`PreToolUse`、`PostToolUse`、
`Stop`、`StopFailure`、`SessionEnd`、`SubagentStart`、`SubagentStop` 八个事件。
命令入口只在本机瞬时解析 stdin，立即投影身份、父子关系、状态、模型及轮次等白名单，
不保存 prompt、tool_input、tool_response 或 last_assistant_message，也不打印事件内容。
钩子错误不会阻断用户任务。每个子代理单独登记，缺少自身模型证据时不借用主代理模型。

任务开始与工具事件提供 12 秒事件租约；轮询不会延长旧事件的有效期。
明确带旧轮次的迟到结束事件不会覆盖新轮次。没有可靠轮次的结束事件不强行匹配，
没有后续事件时自动过期为未知；长时间推理或工具执行期间也可能暂时未知。
这些数量表示观测下限，不能视为 WorkBuddy 所有任务的完整实时清单。

官方设置文件为 WorkBuddy 配置目录中的 `settings.json`。在已授权的本机接入中，
可运行以下命令合并 Hook；安装器保留原有字段和 Hook，先备份再替换，重复执行幂等：

```powershell
python skills/task-model-routing/scripts/workbuddy_hook.py install `
  --settings "$env:USERPROFILE/.workbuddy/settings.json" `
  --state-dir "$env:CODEX_HOME/coding-hub"
```

`--state-dir` 必须使用控制台实际显示的状态目录；`CODEX_HOME` 未设置时不要照抄该示例。
备份留在原 WorkBuddy 配置目录，不复制进仓库。配置完成与真实事件已触发分别验证；
尚未收到新任务事件时，页面保持“未取得实时状态”。不通过发送测试聊天冒充现场验收。

其他软件通过 `POST /api/host-snapshots`（本机管理令牌保护），或本地
`host_state.write_snapshot(state_dir, payload)` 上报同一白名单格式：

```json
{
  "harness": "workbuddy",
  "scope": "selected",
  "complete": false,
  "projects": [{"id": "project-id", "name": "该软件中的项目名", "path": "C:/project"}],
  "threads": [{"id": "chat-id", "projectId": "project-id", "title": "任务名称", "status": "active"}]
}
```

该接口也可供其他软件的采集插件使用。接口可用、软件已安装与真实状态已接通分别验证；
未取得实时状态的软件不会显示为已连接，历史任务不会计入实时活跃数量。

8766 旧入口仍在运行时，重新加载页面会从同源公开指针获取最新本机入口并探测跳转。
指针不含管理令牌，仅允许 `http://127.0.0.1:<port>/`，不可达时保留原页面。
