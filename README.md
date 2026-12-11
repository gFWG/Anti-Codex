# Codex Worker for Antigravity

在 Antigravity App 聊天里把工作交给本机 Codex，提交后即可继续使用当前聊天。每个聊天有独立队列，默认同时运行 2 个任务。打开 **Codex Worker** 侧栏可查看任务活动、会话历史、文件变更和运行信息，也可以取消任务。

安装、升级、工具用法和运行时要求见[插件使用说明](plugin/README.md)。该说明随发布包提供。

## 构建与验证

从仓库根目录运行。前端使用原生 HTML、CSS、JavaScript 和官方 MCP Apps SDK，只有修改前端时才需要 pnpm 重建：

```powershell
pnpm --dir frontend install --frozen-lockfile
pnpm --dir frontend run build
node --test tests/test_panel_connection.mjs
agy plugin validate --strict ./plugin
uv run --no-project --python 3.12 python scripts/package_plugin.py
agy plugin validate --strict ./dist/codex-worker-0.4.1.zip
```

打包脚本生成 `dist/codex-worker-0.4.1.zip`，包含启动器、锁定依赖清单、Worker、预构建侧栏和 `codex-delegate` Skill。后端测试可以单独运行：

```powershell
uv sync --locked --project plugin/worker --python 3.12 --no-install-package openai-codex-cli-bin
uv run --project plugin/worker --no-sync python -m pytest -c plugin/worker/pyproject.toml tests
```

可先验证实际 MCP 启动命令、工具发现和侧栏资源：

```powershell
uv run --project plugin/worker --no-sync python tests/smoke_stdio.py --discovery-only
```

以下两项是独立的实机测试。第一项使用当前 Codex 登录，验证模型目录、聊天设置隔离和默认值生效，并在临时目录验证文件事件、会话恢复、运行中追加指令及取消。第二项使用独立缓存，测量从启动 uv 到收到 MCP 握手回复的冷、热耗时。

```powershell
uv run --project plugin/worker --no-sync python tests/smoke_stdio.py
uv run --project plugin/worker --no-sync python tests/measure_startup.py
```

## Windows 实测

2026 年 12 月 10 日，在 Windows 11 和 Antigravity App 2.39.0 上，从发布包安装 0.2.0 后，App 使用已有 Codex 登录完成只读任务，侧栏显示了 `WORKER-READY`、Thread ID、Turn ID 和活动。使用本机兼容 CLI、已有 Python 3.12、空 uv 缓存及空插件数据目录，首次 MCP 握手耗时 6.89 秒，再次启动耗时 3.97 秒，均为单次测量。

在单独的回退测试中，两个并发请求共用一次 SDK 配套运行时安装。uv 报告首次下载和准备 Windows 包用时 7 分 37 秒。安装后，0.175.0 在只读、禁网的沙箱中执行 echo 成功。

通过正式 stdio 工具，在临时项目写入文件、读取原生文件变更事件，再恢复会话读回上一轮随机校验值。运行中追加指令和取消均通过。另一次测试先从宿主外确认 90 秒 PowerShell 命令正在执行，再断开已安装 Worker 的 stdio，0.70 秒内确认原进程退出。重新启动 Worker 后，队列为空，使用原 Thread ID 成功读回了中断前的校验值。
