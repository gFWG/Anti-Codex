"""Run a job through the official async Codex SDK."""
import asyncio
import contextlib

from . import runtime
from openai_codex import ApprovalMode, AsyncCodex, Sandbox

OUTPUT_LIMIT = 65536
INTERRUPT_TIMEOUT = 3.0
STARTED_LABELS = {
    "commandExecution": "正在执行命令", "fileChange": "正在修改文件",
    "mcpToolCall": "正在调用工具", "dynamicToolCall": "正在调用工具",
    "collabAgentToolCall": "正在调用协作工具", "webSearch": "正在搜索网页",
}


def _value(value):
    return getattr(value, "value", value)


def _unwrap(value):
    return getattr(value, "root", value)


def _bounded(text):
    if len(text) <= OUTPUT_LIMIT:
        return text
    notice = "\n[Output truncated]\n"
    remaining = OUTPUT_LIMIT - len(notice)
    return text[:remaining // 2] + notice + text[-(remaining - remaining // 2):]


def _record_completed_item(job, item, final_seen):
    item = _unwrap(item)
    kind = getattr(item, "type", None)
    if kind == "agentMessage":
        phase = _value(getattr(item, "phase", None))
        text = getattr(item, "text", "")
        if text and phase in ("final_answer", None):
            job.output = _bounded(text)
            return True
        elif phase == "partial_answer" and text and not final_seen:
            job.output = _bounded(text)
        # Commentary and thought text are intentionally not exposed as activity.
    elif kind == "fileChange":
        status = _value(getattr(item, "status", None))
        if status not in (None, "completed"):
            job.note("文件修改未完成" if status != "declined" else "文件修改被拒绝")
            return final_seen
        for change in getattr(item, "changes", []):
            change_kind = _unwrap(change.kind)
            action = getattr(change_kind, "type", "update")
            moved = getattr(change_kind, "move_path", None)
            job.changed(change.path, "delete" if moved else action)
            if moved:
                job.changed(moved, "add")
        job.note("文件修改完成")
    elif kind == "commandExecution":
        status = _value(getattr(item, "status", None))
        code = getattr(item, "exit_code", None)
        label = {"completed": "命令执行完成", "failed": "命令执行失败",
                 "declined": "命令执行被拒绝"}.get(status, "命令执行结束")
        if isinstance(code, int):
            label += f"（退出码 {code}）"
        job.note(label)
    elif kind in ("mcpToolCall", "dynamicToolCall", "collabAgentToolCall", "webSearch"):
        status = _value(getattr(item, "status", None))
        job.note("工具调用失败" if status in ("failed", "declined") else "工具调用结束")
    return final_seen


async def run_job(job):
    """Consume one turn. The caller owns scheduling and timeout cancellation."""
    sandbox = Sandbox(job.sandbox)
    if sandbox not in (Sandbox.read_only, Sandbox.workspace_write):
        raise ValueError("Unsupported sandbox")
    job.note("正在准备运行环境")
    await runtime.prepare_runtime()
    turn = None
    completed = False
    try:
        async with runtime.owned_client(AsyncCodex(runtime.config(job.cwd))) as codex:
            try:
                options = dict(cwd=job.cwd, sandbox=sandbox,
                               approval_mode=ApprovalMode.deny_all, model=job.model or None)
                job.note("正在恢复会话" if job.thread_id else "正在创建会话")
                if job.thread_id:
                    thread = await codex.thread_resume(job.thread_id, **options)
                else:
                    thread = await codex.thread_start(**options)
                job.thread_id = thread.id
                turn = await thread.turn(job.prompt, effort=job.effort or None, **options)
                job.turn = turn
                job.turn_id = turn.id
                job.status = "running"
                job.note("任务已开始")
                final_seen = False
                async with contextlib.aclosing(turn.stream()) as stream:
                    async for event in stream:
                        if event.method == "item/started":
                            kind = getattr(_unwrap(event.payload.item), "type", None)
                            if kind in STARTED_LABELS:
                                job.note(STARTED_LABELS[kind])
                        elif event.method == "item/completed":
                            final_seen = _record_completed_item(job, event.payload.item, final_seen)
                        elif event.method == "turn/completed":
                            result = event.payload.turn
                            if result.id != turn.id:
                                continue
                            status = _value(result.status)
                            completed = True
                            if status == "interrupted":
                                job.status = "cancelled"
                                return
                            if status != "completed":
                                error = getattr(result, "error", None)
                                raise RuntimeError(getattr(error, "message", None) or f"Codex turn {status}")
                            return
                raise RuntimeError("Codex turn stream ended before completion")
            finally:
                job.turn = None
                if turn is not None and not completed:
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await asyncio.wait_for(turn.interrupt(), INTERRUPT_TIMEOUT)
    except asyncio.CancelledError:
        job.status = "cancelled"
        raise



