# Codex Worker for Antigravity

在 Antigravity App 聊天里把工作交给本机 Codex，提交后即可继续使用当前聊天。每个聊天有独立队列，默认同时运行 2 个任务。打开 **Codex Worker** 侧栏可查看任务活动、会话历史、文件变更和运行信息，也可以取消任务。

## 安装到 Windows

1. 准备好已登录的 Codex，并确认启动 Antigravity 的用户可以从 PATH 运行 `uv` 和 `uvx`。首次启动需要获取 Python 3.12 环境和锁定的 Python 依赖。插件已内置前端。
2. 将 `codex-worker-0.4.0.zip` 解压到 `%USERPROFILE%\.gemini\config\plugins`。解压后应能找到 `codex-worker\plugin.json`。从本仓库根目录安装时可用下方命令，升级已有插件时使用 `-Force` 覆盖旧版本文件。
3. 重新打开 Antigravity App，在聊天中提出任务。App 如显示工具授权提示，按需要单次允许。

```powershell
Expand-Archive -LiteralPath .\dist\codex-worker-0.4.0.zip -DestinationPath (Join-Path $env:USERPROFILE '.gemini\config\plugins')
```

可以先试一次只读委派，将示例目录换成实际存在的目录：

> 请用 Codex 只读检查 D:\Projects\Anti-Codex 的任务队列实现，找出写任务如何避免冲突。打开任务侧栏。

需要修改文件时，在聊天里给出允许修改的范围。需要接续上一轮时，可以说“用刚才的 Codex 会话继续”。也可提供在侧栏「运行信息」中显示的 Thread ID。

### 聊天设置

在侧栏的「设置」中选择默认模型、默认推理强度、运行时长上限和并发数，再点「保存设置」。模型右侧的刷新按钮会从本机 Codex 读取当前运行时返回的目录。选中目录内的模型后，推理强度仅列出该模型支持的档位，名称与档位文本沿用 Codex 返回值。选「自定义模型…」可以直接填写模型 ID。未收录的模型使用「自动」推理强度。

模型和推理强度的默认值用于新会话任务。调用方可以显式指定参数。恢复已有 Thread 时，省略模型和推理强度会沿用原生会话设置。并发可设为 1–8，调低时正在运行的任务可以继续。Worker 重启会清空聊天设置。

「历史」显示所选任务对应的 Codex 会话中截至该任务的可读轮次，可向前翻页。长消息默认折叠。「运行信息」在 Codex 上报且 Worker 能确认属于本次任务时显示输入、输出和合计 Token。

## 工具和任务行为

| 工具 | 用法 |
| --- | --- |
| `codex_run` | 传入指令及已存在的绝对工作目录，立即获得 Job ID。可指定标题、模型、推理强度、权限和超时。传入原生 `thread_id` 可继续上一次会话。 |
| `codex_list` | 查看本聊天的任务摘要，可传入 `concurrency` 调整并发数。 |
| `codex_result` | 读取输出、错误、文件变更和可用的本次 Token 用量。`wait_sec` 可等待最多 60 秒，`include_events` 可附上近期活动。 |
| `codex_history` | 供侧栏分页读取当前 Job 对应的会话历史。 |
| `codex_cancel` | 取消排队任务，或中断正在运行的原生 Turn。 |
| `codex_steer` | 给正在运行的 Turn 追加指令。若 30 秒内未收到确认，可查看原任务的活动；同一时间只发送一条待确认的指令。 |
| `codex_monitor` | 打开当前聊天的侧栏。任务页约每 5 秒从 Worker 内存读取快照，轮询不调用模型。 |
| `codex_settings` | 读取当前聊天的默认值。传入 `settings` 对象可同时保存 `model`、`effort`、`concurrency` 和 `default_timeout_sec`，模型和推理强度可用 `null` 交由 Codex 决定。 |
| `codex_models` | 通过本机选用的 Codex 运行时刷新模型目录。传入 `refresh: false` 只读本次运行的目录缓存。 |

默认权限为 `read-only`，编辑需显式选择 `workspace-write`。Worker 使用 Codex 的原生沙箱并拒绝提权请求。

### 长任务与断线恢复

任务提交时固定运行时长上限。单次调用可用 `timeout_sec` 覆盖聊天默认值，范围为 1–86,400 秒，初始默认值为 24 小时。从获得运行名额起计时，准备运行时最多 15 分钟，SDK 握手、建立会话和提交 Turn 各限 30 秒，所有阶段共用任务的总时限。Antigravity 使用宿主默认超时，连接和工具发现最多 5 分钟，一次工具调用最多 3 分钟。读取任务结果最多等待 60 秒，到时可凭同一 Job ID 再读。[Antigravity MCP 超时](https://antigravity.google/docs/mcp/#mcp-server-timeouts)

运行中的 Turn 连续 30 秒没有原生事件时，Worker 会查询 Codex 的会话状态。静默满 5 分钟且 Codex 仍报告活跃，侧栏会提示，可继续等待或取消。探测后再过 15 秒仍无应答或新活动，Worker 会清理原连接，按 Thread ID 和 Turn ID 核对原结果。旧版 CLI 缺少兼容的查询接口时，Worker 提示后继续等待原生事件，任务硬时限仍生效。

若显示“执行结果未确认”，先检查已有输出、文件变更及工作区，再决定是否续接。一个 Job 最多提交一次 Turn。若提交 Job 的 MCP 请求丢失应答，先用 `codex_list` 核对本聊天队列。

侧栏短暂断线时保留最后一次任务快照，按 1、2、4 秒间隔重试读取或连接。三次重试耗尽后可点“重新连接”。关闭侧栏后，已入队的任务在 Worker 中继续运行；Worker 进程重启时，凭原生 Thread ID 手动续接。[Antigravity 侧栏生命周期](https://antigravity.google/docs/mcp-apps/#antigravity-host-limits-and-notes)

在同一 Worker 进程里，同一 Git 工作树中的写任务串行执行。非 Git 目录按解析后的实际路径判断，父子目录的写任务也会串行。同一 Codex Thread 的多个 Turn 依次执行。独立的工作区和只读任务可并行。

Job 记录保存在内存中，每个聊天最多 32 条，整个进程最多 128 条。达到上限时优先淘汰最早结束的任务。每个任务最多保留最近 100 条活动和 100 条不同的文件变更，过长的最终答复保留首尾。文件摘要来自 Codex 的原生文件变更事件，通过 shell 写入的文件可能不出现在摘要中。重启会清空队列，已中断的任务不会自动重跑。原生会话由 Codex 保存，可凭 Thread ID 主动恢复。

## 运行时

插件通过 `uvx` 启动，使用官方 Python MCP SDK 2.3.0、Codex Python SDK 0.175.0 和 Codex App Server。启动器依次检测 PATH 中的 CLI 和 Windows 上 Codex Desktop 自带的 CLI。通过版本检查、SDK 握手和临时只读建会话的候选会被复用。都不兼容时，首次执行任务或刷新模型目录会通过 uv 安装与 SDK 同版本的原生运行时。依赖环境保存在 Antigravity 的插件数据目录中。Windows Worker 仅为自身的 Codex 进程设置 `features.prefer_mxc=true`。

## 构建与验证

从仓库根目录运行。前端使用原生 HTML、CSS、JavaScript 和官方 MCP Apps SDK，只有修改前端时才需要 pnpm 重建：

```powershell
pnpm --dir frontend install --frozen-lockfile
pnpm --dir frontend run build
node --test tests/test_panel_connection.mjs
uv run --no-project --python 3.12 python scripts/package_plugin.py
```

打包脚本生成 `dist/codex-worker-0.4.0.zip`，包含启动器、锁定依赖清单、Worker、预构建侧栏和 `codex-delegate` Skill。后端测试可以单独运行：

```powershell
uv sync --locked --project plugin/worker --python 3.12 --no-install-package openai-codex-cli-bin
uv run --project plugin/worker --no-sync python -m pytest -c plugin/worker/pyproject.toml tests
```

以下两项是独立的实机测试。第一项使用当前 Codex 登录，验证模型目录、聊天设置隔离和默认值生效，并在临时目录验证文件事件、会话恢复、运行中追加指令及取消。第二项使用独立缓存，测量从启动 uvx 到收到 MCP 握手回复的冷、热耗时。

```powershell
uv run --project plugin/worker --no-sync python tests/smoke_stdio.py
uv run --project plugin/worker --no-sync python tests/measure_startup.py
```

## Windows 实测

2026 年 12 月 10 日，在 Windows 11 和 Antigravity App 2.39.0 上，从发布包安装 0.2.0 后，App 使用已有 Codex 登录完成只读任务，侧栏显示了 `WORKER-READY`、Thread ID、Turn ID 和活动。使用本机兼容 CLI、已有 Python 3.12、空 uv 缓存及空插件数据目录，首次 MCP 握手耗时 6.89 秒，再次启动耗时 3.97 秒，均为单次测量。

在单独的回退测试中，两个并发请求共用一次 SDK 配套运行时安装。uv 报告首次下载和准备 Windows 包用时 7 分 37 秒。安装后，0.175.0 在只读、禁网的沙箱中执行 echo 成功。

通过正式 stdio 工具，在临时项目写入文件、读取原生文件变更事件，再恢复会话读回上一轮随机校验值。运行中追加指令和取消均通过。另一次测试先从宿主外确认 90 秒 PowerShell 命令正在执行，再断开已安装 Worker 的 stdio，0.70 秒内确认原进程退出。重新启动 Worker 后，队列为空，使用原 Thread ID 成功读回了中断前的校验值。
