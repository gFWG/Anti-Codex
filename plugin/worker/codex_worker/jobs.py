"""Bounded, in-memory asynchronous job scheduling."""
from __future__ import annotations

import asyncio
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

TERMINAL = {"completed", "failed", "cancelled", "timed_out"}
MAX_JOBS = 128
MAX_CHAT_JOBS = 32
MAX_CHATS = 128
MAX_EVENTS = 100
MAX_FILES = 100
MAX_OUTPUT = 100_000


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
    prompt: str
    cwd: str
    title: str
    model: str | None
    effort: str | None
    sandbox: str
    timeout_sec: float
    thread_id: str | None
    path_key: str = field(repr=False)
    turn_id: str | None = None
    turn: object | None = None
    status: str = "queued"
    output: str = ""
    error: str | None = None
    events: list = field(default_factory=list)
    files: list = field(default_factory=list)
    events_omitted: int = 0
    files_omitted: int = 0
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    ended_at: float | None = None
    last_event_at: float | None = None
    activity: str | None = None
    task: asyncio.Task | None = field(default=None, repr=False)
    done: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    entered: bool = field(default=False, repr=False)
    cancel_reason: str | None = field(default=None, repr=False)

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

    def summary(self) -> dict:
        end = self.ended_at or time.time()
        fields = (
            "id", "title", "status", "model", "effort", "cwd", "sandbox",
            "thread_id", "turn_id", "created_at", "started_at", "ended_at",
            "last_event_at", "activity",
        )
        result = {name: getattr(self, name) for name in fields}
        result["elapsed_sec"] = max(0, end - self.started_at) if self.started_at else 0
        return result

    def detail(self) -> dict:
        output = str(self.output)
        if len(output) > MAX_OUTPUT:
            output = output[:MAX_OUTPUT] + "\n[output truncated]"
        return self.summary() | {
            "output": output, "error": self.error, "events": list(self.events),
            "files": list(self.files), "events_omitted": self.events_omitted,
            "files_omitted": self.files_omitted,
        }


class Manager:
    def __init__(self, runner):
        self.runner = runner
        self.queues = {}
        self.limits = {}
        self.active = []
        self.closed = False

    def _chat(self, chat):
        return _text(chat, "chat", 512, True)

    def _find(self, chat, job_id):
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
            self.limits.pop(old_chat, None)
        self.queues[chat] = []

    def _evict(self, jobs):
        old = min((j for j in jobs if j.done.is_set()), key=lambda j: j.ended_at, default=None)
        if old is None:
            raise ValueError("job queue is full")
        self.queues[old.chat].remove(old)

    def submit(self, chat, *, prompt, cwd, title=None, model=None, effort=None, sandbox="read-only", timeout_sec=600, thread_id=None):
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
        if sandbox not in ("read-only", "workspace-write"):
            raise ValueError("invalid sandbox")
        if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)) or not 1 <= timeout_sec <= 86400:
            raise ValueError("timeout_sec must be between 1 and 86400")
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

    def list(self, chat, limit=None):
        chat = self._chat(chat)
        if limit is not None:
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 4:
                raise ValueError("limit must be an integer from 1 to 4")
            self._reserve_chat(chat)
            self.limits[chat] = limit
            self._schedule()
        return {"limit": self.limits.get(chat, 2), "jobs": [j.summary() for j in self.queues.get(chat, [])]}

    def _eligible(self, job):
        for active in self.active:
            if job.thread_id and active.thread_id and _thread_id(active.thread_id) == job.thread_id:
                return False
            if job.sandbox == active.sandbox == "workspace-write" and _overlap(job.path_key, active.path_key):
                return False
        return True

    def _schedule(self):
        if self.closed:
            return
        counts = {chat: sum(j.chat == chat for j in self.active) for chat in self.queues}
        queued = sorted(
            (j for jobs in self.queues.values() for j in jobs if j.status == "queued"),
            key=lambda j: j.created_at,
        )
        blocked = []
        for job in queued:
            if counts[job.chat] >= self.limits.get(job.chat, 2):
                continue
            # Older blocked writers go first across chats; readers may pass them.
            conflicts = any(
                (job.thread_id and prior.thread_id == job.thread_id) or
                (job.sandbox == prior.sandbox == "workspace-write" and _overlap(job.path_key, prior.path_key))
                for prior in blocked
            )
            if conflicts or not self._eligible(job):
                blocked.append(job)
                continue
            self.active.append(job)
            job.status = "starting"
            job.task = asyncio.create_task(self._run(job))
            counts[job.chat] += 1

    def _request_cancel(self, job, reason):
        if job.done.is_set() or job.cancel_reason:
            return
        job.cancel_reason = reason
        if job.status == "queued":
            job.status = "cancelled"
            job.note("已取消")
            job.prompt = ""
            job.ended_at = time.time()
            job.done.set()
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
            elif job.status not in TERMINAL:
                job.status = "completed"
        except asyncio.CancelledError:
            job.status = job.cancel_reason or "cancelled"
        except Exception as exc:
            job.status = "failed"
            job.error = str(exc)[:4000]
        finally:
            if timer:
                timer.cancel()
            if job.status == "timed_out":
                job.error = "Job timed out"
            messages = {"completed": "已完成", "failed": "运行失败", "cancelled": "已取消", "timed_out": "运行超时"}
            job.note(messages.get(job.status, job.status))
            job.prompt = ""
            job.ended_at = time.time()
            job.turn = None
            self.active.remove(job)
            job.done.set()
            self._schedule()

    async def result(self, chat, job_id, wait_sec=0):
        job = self._find(chat, job_id)
        if isinstance(wait_sec, bool) or not isinstance(wait_sec, (int, float)) or not 0 <= wait_sec <= 60:
            raise ValueError("wait_sec must be between 0 and 60")
        if wait_sec and not job.done.is_set():
            try:
                await asyncio.wait_for(job.done.wait(), wait_sec)
            except TimeoutError:
                pass
        return job.detail()

    async def cancel(self, chat, job_id):
        job = self._find(chat, job_id)
        self._request_cancel(job, "cancelled")
        await asyncio.shield(job.done.wait())
        return job.summary()

    async def steer(self, chat, job_id, instruction):
        job = self._find(chat, job_id)
        instruction = _text(instruction, "instruction", 100_000, True)
        if job.status != "running" or job.turn is None:
            raise ValueError("job is not running")
        await job.turn.steer(instruction)
        job.note("已发送调整指令")
        return job.summary()

    async def shutdown(self):
        self.closed = True
        jobs = [job for entries in self.queues.values() for job in entries if not job.done.is_set()]
        for job in jobs:
            self._request_cancel(job, "cancelled")
        await asyncio.shield(asyncio.gather(*(job.done.wait() for job in jobs)))
