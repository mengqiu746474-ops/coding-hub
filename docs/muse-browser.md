# Muse 浏览器通道

在控制台的 Muse 浏览器设置中保存浏览器和调试端口，再点「唤醒浏览器」。默认端口为 `9222`。可以使用系统默认的 Chrome 或 Edge，也可以直接选 Chrome 或 Edge。

- 端口上已有可用的 Chrome 或 Edge 调试浏览器时，控制台复用现有 Muse 标签。没有 Muse 标签时，唤醒会打开固定页面 `https://muse.ai/`。
- 端口空闲时，唤醒会打开独立调试窗口。Coding Hub 为每组浏览器和端口保留持久 profile。首次使用该 profile 时在 Muse 页面完成登录，后续唤醒可沿用该登录。更换浏览器或端口会使用对应的独立 profile。
- 其他进程占用端口时，控制台会显示冲突。普通方式打开的浏览器需要启用 CDP 才能接入此通道。

控制台读取状态时只查询本机调试端口和安全桥的 `muse_status`。状态显示登录和输入框就绪情况，浏览器地址、标题、标签清单和回复留在运行端。唤醒只打开页面或启动浏览器。Muse 云端文本接口和媒体路由分别使用各自的配置。

## 端口生效范围

Coding Hub 的独立浏览器委派读取运行状态目录中的 `muse-browser-settings.json`，以 `http://127.0.0.1:<port>` 连接。显式使用 `model-router.py execute --muse-browser` 可选择此通道，同时须满足现有 Muse 授权参数。此前使用 `--muse-mcp-script` 指向 `workbuddy-muse-safe.mjs` 的调用也读取同一端口。

控制台显示的 `bridge.routedPort` 是 Coding Hub 下次独立连接使用的端口。`bridge.configuredPort` 是 Codex 配置文件中 `muse-browser-safe` 的端口。`bridge.portApplied` 表示这两个值相同。Codex 当前会话已启动的 MCP 进程继续使用它启动时的配置。

安全桥源在 [仓库集成目录](../plugins/coding-hub/integrations/muse-browser/LOCAL_SOURCE.md)。当仓库副本依赖已恢复时，Coding Hub 优先使用它，也可以复用本机配置的安全桥入口。

## 控制台接口

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/api/muse-browser` | 只读返回设置、就绪状态与端口关联。 |
| POST | `/api/muse-browser/settings` | 使用控制台令牌保存 `port` 和 `browser`。 |
| POST | `/api/muse-browser/wake` | 使用控制台令牌唤醒，空请求体沿用已保存设置。 |

端口须为 1024 到 65535 的整数，并避开当前控制台端口。浏览器值可为 `default`、`chrome` 或 `edge`。
