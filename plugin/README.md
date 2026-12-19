# Codex Worker for Antigravity

在 Antigravity App 聊天里把工作交给本机 Codex，提交后即可继续使用当前聊天。每个聊天有独立队列，默认同时运行 2 个任务。打开 **Codex Worker** 侧栏可查看任务活动、会话历史、文件变更和运行信息，支持按状态分类排序（运行中、已完成、失败）、取消或删除任务记录，以及一键清理本聊天已结束任务。

## 安装到 Windows / macOS (Apple Silicon)

先用运行 Antigravity App 的系统账户登录 Codex，并确认 App 可以访问 `uv`（macOS 启动器还会补充检索 `/opt/homebrew/bin`、`/usr/local/bin`、`~/.local/bin`、`~/.cargo/bin`）。首次启动由 uv 准备 Python 3.12 和锁定依赖，侧栏已随包提供。macOS 目前仅面向 Apple Silicon（`arm64`）。

将发布包解压到临时目录，然后用 Antigravity CLI 安装其中包含 `plugin.json` 的目录。例如，在解压目录中运行：

Windows (PowerShell)：

```powershell
agy plugin install .\codex-worker
agy plugin list
```

macOS (zsh / bash)：

```bash
agy plugin install ./codex-worker
agy plugin list
```

仅使用桌面 App 时，也可以将解压出的整个 `codex-worker` 目录放入：

- Windows：`%USERPROFILE%\.gemini\config\plugins\`
- macOS：`~/.gemini/config/plugins/`

手动升级时，先等运行中的任务完成，再关闭 App 并用新版目录整体替换旧目录。重新打开 App，在 Customizations → Installed 中找到 **Codex Worker**。[官方安装说明](https://antigravity.google/docs/plugins/#manual-plugin-installation)

可以先试一次只读委派，将示例目录换成实际存在的目录：

> 请用 Codex 只读检查 D:\Projects\Anti-Codex 的任务队列实现，找出写任务如何避免冲突。打开任务侧栏。

需要修改文件时，在聊天里给出允许修改的范围。需要接续上一轮时，可以说“用刚才的 Codex 会话继续”。也可提供在侧栏「运行信息」中显示的 Thread ID。

### 聊天设置

在侧栏的「设置」中选择默认模型、默认推理强度、服务档位、默认沙箱、运行时长上限、并发数与会话留档策略（普通任务临时会话 / 代码审查保留会话），再点「保存设置」。模型右侧的刷新按钮会从本机 Codex 读取当前运行时返回的目录。选中目录内的模型后，推理强度仅列出该模型支持的档位，名称与档位文本沿用 Codex 返回值。选「自定义模型…」可以直接填写模型 ID。未收录的模型使用「自动」推理强度。

模型、推理强度与服务档位的默认值用于新会话任务，调用方可以显式指定参数；恢复已有 Thread 时，省略模型和推理强度会沿用原生会话设置。默认沙箱用于 `codex_run` 省略 `sandbox` 时的默认值（`codex_review` 始终为 `read-only`）。`default_ephemeral` 控制新普通任务是否默认不落盘（续接已有 `thread_id` 时仍为非临时），`review_ephemeral` 控制未指定 `thread_id` 时 `codex_review` 是否默认不留档。并发可设为 1–8，调低时正在运行的任务可以继续。聊天设置保存在插件数据目录中，Worker 重启后仍保留。设置页底部还提供两个独立图标按钮：分别用于**清理本地缓存**（内存游标/模型缓存、旧版运行时残留与损坏备份，并整理数据库）和**清理全部历史记录**（移除所有聊天的已结束任务索引，保留活跃任务与聊天设置；不同于任务页顶部仅清理当前聊天的按钮）。

「活动」以紧凑单行展示每条执行命令（运行中带脉冲点、成功完成带绿点、失败带红点与退出码，每条命令只占一行且不再展示时间），最多展示前 4 条与最近 6 条记录，中间省略的条目会以省略行提示。「历史」显示所选任务对应的 Codex 会话中截至该任务的可读轮次，可向前翻页，长消息默认折叠（临时会话仅展示本次内存记录，卡片边框以粗虚线区分）；下方以可折叠的「变更范围」卡片展示相对路径、文件类型图标与逐文件 `+added/-removed` 统计，超过 5 个文件时默认折叠，点击存在 Diff 的文件行可按需展开单文件 Diff 预览。「运行信息」在任务运行中实时展示当前已上报的 Token 用量，完成后保留本次调用的输入、输出和合计 Token，并按需展示任务类型、分叉来源 Thread、服务档位、附带图片数、执行命令数及自动回填的实际模型与推理强度。

## 工具和任务行为

| 工具 | 用法 |
| --- | --- |
| `codex_run` | 传入指令及已存在的绝对工作目录，默认立即返回 Job ID。可指定标题、模型、任意模型支持的推理强度（如 `persistent`）、权限（省略时遵循聊天 `default_sandbox`）、硬超时 `timeout_sec`、`output_schema`（JSON Schema 约束最终输出）和 `images`（最多 8 张本机图片绝对路径）；传入 `wait_sec`（0–120 秒）可同步等待短任务完成，超时未完则返回运行中详情且不会取消后台任务。传入原生 `thread_id` 可继续上一次会话，传入 `fork_thread_id` 可从已有会话分叉出独立线程并行探索（两者互斥）；设置 `ephemeral: true` 可创建不落盘的临时会话（省略时新建/分叉遵循聊天 `default_ephemeral`）。 |
| `codex_review` | 专职只读原生代码审查（`review/start`），支持 `uncommitted_changes`（无需额外目标参数）、`base_branch`（必填 `branch`）、`commit`（必填 `sha`，可选 `commit_title`）和 `custom`（必填 `instructions`）四种审查目标，同样支持 `wait_sec`、`thread_id` 与队列并发。未指定 `thread_id` 时遵循聊天 `review_ephemeral`（默认 `true`，传 `ephemeral: false` 或关闭聊天“代码审查临时会话”可保留会话供后续续聊或分叉）；不支持 `codex_steer`，`token_usage` 可能为 `null`。 |
| `codex_list` | 只读查看本聊天的任务摘要（含 `resumable`、实时 `token_usage`、健康状态 `health` 与活跃任务 `last_activity_age_sec`），返回当前 `concurrency` 与 `jobs`，不会唤起侧栏。支持可选的 `statuses`、`job_kind` 过滤与 `order`、`offset`、`limit` 排序切片。 |
| `codex_result` | 传入单个 `job_id` 或多个 `job_ids`（二选一），等待并读取输出、错误、文件变更（含增删行数）、`has_diff`、`has_shell_commands`、`command_count`、`resumable`、`last_activity_age_sec` 及 Token 用量。`wait_sec` 支持最多 120 秒；传入 `job_ids` 时任一任务完成即刻返回 `ready` 与 `pending`。`include_events`（附带 `events`、`next_event_index` 与 `events_omitted`）、`since_event_index`（配合 `next_event_index` 增量拉取）、`tail_events`、`include_diff`、`include_commands`（增量事件及 diff/命令仅限单任务，支持识别常见 PowerShell 与 POSIX shell（`zsh`/`bash`/`sh`/`dash`）包装的读取/列目录/搜索动作）可按需开启。`status`、`health`（`normal`/`retrying`/`quiet`/`checking`）与 `job_kind` 为英文枚举，`activity` 与事件文本为中文界面提示。 |
| `codex_history` | 供侧栏分页读取当前 Job 对应的会话历史。 |
| `codex_diff` | 供侧栏按需分块读取当前 Job 记录的 unified diff 预览。 |
| `codex_delete_jobs` | 供侧栏删除单条已结束任务记录或清理本聊天全部已结束任务（仅移除 Worker 记录，不删除工作区或底层 Codex 会话）。 |
| `codex_cleanup` | 供侧栏设置页执行本地缓存清理（`cache`）或跨聊天已结束历史记录清理（`history`），均保留活跃任务与聊天设置。 |
| `codex_cancel` | 传入单个 `job_id` 或多个 `job_ids`（二选一），取消排队任务或中断正在运行的原生 Turn。单任务模式对已结束任务幂等，额外返回 `cancelled` 与 `already_terminal` 布尔标记；批量模式并发中断并返回 `cancelled` 与 `already_terminal` 列表。 |
| `codex_steer` | 给正在运行的原生 Turn 追加指令。若 30 秒内未收到确认，可查看原任务的活动；同一时间只发送一条待确认的指令，原生审查任务不支持此操作。 |
| `codex_monitor` | 打开或刷新当前聊天的侧栏（`aux_pane`），返回摘要文本（`content`）与队列快照（`structuredContent`）。任务页约每 5 秒从 Worker 内存读取快照，轮询不调用模型。 |
| `codex_settings` | 读取或部分更新当前聊天的默认值（`model`、`effort`、`service_tier`、`default_sandbox`、`default_ephemeral`、`review_ephemeral`、`concurrency`、`default_timeout_sec`；省略字段保持不变，`model`、`effort` 和 `service_tier` 可传 `null` 交由 Codex 决定），并始终附带实际生效的 `effective_model`、`effective_effort` 与 `effective_service_tier`。 |
| `codex_models` | 通过本机选用的 Codex 运行时刷新模型目录。传入 `refresh: false` 只读本次运行的目录缓存，返回值包含 `cached` 布尔字段标识是否已加载过目录。 |

默认权限为 `read-only`，编辑需显式选择 `workspace-write`。Worker 使用 Codex 的原生沙箱并拒绝提权请求。

### 长任务与断线恢复

任务提交时固定运行时长上限。单次调用可用 `timeout_sec` 覆盖聊天默认值，范围为 1–86,400 秒，初始默认值为 24 小时。从获得运行名额起计时，准备运行时最多 15 分钟，SDK 握手、建立会话和提交 Turn 各限 30 秒，所有阶段共用任务的总时限。Antigravity 使用宿主默认超时，连接和工具发现最多 5 分钟，一次工具调用最多 3 分钟。`codex_run` 与 `codex_result` 的 `wait_sec` 最多等待 120 秒，到时可凭同一 Job ID 再读或等待。[Antigravity MCP 超时](https://antigravity.google/docs/mcp/#mcp-server-timeouts)

运行中的 Turn 连续 30 秒没有原生事件时，Worker 会查询 Codex 的会话状态。静默满 5 分钟且 Codex 仍报告活跃，侧栏会提示，可继续等待或取消。探测后再过 15 秒仍无应答或新活动，Worker 会清理原连接，按 Thread ID 和 Turn ID 核对原结果。旧版 CLI 缺少兼容的查询接口时，Worker 提示后继续等待原生事件，任务硬时限仍生效。

若显示“执行结果未确认”，先检查已有输出、文件变更及工作区，再决定是否续接。一个 Job 最多提交一次 Turn。若提交 Job 的 MCP 请求丢失应答，先用 `codex_list` 核对本聊天队列。

侧栏短暂断线时保留最后一次任务快照，按 1、2、4 秒间隔重试读取或连接。三次重试耗尽后可点“重新连接”。关闭侧栏后，已入队的任务在 Worker 中继续运行；Worker 进程重启时，凭原生 Thread ID 手动续接。[Antigravity 侧栏生命周期](https://antigravity.google/docs/mcp-apps/#antigravity-host-limits-and-notes)

在同一 Worker 进程里，同一 Git 工作树中的写任务串行执行。非 Git 目录按解析后的实际路径判断，父子目录的写任务也会串行。同一 Codex Thread 的多个 Turn 依次执行。独立的工作区和只读任务可并行。

Job 轻量索引（任务状态、`job_kind`、`ephemeral`、`forked_from_thread_id`、`thread_id`、`turn_id`、文件变更列表、命令计数及终态 Token 用量）与聊天设置实时保存在插件数据目录的 `state.db` 中，每个聊天最多 32 条，整个进程最多 128 条；提示词原文、完整输出、Diff、活动事件与命令明细仅保留在内存中。临时会话（`ephemeral`）在结束前会写入 `state.db` 以支持崩溃重启时保留中断告警，一旦进入终态即从 `state.db` 移除（纯阅后即焚：当次进程内存中仍可完整读取，Worker 重启后自动清除）。达到上限时优先淘汰最早结束的临时任务，再淘汰最早结束的持久化任务。每个任务最多保留最近 100 条活动和 100 条不同的文件变更，过长的最终答复保留首尾。文件摘要来自 Codex 的原生文件变更事件，通过 shell 写入的文件可能不出现在摘要中。Worker 进程重启后，未完成的任务会自动标记为 `interrupted` 并保留 `thread_id`（绝不自动重跑），先检查工作区与「历史」页，再凭 Thread ID 主动续接（临时会话任务重启后不可恢复）。

## 运行时

宿主通过 `uv` 运行插件内的启动脚本，使用官方 Python MCP SDK 2.3.0、Codex Python SDK 0.175.0 和 Codex App Server。启动器依次检测 PATH 中的 CLI（macOS 还会补充检索 Homebrew、`~/.local/bin` 和 `~/.cargo/bin`）以及 Codex Desktop 自带的 CLI（Windows 通过 Appx 探测 `codex.exe`，macOS 探测 `/Applications/Codex.app` 与 `~/Applications/Codex.app`）。通过版本检查、SDK 握手和临时只读建会话的候选会被复用，并优先探测开启 `--session-source exec`（不兼容旧版时自动回退默认启动），使常规 Worker 会话从 Codex 桌面端历史列表隐身且保留完整恢复、分叉与历史能力。都不兼容时，首次执行任务或刷新模型目录会通过 uv 安装与 SDK 同版本的原生运行时（按平台与 CPU 架构分目录缓存）。依赖环境保存在 Antigravity 的插件数据目录中。Windows Worker 仅为自身的 Codex 进程设置 `features.prefer_mxc=true` 并使用 Job Object 清理进程树；macOS 使用 `os.execve` 直达信号并通过进程组（`os.killpg`）清理子进程树。
