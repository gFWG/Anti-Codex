"""Run a job through the official async Codex SDK."""
import asyncio
import contextlib
from contextvars import copy_context
from dataclasses import dataclass
import re
import time

from openai_codex import ApprovalMode, AsyncCodex, AsyncTurnHandle, LocalImageInput, Sandbox, TextInput
from openai_codex.async_client import AsyncCodexClient, _TURN_START_EXECUTOR
from openai_codex.errors import JsonRpcError, MethodNotFoundError, TransportClosedError
from openai_codex.generated.v2_all import ReviewStartResponse
from openai_codex.models import (
    ThreadTokenUsageUpdatedNotification,
    TurnDiffUpdatedNotification,
    UnknownNotification,
)
from pydantic import ValidationError

from . import lifecycle, runtime
from .token_usage import TurnUsage, ZERO_USAGE, observe_resume_usage

OUTPUT_LIMIT = 65536
COMMAND_EVENT_LIMIT = 120
COMMAND_SUMMARY_LIMIT = 240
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


def _single_line_command(raw, limit):
    if not isinstance(raw, str) or not raw.strip():
        return ""
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    text = " ".join(lines[0].split())
    if len(lines) > 1:
        text += " …"
    if len(text) > limit:
        text = text[: max(1, limit - 1)].rstrip() + "…"
    return text


_PWSH_WRAPPER_RE = re.compile(
    r'^\s*(?:"[^"]*(?:pwsh|powershell)(?:\.exe)?"|\'[^\']*(?:pwsh|powershell)(?:\.exe)?\'|(?:pwsh|powershell)(?:\.exe)?)\s+'
    r'(?:-(?:noprofile|nologo|noninteractive|nop|nol)\s+|-(?:executionpolicy|ep)\s+\S+\s+)*'
    r'(?:-(?:command|c))\s+(?P<body>.+)$',
    re.IGNORECASE | re.DOTALL,
)
_POSIX_SHELL_WRAPPER_RE = re.compile(
    r'^\s*(?:(?:/usr/bin/env|env)\s+)?'
    r'(?:"(?:[^"]*/)?(?:zsh|bash|dash|sh)"|\'(?:[^\']*/)?(?:zsh|bash|dash|sh)\'|(?:[^\s"\']*/)?(?:zsh|bash|dash|sh))\s+'
    r'(?:(?:--(?:login|noprofile|norc|posix|interactive)|-[a-zA-Z]+)\s+)*'
    r'(?:-[a-zA-Z]*c)\s+(?P<body>.+)$',
    re.DOTALL,
)
_CMD_SPLIT_RE = re.compile(r"\s*(?:\|\||&&|[|;\r\n]+)\s*")
_COMMAND_ACTION_MAP = {
    "rg": "search",
    "grep": "search",
    "select-string": "search",
    "findstr": "search",
    "get-childitem": "listFiles",
    "gci": "listFiles",
    "ls": "listFiles",
    "dir": "listFiles",
    "tree": "listFiles",
    "get-content": "read",
    "gc": "read",
    "cat": "read",
    "head": "read",
    "tail": "read",
    "type": "read",
}


def _strip_matching_quotes(text: str) -> str:
    stripped = text.strip()
    if len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in ('"', "'"):
        return stripped[1:-1].strip()
    return stripped


def _infer_command_actions(raw_command: str | None) -> list[str]:
    if not isinstance(raw_command, str) or not raw_command.strip():
        return []
    inner = raw_command.strip()
    match = _PWSH_WRAPPER_RE.match(inner) or _POSIX_SHELL_WRAPPER_RE.match(inner)
    if match:
        inner = _strip_matching_quotes(match.group("body"))
    inferred: list[str] = []
    for segment in _CMD_SPLIT_RE.split(inner):
        seg = segment.strip()
        if not seg:
            continue
        token = seg.split(None, 1)[0].strip('"\'&')
        cmd_name = token.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()
        action = _COMMAND_ACTION_MAP.get(cmd_name)
        if action and action not in inferred:
            inferred.append(action)
    return inferred


def _extract_command_actions(item):
    actions = []
    for action in getattr(item, "command_actions", None) or ():
        kind = getattr(_unwrap(action), "type", None)
        if isinstance(kind, str) and kind and kind not in actions:
            actions.append(kind)
    if not actions or actions == ["unknown"]:
        inferred = _infer_command_actions(getattr(item, "command", None))
        if inferred:
            return inferred
    return actions


def _format_duration(duration_ms):
    if isinstance(duration_ms, int) and not isinstance(duration_ms, bool) and duration_ms >= 0:
        if duration_ms >= 1000:
            return f"{duration_ms / 1000:.1f}s"
        return f"{duration_ms}ms"
    return None


def _basename(path):
    return str(path).replace("\\", "/").rstrip("/").rsplit("/", 1)[-1] or str(path)


@dataclass
class _ThreadMeta:
    model: str | None = None
    effort: str | None = None


@contextlib.contextmanager
def _observe_thread_metadata(codex):
    meta = _ThreadMeta()
    low = getattr(codex, "_client", None)
    if low is None:
        yield meta
        return
    originals = {}
    for name in ("thread_start", "thread_resume", "thread_fork"):
        fn = getattr(low, name, None)
        if fn is None:
            continue
        originals[name] = fn

        async def wrapped(*args, _fn=fn, **kwargs):
            response = await _fn(*args, **kwargs)
            model = getattr(response, "model", None)
            if isinstance(model, str) and model.strip():
                meta.model = model.strip()
            effort = _value(getattr(response, "reasoning_effort", None))
            if isinstance(effort, str) and effort.strip():
                meta.effort = effort.strip()
            return response

        setattr(low, name, wrapped)
    try:
        yield meta
    finally:
        for name, fn in originals.items():
            setattr(low, name, fn)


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
        touched = []
        for change in getattr(item, "changes", []):
            change_kind = _unwrap(change.kind)
            action = getattr(change_kind, "type", "update")
            moved = getattr(change_kind, "move_path", None)
            target_path = moved or change.path
            job.changed(change.path, "delete" if moved else action)
            if moved:
                job.changed(moved, "add")
            if hasattr(job, "record_file_diff"):
                job.record_file_diff(target_path, "delete" if moved else action, getattr(change, "diff", None))
            name = _basename(target_path)
            if name not in touched:
                touched.append(name)
        if not from_history:
            if touched:
                preview = ", ".join(touched[:3])
                suffix = " 等" if len(touched) > 3 else ""
                job.note(f"文件修改完成（{len(touched)} 个文件：{preview}{suffix}）")
            else:
                job.note("文件修改完成")
    elif kind == "commandExecution":
        status = _value(getattr(item, "status", None))
        code = getattr(item, "exit_code", None)
        duration_ms = getattr(item, "duration_ms", None)
        raw_cmd = getattr(item, "command", None)
        actions = _extract_command_actions(item)
        summary_240 = _single_line_command(raw_cmd, COMMAND_SUMMARY_LIMIT)
        summary_120 = _single_line_command(raw_cmd, COMMAND_EVENT_LIMIT)
        if hasattr(job, "record_command"):
            job.record_command(
                getattr(item, "id", None),
                command=summary_240,
                status=status or "completed",
                exit_code=code,
                duration_ms=duration_ms,
                actions=actions,
            )
        if not from_history:
            label = {"completed": "命令执行完成", "failed": "命令执行失败",
                     "declined": "命令执行被拒绝"}.get(status, "命令执行结束")
            parts = []
            if isinstance(code, int) and not isinstance(code, bool):
                parts.append(f"退出码 {code}")
            duration = _format_duration(duration_ms)
            if duration:
                parts.append(duration)
            if parts:
                label += f"（{'，'.join(parts)}）"
            if summary_120:
                label += f"：{summary_120}"
            job.note(label)
    elif kind == "exitedReviewMode":
        review_text = getattr(item, "review", "")
        if review_text and not final_seen:
            job.output = _bounded(review_text)
            final_seen = True
        if not from_history:
            job.note("代码审查完成")
        return final_seen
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
                if _unwrap(item).type in ("agentMessage", "fileChange", "commandExecution", "exitedReviewMode"):
                    _record_completed_item(job, item, False, from_history=True)
            return turn
    return None


@contextlib.asynccontextmanager
async def _open_thread(job, options):
    thread_options = dict(options)
    if getattr(job, "job_kind", "turn") == "review" and job.effort:
        thread_options["config"] = {"model_reasoning_effort": job.effort}
    ephemeral = bool(getattr(job, "ephemeral", False))
    fork_thread_id = getattr(job, "fork_thread_id", None)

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
                    with _observe_thread_metadata(codex) as meta:
                        if job.thread_id:
                            with observe_resume_usage(codex, job.thread_id) as replay:
                                thread = await codex.thread_resume(job.thread_id, **thread_options, include_turns=False)
                        elif fork_thread_id:
                            fork_opts = {**thread_options, "include_turns": False}
                            if ephemeral:
                                fork_opts["ephemeral"] = True
                            with observe_resume_usage(codex, None) as replay:
                                thread = await codex.thread_fork(fork_thread_id, **fork_opts)
                        else:
                            replay = None
                            start_opts = {**thread_options, "ephemeral": True} if ephemeral else thread_options
                            thread = await codex.thread_start(**start_opts)
                break
            except CONNECTION_ERRORS as exc:
                await stack.aclose()
                if attempt == len(RETRY_DELAYS):
                    raise RuntimeError("无法连接 Codex 或创建会话，未提交任务。") from exc
        job.thread_id = thread.id
        resolved_model = meta.model or getattr(thread, "model", None)
        resolved_effort = meta.effort or _value(getattr(thread, "reasoning_effort", None))
        if not job.model and isinstance(resolved_model, str) and resolved_model.strip():
            job.model = resolved_model.strip()
        if not job.effort and isinstance(resolved_effort, str) and resolved_effort.strip():
            job.effort = resolved_effort.strip()
        job.health = "normal"
        if hasattr(job, "persist"):
            job.persist()
        yield codex, thread, replay


async def _start_review_turn(codex, thread_id: str, review_target: dict) -> AsyncTurnHandle:
    await codex._ensure_initialized()
    sync = codex._client._sync

    def start_sync():
        with sync._thread_start_lock(thread_id):
            with sync._router.pending_turn(thread_id) as cursors:
                started = sync.request(
                    "review/start",
                    {"threadId": thread_id, "target": review_target, "delivery": "inline"},
                    response_model=ReviewStartResponse,
                )
                resolved_thread_id = started.review_thread_id or thread_id
                subscription = sync._router.prepare_turn(
                    started.turn.id, resolved_thread_id, cursors, for_handle=True
                )
                return started, resolved_thread_id, subscription

    operation = _TURN_START_EXECUTOR.submit(copy_context().run, start_sync)
    try:
        started, resolved_thread_id, subscription = await asyncio.wrap_future(operation)
    except asyncio.CancelledError:
        def discard_cancelled_result(completed):
            try:
                _, _, sub = completed.result()
            except BaseException:
                return
            if sub is not None:
                sub.close()

        operation.add_done_callback(discard_cancelled_result)
        raise
    return AsyncTurnHandle(codex, resolved_thread_id, started.turn.id, _subscription=subscription)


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
                    started = _unwrap(event.payload.item)
                    kind = getattr(started, "type", None)
                    if kind == "commandExecution":
                        cmd_240 = _single_line_command(getattr(started, "command", None), COMMAND_SUMMARY_LIMIT)
                        cmd_120 = _single_line_command(getattr(started, "command", None), COMMAND_EVENT_LIMIT)
                        if hasattr(job, "record_command"):
                            job.record_command(
                                getattr(started, "id", None),
                                command=cmd_240,
                                status="inProgress",
                                actions=_extract_command_actions(started),
                            )
                        job.note(f"正在执行命令：{cmd_120}" if cmd_120 else STARTED_LABELS["commandExecution"])
                    elif kind == "enteredReviewMode":
                        desc = _single_line_command(getattr(started, "review", None), COMMAND_EVENT_LIMIT)
                        job.note(f"开始代码审查：{desc}" if desc else "开始代码审查")
                    elif kind in STARTED_LABELS:
                        job.note(STARTED_LABELS[kind])
                elif event.method == "item/completed":
                    final_seen = _record_completed_item(job, event.payload.item, final_seen)
                elif isinstance(event.payload, TurnDiffUpdatedNotification) or event.method == "turn/diff/updated":
                    if (
                        getattr(event.payload, "thread_id", job.thread_id) == job.thread_id
                        and getattr(event.payload, "turn_id", turn.id) == turn.id
                        and hasattr(job, "set_turn_diff")
                    ):
                        job.set_turn_diff(getattr(event.payload, "diff", None))
                elif event.method == "model/rerouted":
                    to_model = getattr(event.payload, "to_model", None)
                    if to_model and getattr(event.payload, "thread_id", job.thread_id) == job.thread_id:
                        job.model = to_model
                        job.note(f"模型已切换为 {to_model}")
                        if hasattr(job, "persist"):
                            job.persist()
                elif isinstance(event.payload, ThreadTokenUsageUpdatedNotification):
                    if event.payload.thread_id == job.thread_id and event.payload.turn_id == turn.id:
                        usage.observe(event.payload)
                        job.token_usage = usage.result()
                elif (event.method == "turn/completed" and event.payload.turn.id == turn.id
                      and getattr(event.payload, "thread_id", job.thread_id) == job.thread_id):
                    if _value(event.payload.turn.status) == "completed":
                        job.token_usage = usage.result()
                    else:
                        job.token_usage = None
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
        await lifecycle.cancel_tasks(*pending)


async def _interrupt(turn):
    task = asyncio.create_task(turn.interrupt())
    task.add_done_callback(lifecycle._consume)
    try:
        await asyncio.wait({task}, timeout=INTERRUPT_TIMEOUT)
    finally:
        # Client teardown may be the only way to unblock the pipe writer.
        if not task.done():
            task.cancel()


async def _execute(job, options):
    probe_timed_out = False
    if job.thread_id:
        job.note("正在恢复会话")
    elif getattr(job, "fork_thread_id", None):
        job.note("正在分叉会话")
    else:
        job.note("正在创建会话")
    async with _open_thread(job, options) as (codex, thread, replay):
        # The request may already have been accepted even if its reply is lost.
        # All retries in _open_thread end before this single submission.
        try:
            async with asyncio.timeout(RPC_TIMEOUT):
                if getattr(job, "job_kind", "turn") == "review":
                    turn = await _start_review_turn(codex, thread.id, job.review_target)
                else:
                    images = getattr(job, "images", ()) or ()
                    turn_input = (
                        [TextInput(job.prompt), *(LocalImageInput(path) for path in images)]
                        if images
                        else job.prompt
                    )
                    turn_options = dict(options, effort=job.effort or None)
                    output_schema = getattr(job, "output_schema", None)
                    if output_schema is not None:
                        turn_options["output_schema"] = output_schema
                    turn = await thread.turn(turn_input, **turn_options)
        except JsonRpcError:
            raise
        except Exception as exc:
            raise RuntimeError("未取得 Turn ID，执行结果未确认，可能已有部分变更。") from exc
        job.turn = turn
        job.turn_id = turn.id
        job.status = "running"
        job.note("任务已开始")
        if hasattr(job, "persist"):
            job.persist()
        if replay is None:
            baseline = ZERO_USAGE
        elif getattr(job, "forked_from_thread_id", None):
            baseline = (
                replay.counts
                if replay.thread_id == thread.id and replay.turn_id and replay.turn_id != turn.id
                else None
            )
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
            job.token_usage = None
            await _interrupt(turn)
            raise
        except JsonRpcError:
            job.token_usage = None
            raise
        except Exception:
            # The reader may have exited while the child still accepts writes.
            # Close this transport before querying the original turn elsewhere.
            result = None
        finally:
            job.turn = None
    if result is None:
        job.token_usage = None
        if getattr(job, "ephemeral", False):
            raise RuntimeError("临时会话连接中断，无持久化记录可核对。请检查工作区后重新提交。")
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
    service_tier = getattr(job, "service_tier", None)
    if service_tier:
        options["service_tier"] = service_tier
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



