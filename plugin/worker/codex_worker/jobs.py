"""Bounded, in-memory asynchronous job scheduling."""
from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

TERMINAL_MESSAGES = {"completed": "已完成", "failed": "运行失败", "cancelled": "已取消", "timed_out": "运行超时"}
MAX_JOBS = 128
MAX_CHAT_JOBS = 32
MAX_CHATS = 128
MAX_EVENTS = 100
MAX_FILES = 100
MAX_OUTPUT = 100_000
MAX_TIMEOUT_SEC = 86400
MAX_CONCURRENCY = 8
STEER_ACK_TIMEOUT = 30


def _text(value, name, maximum, required=False):
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"{name} must be a non-empty string of at most {maximum} characters")
    return value.strip()


def _thread_id(value):
    if value is None:
        return None
    try:
        return str(uuid.UUID(_text(value, "thread_id", 512, True)))
    except (ValueError, AttributeError):
        raise ValueError("thread_id must be a UUID") from None


def _workspace(path: Path) -> str:
    """Lock a Git worktree as a unit, or the real directory outside Git."""
    for parent in (path, *path.parents):
        marker = parent / ".git"
        if marker.is_dir() or marker.is_file():
            return os.path.normcase(str(parent))
    return os.path.normcase(str(path))


def _overlap(a, b):
    try:
        return os.path.commonpath([a, b]) in (a, b)
    except ValueError:
        return False


@dataclass
class Job:
    id: str
    chat: str
    prompt: str = field(repr=False)
    cwd: str
    title: str
    model: str | None
    effort: str | None
    sandbox: str
    timeout_sec: float
    thread_id: str | None
    path_key: str = field(repr=False)
    initial_prompt: str = field(init=False, repr=False)
    turn_id: str | None = None
    turn: object | None = None
    status: str = "queued"
    output: str = ""
    token_usage: dict[str, int] | None = None
    error: str | None = None
    events: list = field(default_factory=list)
    files: list = field(default_factory=list)
    events_omitted: int = 0
    files_omitted: int = 0
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    ended_at: float | None = None
    last_event_at: float | None = None
    last_native_event_at: float | None = None
    last_probe_at: float | None = None
    health: str = "normal"
    activity: str | None = None
    task: asyncio.Task | None = field(default=None, repr=False)
    pending_steer: asyncio.Task | None = field(default=None, repr=False)
    done: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    entered: bool = field(default=False, repr=False)
    cancel_reason: str | None = field(default=None, repr=False)

    def __post_init__(self):
        self.initial_prompt = self.prompt

    def note(self, message):
        message = str(message)[:1000]
        self.last_event_at = time.time()
        self.activity = message
        self.events.append({"time": self.last_event_at, "text": message})
        if len(self.events) > MAX_EVENTS:
            del self.events[0]
            self.events_omitted += 1

    def changed(self, path, kind):
        item = {"path": str(path)[:1024], "kind": str(kind)[:100]}
        if item in self.files:
            return
        if len(self.files) >= MAX_FILES:
            self.files_omitted += 1
            return
        self.files.append(item)

    def conflicts_with(self, other):
        if self.thread_id and other.thread_id and self.thread_id == _thread_id(other.thread_id):
            return True
        return self.sandbox == other.sandbox == "workspace-write" and _overlap(self.path_key, other.path_key)

    def finish(self):
        self.note(TERMINAL_MESSAGES.get(self.status, self.status))
        self.prompt = ""
        self.turn = None
        self.health = "normal"
        self.ended_at = time.time()
        self.done.set()

    def summary(self) -> dict:
        end = self.ended_at or time.time()
        fields = (
            "id", "title", "status", "model", "effort", "cwd", "sandbox",
            "thread_id", "turn_id", "created_at", "started_at", "ended_at",
            "last_event_at", "activity", "health", "last_native_event_at", "last_probe_at",
        )
        result = {name: getattr(self, name) for name in fields}
        result["elapsed_sec"] = max(0, end - self.started_at) if self.started_at else 0
        return result

    def detail(self) -> dict:
        output = str(self.output)
        if len(output) > MAX_OUTPUT:
            output = output[:MAX_OUTPUT] + "\n[output truncated]"
        return self.summary() | {
            "output": output, "token_usage": self.token_usage,
            "error": self.error, "events": list(self.events),
            "files": list(self.files), "events_omitted": self.events_omitted,
            "files_omitted": self.files_omitted,
        }


@dataclass(frozen=True)
class ChatSettings:
    model: str | None = None
    effort: str | None = None
    limit: int = 2
    default_timeout_sec: int = MAX_TIMEOUT_SEC


DEFAULT_SETTINGS = ChatSettings()


class Manager:
    def __init__(self, runner):
        self.runner = runner
        self.queues = {}
        self.preferences: dict[str, ChatSettings] = {}
        self.active = []
        self.closed = False

    def _chat(self, chat):
        return _text(chat, "chat", 512, True)

    def get_job(self, chat, job_id):
        chat = self._chat(chat)
        for job in self.queues.get(chat, []):
            if job.id == job_id:
                return job
        raise ValueError("job not found in this chat")

    def _reserve_chat(self, chat):
        if chat in self.queues:
            return
        if len(self.queues) >= MAX_CHATS:
            reclaimable = [(key, jobs) for key, jobs in self.queues.items() if all(j.done.is_set() for j in jobs)]
            if not reclaimable:
                raise ValueError("too many chats")
            old_chat, _ = min(reclaimable, key=lambda entry: max((j.ended_at for j in entry[1]), default=0))
            del self.queues[old_chat]
            self.preferences.pop(old_chat, None)
        self.queues[chat] = []

    def _evict(self, jobs):
        old = min((j for j in jobs if j.done.is_set()), key=lambda j: j.ended_at, default=None)
        if old is None:
            raise ValueError("job queue is full")
        self.queues[old.chat].remove(old)

    def submit(self, chat, *, prompt, cwd, title=None, model=None, effort=None, sandbox="read-only", timeout_sec=None, thread_id=None):
        if self.closed:
            raise ValueError("manager is shut down")
        asyncio.get_running_loop()
        chat = self._chat(chat)
        _text(prompt, "prompt", 100_000, True)
        cwd = _text(cwd, "cwd", 4096, True)
        cwd_path = Path(cwd)
        if not cwd_path.is_absolute() or not cwd_path.is_dir():
            raise ValueError("cwd must be an absolute existing directory")
        cwd_path = cwd_path.resolve(strict=True)
        cwd = str(cwd_path)
        title = _text(title, "title", 200) if title is not None else prompt.strip().splitlines()[0][:100]
        model = _text(model, "model", 200)
        effort = _text(effort, "effort", 100)
        thread_id = _thread_id(thread_id)
        defaults = self.preferences.get(chat, DEFAULT_SETTINGS)
        if thread_id is None:
            model = model if model is not None else defaults.model
            if effort is None and model == defaults.model:
                effort = defaults.effort
        if sandbox not in ("read-only", "workspace-write"):
            raise ValueError("invalid sandbox")
        if timeout_sec is None:
            timeout_sec = defaults.default_timeout_sec
        if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)) or not 1 <= timeout_sec <= MAX_TIMEOUT_SEC:
            raise ValueError(f"timeout_sec must be between 1 and {MAX_TIMEOUT_SEC}")
        if thread_id and any(j.thread_id and _thread_id(j.thread_id) == thread_id and j.chat != chat for jobs in self.queues.values() for j in jobs):
            raise ValueError("thread belongs to another chat")
        self._reserve_chat(chat)
        jobs = self.queues[chat]
        if len(jobs) >= MAX_CHAT_JOBS:
            self._evict(jobs)
        all_jobs = [j for entries in self.queues.values() for j in entries]
        if len(all_jobs) >= MAX_JOBS:
            self._evict(all_jobs)
        job = Job(uuid.uuid4().hex[:12], chat, prompt, cwd, title, model, effort, sandbox, timeout_sec, thread_id, _workspace(cwd_path))
        job.note("等待运行")
        jobs.append(job)
        self._schedule()
        return job.summary()

    def _save_settings(self, chat, settings):
        limit = settings.limit
        if type(limit) is not int or not 1 <= limit <= MAX_CONCURRENCY:
            raise ValueError(f"limit must be an integer from 1 to {MAX_CONCURRENCY}")
        timeout_sec = settings.default_timeout_sec
        if type(timeout_sec) is not int or not 1 <= timeout_sec <= MAX_TIMEOUT_SEC:
            raise ValueError(f"default_timeout_sec must be an integer from 1 to {MAX_TIMEOUT_SEC}")
        self._reserve_chat(chat)
        self.preferences[chat] = settings
        self._schedule()

    def settings(self, chat):
        chat = self._chat(chat)
        return asdict(self.preferences.get(chat, DEFAULT_SETTINGS))

    def configure(self, chat, *, model, effort, limit, default_timeout_sec=None):
        chat = self._chat(chat)
        previous = self.preferences.get(chat, DEFAULT_SETTINGS)
        settings = ChatSettings(
            model=_text(model, "model", 200), effort=_text(effort, "effort", 100), limit=limit,
            default_timeout_sec=previous.default_timeout_sec if default_timeout_sec is None else default_timeout_sec,
        )
        self._save_settings(chat, settings)
        return asdict(settings)

    def list(self, chat, limit=None):
        chat = self._chat(chat)
        settings = self.preferences.get(chat, DEFAULT_SETTINGS)
        if limit is not None:
            settings = replace(settings, limit=limit)
            self._save_settings(chat, settings)
        return {"limit": settings.limit, "jobs": [j.summary() for j in self.queues.get(chat, [])]}

    def _schedule(self):
        if self.closed:
            return
        counts = Counter(job.chat for job in self.active)
        queued = sorted(
            (j for jobs in self.queues.values() for j in jobs if j.status == "queued"),
            key=lambda j: j.created_at,
        )
        blockers = self.active.copy()
        for job in queued:
            if counts[job.chat] >= self.preferences.get(job.chat, DEFAULT_SETTINGS).limit:
                continue
            # Older blocked writers go first across chats; readers may pass them.
            blocked = any(job.conflicts_with(other) for other in blockers)
            blockers.append(job)
            if blocked:
                continue
            self.active.append(job)
            job.status = "starting"
            job.task = asyncio.create_task(self._run(job))
            counts[job.chat] += 1

    def _request_cancel(self, job, reason):
        if job.done.is_set() or job.cancel_reason or job.status in TERMINAL_MESSAGES:
            return
        job.cancel_reason = reason
        if job.status == "queued":
            job.status = "cancelled"
            job.finish()
            self._schedule()
        elif job.entered and job.task and not job.task.done():
            job.task.cancel()

    async def _run(self, job):
        job.entered = True
        job.started_at = time.time()
        timer = None
        try:
            if job.cancel_reason:
                raise asyncio.CancelledError
            job.note("正在启动")
            timer = asyncio.get_running_loop().call_later(job.timeout_sec, self._request_cancel, job, "timed_out")
            await self.runner(job)
            if job.cancel_reason:
                job.status = job.cancel_reason
            elif job.status not in TERMINAL_MESSAGES:
                job.status = "completed"
        except asyncio.CancelledError:
            job.status = job.cancel_reason or "cancelled"
        except Exception as exc:
            job.status = job.cancel_reason or "failed"
            if not job.cancel_reason:
                job.error = (str(exc) or type(exc).__name__)[:4000]
        finally:
            if timer:
                timer.cancel()
            pending = job.pending_steer
            if pending is not None:
                # The runner has closed the SDK client before releasing its slot.
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            if job.status == "timed_out":
                job.error = "Job timed out"
            self.active.remove(job)
            job.finish()
            self._schedule()

    async def result(self, chat, job_id, wait_sec=0):
        job = self.get_job(chat, job_id)
        if isinstance(wait_sec, bool) or not isinstance(wait_sec, (int, float)) or not 0 <= wait_sec <= 60:
            raise ValueError("wait_sec must be between 0 and 60")
        if wait_sec and not job.done.is_set():
            try:
                await asyncio.wait_for(job.done.wait(), wait_sec)
            except TimeoutError:
                pass
        return job.detail()

    async def cancel(self, chat, job_id):
        job = self.get_job(chat, job_id)
        self._request_cancel(job, "cancelled")
        await asyncio.shield(job.done.wait())
        return job.summary()

    async def steer(self, chat, job_id, instruction):
        job = self.get_job(chat, job_id)
        instruction = _text(instruction, "instruction", 100_000, True)
        if job.status != "running" or job.turn is None or job.cancel_reason:
            raise ValueError("job is not running")
        if job.pending_steer is not None and not job.pending_steer.done():
            raise ValueError("上一条调整指令尚未确认")

        def acknowledged(task):
            if job.pending_steer is task:
                job.pending_steer = None
            if not task.cancelled() and task.exception() is None and not job.done.is_set():
                job.note("已发送调整指令")

        # Losing the MCP caller cannot revoke a steer already sent to Codex.
        # Keep its acknowledgement in flight until the SDK replies or closes.
        pending = asyncio.create_task(job.turn.steer(instruction))
        job.pending_steer = pending
        pending.add_done_callback(acknowledged)
        done, _ = await asyncio.wait({pending}, timeout=STEER_ACK_TIMEOUT)
        if not done:
            raise ValueError("调整指令已发出，尚未收到确认。请查看原任务。")
        if pending.cancelled():
            raise ValueError("任务已结束，调整指令的结果未确认。")
        pending.result()
        return job.summary()

    async def shutdown(self):
        self.closed = True
        jobs = [job for entries in self.queues.values() for job in entries if not job.done.is_set()]
        for job in jobs:
            self._request_cancel(job, "cancelled")
        await asyncio.shield(asyncio.gather(*(job.done.wait() for job in jobs)))
