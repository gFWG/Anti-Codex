<div align="center">
  <img src="plugin/assets/logo.webp" alt="Codex Worker Logo" width="88" />
  <h1>Codex Worker for Antigravity</h1>
  <p>在 Antigravity App 聊天中将编程、调研与代码审查任务异步委派给本机 Codex，并通过独立侧栏实时跟踪进度、文件变更、Diff 与会话历史。</p>

  <p>
    <a href="https://github.com/gFWG/Anti-Codex/releases/latest"><img src="https://img.shields.io/badge/release-v1.0.1-2563eb" alt="Release v1.0.1" /></a>
    <img src="https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20(Apple%20Silicon)-0ea5e9" alt="Platform Windows and macOS (Apple Silicon)" />
    <img src="https://img.shields.io/badge/python-%3E%3D3.12-3776ab" alt="Python >=3.12" />
    <img src="https://img.shields.io/badge/MCP_SDK-2.3.0-16a34a" alt="MCP SDK 2.3.0" />
    <img src="https://img.shields.io/badge/Codex_SDK-0.175.0-6366f1" alt="Codex SDK 0.175.0" />
    <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green" alt="License MIT" /></a>
  </p>
</div>

---

## 简介

**Codex Worker** 是面向 [Antigravity App](https://antigravity.google/) 的本地 MCP 插件。在对话中把任务交给本机 Codex 后，无需阻塞等待即可继续使用当前聊天。每个聊天拥有独立的任务队列（默认并发 2，可配置 1–8），并配有基于官方 MCP Apps SDK 构建的 **Codex Worker** 侧栏面板。

> 完整的随包用户手册见 [plugin/README.md](plugin/README.md)。

## 核心特性

- **异步委派与独立队列**：任务提交后立即返回 Job ID，也支持通过 `wait_sec`（0–120s）同步等待短任务完成。每个聊天维护独立队列，并发数可在 1–8 之间调整。
- **原生只读代码审查**：内置 `codex_review`（基于 `review/start`），支持 `uncommitted_changes`、`base_branch`、`commit` 和 `custom` 四种审查目标。
- **会话恢复、分叉与临时会话**：
  - 支持通过 `thread_id` 续接历史会话，或通过 `fork_thread_id` 分叉独立线程并行探索。
  - 支持临时会话（`ephemeral`）：运行中写入 `state.db` 以支持崩溃重启告警，进入终态后即刻清理出数据库（阅后即焚，当前进程内仍可读取）。
  - 兼容时自动启用 `--session-source exec`，使常规 Worker 会话不会污染 Codex 桌面端历史列表，同时保留完整恢复、分叉与历史能力。
- **结构化输出与本地图片**：`codex_run` 支持 `output_schema`（JSON Schema 约束输出）和 `images`（最多 8 张本地图片绝对路径）。
- **实时侧栏面板（MCP App）**：
  - **任务**：按「运行中 → 已完成 → 失败 / 其他终态」分组排序，支持取消、单条删除以及一键清理本聊天已结束任务。
  - **活动**：单行紧凑命令流（脉冲运行态、成功/失败状态点与退出码），长列表自动省略中间条目。
  - **历史与 Diff**：分页浏览 Codex 会话可读轮次，下方提供可折叠的「变更范围」卡片（逐文件 `+added/-removed` 统计）与按需加载的单文件 Diff 预览。
  - **运行信息**：实时与终态 Token 用量、任务类型、分叉来源 Thread、服务档位、图片数、命令数及回填后的实际模型与推理强度。
  - **设置与维护**：聊天级配置默认模型、推理强度、服务档位、默认沙箱、超时上限、并发数与临时会话策略；底部提供「清理本地缓存」与「清理全部历史记录」两个独立维护动作。
- **安全与可靠**：
  - 默认 `read-only` 沙箱，显式指定 `workspace-write` 才允许编辑，且拒绝提权请求。
  - 同一 Git 工作树（或非 Git 父子目录）的写任务自动串行执行；同一 Thread 的多个 Turn 依次执行；独立工作区与只读任务并行执行。
  - 支持长任务静默探测（30s 无事件主动查询状态，5 分钟静默提示）、硬超时与 Worker 重启后标记 `interrupted`（绝不自动重跑）。

## 环境要求

- **操作系统**：Windows、macOS（Apple Silicon / `arm64`，暂不针对 Intel Mac 预置预编译依赖；支持检测 `PATH` 中的 Codex CLI 以及 Codex Desktop 自带 CLI）
- **宿主应用**：Antigravity App
- **前置工具**：
  - 已在运行 Antigravity App 的同一系统账户下登录 Codex
  - `uv` 已加入 `PATH`（macOS 启动器还会补充检索 `/opt/homebrew/bin`、`/usr/local/bin`、`~/.local/bin`、`~/.cargo/bin`；首次启动时由 `uv` 自动准备 Python 3.12 与锁定依赖）
  - 仅在修改前端源码时需要 `pnpm` 和 Node.js

## 安装与升级

### 方式一：通过 Antigravity CLI 安装（推荐）

1. 前往 [Releases](https://github.com/gFWG/Anti-Codex/releases/latest) 下载最新的 `codex-worker-1.0.1.zip` 并解压到临时目录。
2. 在解压目录中运行（目标目录应包含 `plugin.json`）：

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

### 方式二：手动安装到桌面 App

将解压出的整个 `codex-worker` 目录复制到：

- Windows：`%USERPROFILE%\.gemini\config\plugins\`
- macOS：`~/.gemini/config/plugins/`

重启 Antigravity App，即可在 **Customizations → Installed** 中看到 **Codex Worker**。[官方安装说明](https://antigravity.google/docs/plugins/#manual-plugin-installation)

### 手动升级

1. 等待所有运行中的 Codex 任务结束。
2. 关闭 Antigravity App。
3. 使用新版本解压出的 `codex-worker` 目录整体替换旧目录。
4. 重新打开 Antigravity App。

## 快速上手

安装后，在 Antigravity App 聊天中直接尝试一次只读委派（可将路径替换为你自己的项目目录）：

> 请用 Codex 只读检查 D:\Projects\Anti-Codex 的任务队列实现，找出写任务如何避免冲突。打开任务侧栏。

- **修改文件**：在指令中明确允许修改的范围。
- **续接会话**：说“用刚才的 Codex 会话继续”，或直接提供侧栏「运行信息」中的 `Thread ID`。
- **调整默认值**：打开侧栏「设置」页面配置模型、推理强度、并发数、默认沙箱、超时和临时会话策略，然后点击「保存设置」。

## MCP 工具一览

| 工具 | 说明 |
| --- | --- |
| `codex_run` | 提交或续接 Codex 任务；支持 `thread_id`、`fork_thread_id`、`ephemeral`、`sandbox`、`timeout_sec`、`wait_sec`（0–120s）、`output_schema` 和 `images`（最多 8 张）。 |
| `codex_review` | 原生只读代码审查（`review/start`），支持 `uncommitted_changes`、`base_branch`、`commit` 和 `custom` 目标；默认按 `review_ephemeral` 不落盘，不支持 `codex_steer`。 |
| `codex_list` | 只读查询本聊天任务摘要与并发数；支持按 `statuses`、`job_kind` 过滤及 `order`、`offset`、`limit` 排序切片。 |
| `codex_result` | 查询单个（`job_id`）或多个（`job_ids`）任务结果，最多等待 120s；单任务支持 `include_events`、`since_event_index`、`tail_events`、`include_diff` 与 `include_commands`。 |
| `codex_history` | 供侧栏分页读取指定 Job 对应的会话历史。 |
| `codex_diff` | 供侧栏按需分块读取指定 Job 的 unified diff 预览。 |
| `codex_delete_jobs` | 供侧栏删除单条已结束任务记录或清理本聊天全部已结束任务（不影响工作区与底层 Codex 会话）。 |
| `codex_cleanup` | 供侧栏设置页执行本地缓存清理（`cache`）或跨聊天已结束历史清理（`history`），均保留活跃任务与聊天设置。 |
| `codex_cancel` | 取消单个（`job_id`）或批量（`job_ids`）排队/运行中任务；单任务对终态幂等并返回 `cancelled` / `already_terminal`。 |
| `codex_steer` | 向运行中的原生 `turn` 任务追加指令（同时仅允许一条待确认指令，30s 确认超时）。 |
| `codex_monitor` | 打开或刷新当前聊天的侧栏面板（`aux_pane`），返回摘要文本与队列快照。 |
| `codex_settings` | 读取或部分更新当前聊天默认设置（`model`、`effort`、`service_tier`、`default_sandbox`、`default_ephemeral`、`review_ephemeral`、`concurrency`、`default_timeout_sec`），并返回实际生效值。 |
| `codex_models` | 通过本机 Codex 运行时刷新或读取缓存的模型目录与支持的推理强度。 |

## 目录结构

```text
Anti-Codex/
├── frontend/                   # 侧栏前端源码（原生 HTML/CSS/JS + @modelcontextprotocol/ext-apps）
│   ├── connection.mjs          # 侧栏连接、重试与生命周期管理
│   ├── panel.js                # 侧栏主逻辑
│   ├── view-helpers.mjs        # 视图分组排序与渲染辅助函数
│   └── package.json            # esbuild 构建配置
├── plugin/                     # 可直接打包安装的插件目录
│   ├── assets/logo.webp        # 插件图标
│   ├── mcp_config.json         # Antigravity MCP 启动配置
│   ├── plugin.json             # 插件清单（含版本号与推荐提示词）
│   ├── README.md               # 随发布包提供的使用说明
│   ├── scripts/launch.py       # 环境探测、uv 依赖准备与 MCP 启动器
│   ├── skills/codex-delegate/  # 指导 Agent 调用工具的 Skill
│   └── worker/                 # Python 后端（MCP Server、队列、持久化、历史与运行时）
│       ├── codex_worker/
│       ├── pyproject.toml
│       └── uv.lock
├── scripts/
│   └── package_plugin.py       # 构建 dist/codex-worker-<version>.zip 的打包脚本
└── tests/                      # 单元、前端连接与 stdio 集成/基准测试
```

## 构建与验证

以下命令均从仓库根目录运行。前端已预构建为 `plugin/worker/codex_worker/panel.bundle.js`，仅在修改前端时需要执行 `pnpm` 重建：

```powershell
# 1. 前端构建与测试（仅修改前端时需要）
pnpm --dir frontend install --frozen-lockfile
pnpm --dir frontend run build
node --test tests/test_panel_connection.mjs

# 2. 插件校验与打包（生成 dist/codex-worker-1.0.1.zip）
agy plugin validate --strict ./plugin
uv run --no-project --python 3.12 python scripts/package_plugin.py
agy plugin validate --strict ./dist/codex-worker-1.0.1.zip
```

后端单元测试：

```powershell
uv sync --locked --project plugin/worker --python 3.12 --no-install-package openai-codex-cli-bin
uv run --project plugin/worker --no-sync python -m pytest -c plugin/worker/pyproject.toml tests
```

MCP 启动命令、工具发现与侧栏资源验证：

```powershell
uv run --project plugin/worker --no-sync python tests/smoke_stdio.py --discovery-only
```

实机端到端验证与启动耗时测量（使用当前 Codex 登录与独立缓存）：

```powershell
uv run --project plugin/worker --no-sync python tests/smoke_stdio.py
uv run --project plugin/worker --no-sync python tests/measure_startup.py
```

## 运行时与存储说明

- **依赖版本**：官方 Python MCP SDK `2.3.0`、Codex Python SDK `0.175.0` 和 Codex App Server。
- **CLI 自动探测**：启动器依次探测 `PATH` 中的 Codex CLI（macOS 还会补充检索 Homebrew、`~/.local/bin` 和 `~/.cargo/bin`）以及 Codex Desktop 自带 CLI（Windows 通过 Appx 探测 `codex.exe`，macOS 探测 `/Applications/Codex.app` 与 `~/Applications/Codex.app`），验证版本、SDK 握手和临时只读建会话通过后复用；若均不兼容，则在首次执行任务或刷新模型目录时通过 `uv` 安装与 SDK 同版本的原生运行时。
- **本地存储**：轻量 Job 索引与聊天设置存储在 Antigravity 插件数据目录的 `state.db` 中（每聊天最多保留 32 条、进程最多 128 条；提示词原文、完整输出、Diff、活动与命令明细仅存内存）。回退运行时缓存按 `runtime-<sdk_version>-<platform>-<arch>` 分目录隔离，避免混用架构不兼容的二进制。
- **平台特性**：Windows Worker 仅为自身拉起的 Codex 进程设置 `features.prefer_mxc=true`，并使用 Job Object 确保进程树随父进程退出；macOS 使用 `os.execve` 原地替换启动器进程以直达信号，并通过进程组（`os.killpg`）清理子进程树，同时通过 `F_GETPATH` 规范化 APFS 大小写路径以保障写任务互斥。
- **超时边界**：任务默认硬时限 24 小时（可按调用在 `1–86,400` 秒覆盖）；Antigravity 宿主默认连接/发现超时 5 分钟、单次工具调用超时 3 分钟，因此 `wait_sec` 上限为 120 秒。[Antigravity MCP 超时文档](https://antigravity.google/docs/mcp/#mcp-server-timeouts)

## Windows 实测记录

以下为早期版本（`0.2.0`）在 Windows 11 + Antigravity App 2.39.0 上的单次实测记录，供参考：

- 从发布包安装后，使用已有 Codex 登录完成只读任务，侧栏正常显示 `WORKER-READY`、Thread ID、Turn ID 和活动记录。
- 在空 `uv` 缓存、空插件数据目录及本机兼容 CLI 条件下，首次 MCP 握手耗时 **6.89 秒**，再次启动耗时 **3.97 秒**。
- 在回退安装测试中，两个并发请求共用一次 SDK 配套运行时安装，首次下载准备 Windows 包用时 7 分 37 秒；安装后 `0.175.0` 在只读、禁网沙箱中执行 `echo` 成功。
- 正式 stdio 工具实测通过临时目录写入文件、原生文件变更事件读取、恢复会话读回校验值、运行中追加指令及取消；断开 stdio 后 0.70 秒内确认原 90 秒 PowerShell 子进程退出，重启后队列为空且可用原 Thread ID 读回中断前的校验值。

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
