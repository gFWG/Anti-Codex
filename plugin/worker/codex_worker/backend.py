"""Run a job through the official async Codex SDK."""
import asyncio
import contextlib
import time

from openai_codex import ApprovalMode, AsyncCodex, Sandbox
from openai_codex.async_client import AsyncCodexClient
from openai_codex.errors import JsonRpcError, MethodNotFoundError, TransportClosedError
from openai_codex.models import ThreadTokenUsageUpdatedNotification, UnknownNotification
from pydantic import ValidationError

from . import runtime
from .token_usage import TurnUsage, ZERO_USAGE, observe_resume_usage

OUTPUT_LIMIT = 65536
INTERRUPT_TIMEOUT = 3.0
RPC_TIMEOUT = 30
PROBE_INTERVAL = 30
PROBE_TIMEOUT = 15
QUIET_AFTER = 300
RETRY_DELAYS = (1, 2, 4)
CONNECTION_ERRORS = (TransportClosedError, ConnectionError, TimeoutError)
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


def _record_completed_item(job, item, final_seen, *, from_history=False):
    item = _unwrap(item)
    kind = getattr(item, "type", None)
    if kind == "agentMessage":
        phase = _value(getattr(item, "phase", None))
        text = getattr(item, "text", "")
        if text and phase in ("final_answer", None):
            job.output = _bounded(text)
            return True
        elif phase == "partial_answer" and text and not final_seen and not from_history:
            job.output = _bounded(text)
        # Commentary and thought text are intentionally not exposed as activity.
    elif kind == "fileChange":
        status = _value(getattr(item, "status", None))
        if status not in (None, "completed"):
            if not from_history:
                job.note("文件修改未完成" if status != "declined" else "文件修改被拒绝")
            return final_seen
        for change in getattr(item, "changes", []):
            change_kind = _unwrap(change.kind)
            action = getattr(change_kind, "type", "update")
            moved = getattr(change_kind, "move_path", None)
            job.changed(change.path, "delete" if moved else action)
            if moved:
                job.changed(moved, "add")
        if not from_history:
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


def _saved_turn(job, snapshot):
    if snapshot.thread.id != job.thread_id:
        return None
    for turn in snapshot.thread.turns:
        if turn.id != job.turn_id:
            continue
        status = _value(turn.status)
        # Reconstructed history may default to "completed" even if the process
        # died before a completion record was written.
        if status in ("failed", "interrupted") or (status == "completed" and turn.completed_at is not None):
            for item in turn.items:
                if _unwrap(item).type in ("agentMessage", "fileChange"):
                    _record_completed_item(job, item, False, from_history=True)
            return turn
    return None


@contextlib.asynccontextmanager
async def _open_thread(job, options):
    async with contextlib.AsyncExitStack() as stack:
        for attempt, delay in enumerate((0, *RETRY_DELAYS)):
            if attempt:
                job.health = "retrying"
                job.note(f"正在重连 Codex（{attempt}/{len(RETRY_DELAYS)}）")
                await asyncio.sleep(delay)
            try:
                client = AsyncCodex(runtime.config(job.cwd))
                codex = await stack.enter_async_context(runtime.owned_client(client, entry_timeout=RPC_TIMEOUT))
                async with asyncio.timeout(RPC_TIMEOUT):
                    if job.thread_id:
                        with observe_resume_usage(codex, job.thread_id) as replay:
                            thread = await codex.thread_resume(job.thread_id, **options)
                    else:
                        replay = None
                        thread = await codex.thread_start(**options)
                break
            except CONNECTION_ERRORS as exc:
                await stack.aclose()
                if attempt == len(RETRY_DELAYS):
                    raise RuntimeError("无法连接 Codex 或创建会话，未提交任务。") from exc
        job.thread_id = thread.id
        job.health = "normal"
        yield thread, replay


async def _read_saved_result(job):
    job.health = "checking"
    job.note("正在核对原任务的执行结果")
    for delay in RETRY_DELAYS:
        await asyncio.sleep(delay)
        try:
            client = AsyncCodexClient(runtime.config(job.cwd))
            async with asyncio.timeout(RPC_TIMEOUT), runtime.owned_client(client) as reader:
                await reader.initialize()
                snapshot = await reader.thread_read(job.thread_id, include_turns=True)
            turn = _saved_turn(job, snapshot)
            if turn is not None:
                return turn
        except CONNECTION_ERRORS:
            continue
        except Exception as exc:
            raise RuntimeError("读取原任务记录失败，执行结果未确认，可能已有部分变更。") from exc
    raise RuntimeError("执行结果未确认，可能已有部分变更。请核对工作区和原会话。")


async def _receive_turn(job, thread, turn, usage):
    loop = asyncio.get_running_loop()
    last_event = loop.time()
    last_probe = last_event

    async def consume():
        nonlocal last_event
        final_seen = False
        async with contextlib.aclosing(turn.stream()) as stream:
            async for event in stream:
                last_event = loop.time()
                job.last_native_event_at = time.time()
                job.health = "normal"
                if isinstance(event.payload, UnknownNotification):
                    continue
                if event.method == "error" and event.payload.will_retry:
                    job.health = "retrying"
                    job.note("Codex 正在重试上游请求")
                elif event.method == "item/started":
                    kind = getattr(_unwrap(event.payload.item), "type", None)
                    if kind in STARTED_LABELS:
                        job.note(STARTED_LABELS[kind])
                elif event.method == "item/completed":
                    final_seen = _record_completed_item(job, event.payload.item, final_seen)
                elif isinstance(event.payload, ThreadTokenUsageUpdatedNotification):
                    if event.payload.thread_id == job.thread_id and event.payload.turn_id == turn.id:
                        usage.observe(event.payload)
                elif (event.method == "turn/completed" and event.payload.turn.id == turn.id
                      and getattr(event.payload, "thread_id", job.thread_id) == job.thread_id):
                    if _value(event.payload.turn.status) == "completed":
                        job.token_usage = usage.result()
                    return event.payload.turn
        raise TransportClosedError("Codex turn stream ended before completion")

    async def probe_thread():
        snapshot = await thread.read()
        if snapshot.thread.id == job.thread_id and _unwrap(snapshot.thread.status).type != "active":
            return await thread.read(include_turns=True)
        return snapshot

    consumer = asyncio.create_task(consume())
    probe = None
    try:
        while True:
            remaining = max(last_event, last_probe) + PROBE_INTERVAL - loop.time()
            done, _ = await asyncio.wait({consumer}, timeout=max(0, remaining))
            if consumer in done:
                return consumer.result()
            if loop.time() - last_event < PROBE_INTERVAL:
                continue
            last_probe = loop.time()
            probe = asyncio.create_task(probe_thread())
            while True:
                # A slow probe can overlap live events. Keep the same request:
                # cancelling its asyncio waiter would leave the SDK thread blocked.
                remaining = max(last_probe, last_event) + PROBE_TIMEOUT - loop.time()
                done, _ = await asyncio.wait({consumer, probe}, timeout=max(0, remaining),
                                            return_when=asyncio.FIRST_COMPLETED)
                if consumer in done:
                    return consumer.result()
                if probe in done:
                    try:
                        snapshot = probe.result()
                    except (MethodNotFoundError, ValidationError):
                        job.note("当前 Codex 未提供兼容的状态查询，继续等待原任务事件")
                        return await consumer
                    job.last_probe_at = time.time()
                    if snapshot.thread.id != job.thread_id or _unwrap(snapshot.thread.status).type != "active":
                        saved = _saved_turn(job, snapshot)
                        if saved is not None:
                            return saved
                        # Native events arriving during the query take precedence
                        # over an older snapshot of an idle thread.
                        done, _ = await asyncio.wait({consumer}, timeout=PROBE_TIMEOUT)
                        if consumer in done:
                            return consumer.result()
                        if last_event <= last_probe:
                            return None
                        break
                    if loop.time() - last_event >= QUIET_AFTER:
                        job.health = "quiet"
                    break
                if loop.time() >= max(last_probe, last_event) + PROBE_TIMEOUT:
                    raise TimeoutError("Codex 未响应状态查询")
    finally:
        pending = [consumer] if probe is None else [consumer, probe]
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


async def _interrupt(turn):
    with contextlib.suppress(Exception):
        await asyncio.wait_for(turn.interrupt(), INTERRUPT_TIMEOUT)


async def _execute(job, options):
    probe_timed_out = False
    job.note("正在恢复会话" if job.thread_id else "正在创建会话")
    async with _open_thread(job, options) as (thread, replay):
        # The request may already have been accepted even if its reply is lost.
        # All retries in _open_thread end before this single submission.
        try:
            async with asyncio.timeout(RPC_TIMEOUT):
                turn = await thread.turn(job.prompt, effort=job.effort or None, **options)
        except JsonRpcError:
            raise
        except Exception as exc:
            raise RuntimeError("未取得 Turn ID，执行结果未确认，可能已有部分变更。") from exc
        job.turn = turn
        job.turn_id = turn.id
        job.status = "running"
        job.note("任务已开始")
        if replay is None:
            baseline = ZERO_USAGE
        else:
            baseline = replay.counts if replay.turn_id and replay.turn_id != turn.id else None
        try:
            result = await _receive_turn(job, thread, turn, TurnUsage(baseline))
        except TimeoutError:
            probe_timed_out = True
            job.health = "checking"
            job.note("Codex 未响应状态查询，正在中断并核对原任务")
            await _interrupt(turn)
            result = None
        except asyncio.CancelledError:
            await _interrupt(turn)
            raise
        except JsonRpcError:
            raise
        except Exception:
            # The reader may have exited while the child still accepts writes.
            # Close this transport before querying the original turn elsewhere.
            result = None
        finally:
            job.turn = None
    if result is None:
        result = await _read_saved_result(job)
    if probe_timed_out and _value(result.status) == "interrupted":
        raise RuntimeError("Codex 未响应状态查询，Worker 已中断原任务。")
    return result


async def run_job(job):
    """Submit at most one turn. The caller owns the job's overall deadline."""
    sandbox = Sandbox(job.sandbox)
    if sandbox not in (Sandbox.read_only, Sandbox.workspace_write):
        raise ValueError("Unsupported sandbox")
    job.note("正在准备运行环境")
    await runtime.prepare_runtime()
    options = dict(cwd=job.cwd, sandbox=sandbox, approval_mode=ApprovalMode.deny_all, model=job.model or None)
    try:
        result = await _execute(job, options)
        status = _value(result.status)
        if status == "interrupted":
            job.status = "cancelled"
        elif status != "completed":
            error = getattr(result, "error", None)
            raise RuntimeError(getattr(error, "message", None) or f"Codex turn {status}")
    except asyncio.CancelledError:
        job.status = "cancelled"
        raise
    finally:
        job.health = "normal"



