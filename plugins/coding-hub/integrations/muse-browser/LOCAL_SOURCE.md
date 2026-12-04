# Muse 浏览器安全桥本地源

以下文件原样保留自本机使用的 `D:/工作区/ChatGPT/电脑和NAS调试/muse-chat-mcp-trial`。源目录复制时的 Git HEAD 为 `6c00e8cf1bf2fb6718740e0c20d3578fb4c47286`。安全入口、驱动和锁文件含复制时的本地版本，以下 SHA-256 对应实际复制内容。

| 文件 | SHA-256 |
| --- | --- |
| `workbuddy-muse-safe.mjs` | `2a8ff4f3740f0ab016450b261c3565a6a531a288ecbc53fcd7bd2a4983d3d072` |
| `muse-driver.mjs` | `bc41811015c4bed036042197e027c801d2955270c6f10eb1b6f81fb97d280523` |
| `package.json` | `6e98a7fe853ff36a8004d7379ed43160eb150a2172ffd68ca97172b79b6604a1` |
| `pnpm-lock.yaml` | `d844984911644483d85f7b5582fdc8fd670e0912ecabe4920dc1027efd8c533f` |
| `LICENSE` | `ae4ffa9dd45509ef421ddb29757b982479aa6da8a864d598ffb708d39ec2256d` |

在本目录运行 `pnpm install --frozen-lockfile` 恢复依赖。Coding Hub 使用 `node workbuddy-muse-safe.mjs` 运行独立 stdio 进程。源包清单中的通用 CLI 和 HTTP shim 命令属于原项目的其他入口，这里仅使用安全 stdio 入口。

浏览器数据目录、登录信息、本地应用配置、日志和 `node_modules` 保存在运行环境。
