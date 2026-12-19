"""Bounded, in-memory asynchronous job scheduling."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from . import history, lifecycle

if TYPE_CHECKING:
    from .store import PersistedJob

TERMINAL_MESSAGES = {
    "completed": "已完成",
    "failed": "运行失败",
    "cancelled": "已取消",
    "timed_out": "运行超时",
    "interrupted": "Worker 重启中断",
}
MAX_JOBS = 128
MAX_CHAT_JOBS = 32
MAX_CHATS = 128
MAX_EVENTS = 100
MAX_FILES = 100
MAX_COMMANDS = 50
MAX_DIFF_BYTES = 256 * 1024
RESULT_DIFF_BYTES = 128 * 1024
WAIT_ANY_OUTPUT_BYTES = 256 * 1024
MAX_OUTPUT = 100_000
MAX_TIMEOUT_SEC = 86400
MAX_WAIT_SEC = 120
MAX_CONCURRENCY = 8
MAX_IMAGES = 8
MAX_IMAGE_BYTES = 20 * 1024 * 1024
SUPPORTED_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
MAX_OUTPUT_SCHEMA_BYTES = 64 * 1024
VALID_JOB_KINDS = ("turn", "review")
VALID_SERVICE_TIERS = ("fast", "flex")
VALID_SANDBOXES = ("read-only", "workspace-write")
VALID_STATUSES = (
    "queued",
    "starting",
    "running",
    "completed",
    "failed",
    "cancelled",
    "timed_out",
    "interrupted",
)
STEER_ACK_TIMEOUT = 30
CANCEL_WAIT_SEC = 45
SHUTDOWN_WAIT_SEC = 15
_UNSET = object()


async def _wait_done(jobs, timeout):
    try:
        async with asyncio.timeout(timeout):
            await asyncio.gather(*(job.done.wait() for job in jobs))
    except TimeoutError:
        # Only the event waiters are cancelled. The runner still owns its lock.
        pass


def _validate_wait_sec(wait_sec: float) -> float:
    if isinstance(wait_sec, bool) or not isinstance(wait_sec, (int, float)) or not 0 <= wait_sec <= MAX_WAIT_SEC:
        raise ValueError(f"wait_sec must be between 0 and {MAX_WAIT_SEC}")
    return float(wait_sec)


def _round_ts(value):
    return round(value, 3) if isinstance(value, float) else value


def _validate_job_ids(job_ids) -> list[str]:
    if isinstance(job_ids, (str, bytes)) or not isinstance(job_ids, (list, tuple)):
        raise ValueError("job_ids must be a non-empty list of job IDs")
    cleaned_ids = [_text(raw, "job_ids item", 64, True) for raw in job_ids]
    unique_ids = list(dict.fromkeys(cleaned_ids))
    if not 1 <= len(unique_ids) <= MAX_CHAT_JOBS:
        raise ValueError(f"job_ids must contain between 1 and {MAX_CHAT_JOBS} unique job IDs")
    return unique_ids


def _truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    sliced = encoded[:max_bytes].decode("utf-8", errors="ignore")
    newline = sliced.rfind("\n")
    if newline >= len(sliced) // 2:
        sliced = sliced[: newline + 1]
    return sliced, True


def _count_diff_lines(diff: str) -> tuple[int, int]:
    added = 0
    removed = 0
    lines = diff.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.startswith("--- ") and index + 1 < len(lines) and lines[index + 1].startswith("+++ "):
            index += 2
            continue
        if line.startswith(("diff --git ", "index ", "@@ ", "\\ ")):
            index += 1
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
        index += 1
    return added, removed


def _norm_diff_path(path: str) -> str:
    cleaned = path.strip().strip('"').replace("\\", "/")
    if cleaned.startswith(("a/", "b/")):
        cleaned = cleaned[2:]
    if cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _split_diff_sections(diff: str) -> list[tuple[str | None, str]]:
    lines = diff.splitlines(keepends=True)
    if not lines:
        return []
    starts = [i for i, line in enumerate(lines) if line.startswith("diff --git ")]
    if not starts:
        starts = [
            i for i in range(len(lines) - 1)
            if lines[i].startswith("--- ") and lines[i + 1].startswith("+++ ")
        ]
    if not starts:
        return [(None, diff)]
    sections = []
    for pos, start in enumerate(starts):
        end = starts[pos + 1] if pos + 1 < len(starts) else len(lines)
        chunk = "".join(lines[start:end])
        path = None
        for line in lines[start:end]:
            if line.startswith("+++ "):
                candidate = line[4:].strip()
                if candidate != "/dev/null":
                    path = _norm_diff_path(candidate)
                break
        if path is None:
            for line in lines[start:end]:
                if line.startswith("--- "):
                    candidate = line[4:].strip()
                    if candidate != "/dev/null":
                        path = _norm_diff_path(candidate)
                    break
        if path is None and lines[start].startswith("diff --git "):
            parts = lines[start].strip().split()
            if len(parts) >= 4:
                path = _norm_diff_path(parts[-1])
        sections.append((path, chunk))
    return sections


def _paths_match(section_path: str, target_path: str) -> bool:
    left = _norm_diff_path(section_path)
    right = _norm_diff_path(target_path)
    if not left or not right:
        return False
    return left == right or right.endswith("/" + left) or left.endswith("/" + right)


def _text(value, name, maximum, required=False):
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"{name} must be a non-empty string of at most {maximum} characters")
    return value.strip()


def _thread_id(value, name="thread_id"):
    if value is None:
        return None
    try:
        return str(uuid.UUID(_text(value, name, 512, True)))
    except (ValueError, AttributeError):
        raise ValueError(f"{name} must be a UUID") from None


def _canonical_path(path: Path) -> Path:
    resolved = path.resolve(strict=True)
    if sys.platform == "darwin":
        import fcntl

        try:
            fd = os.open(resolved, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
            try:
                raw = fcntl.fcntl(fd, fcntl.F_GETPATH, b"\x00" * 1024)
            finally:
                os.close(fd)
            real = os.fsdecode(raw.split(b"\x00", 1)[0])
            if real:
                return Path(real)
        except OSError:
            return resolved
    return resolved


def _reject_network_path(text, name):
    if os.name == "nt" and text.startswith(("\\\\", "//", "\\/", "/\\")):
        raise ValueError(f"{name} must not be a network or device path")


def _validate_images(images) -> tuple[str, ...]:
    if images is None:
        return ()
    if isinstance(images, (str, bytes)) or not isinstance(images, (list, tuple)):
        raise ValueError("images must be a non-empty list of absolute image file paths")
    if not 1 <= len(images) <= MAX_IMAGES:
        raise ValueError(f"images must contain between 1 and {MAX_IMAGES} items")
    paths = [_text(raw, "images item", 4096, True) for raw in images]
    for text in paths:
        _reject_network_path(text, "images item")

    # Explicitly supplied images may live outside cwd, e.g. in a screenshots folder.
    resolved_paths: list[str] = []
    for text in paths:
        path = Path(text)
        if not path.is_absolute():
            raise ValueError("images item must be an absolute path")
        if not path.is_file():
            raise ValueError(f"image file not found: {text}")
        resolved = _canonical_path(path)
        if not resolved.is_file():
            raise ValueError(f"image file not found: {text}")
        if resolved.suffix.lower() not in SUPPORTED_IMAGE_EXTENSIONS:
            raise ValueError(
                f"unsupported image format {resolved.suffix or '(none)'}; "
                f"supported: {', '.join(sorted(SUPPORTED_IMAGE_EXTENSIONS))}"
            )
        size = resolved.stat().st_size
        if size <= 0 or size > MAX_IMAGE_BYTES:
            raise ValueError(f"image file must be non-empty and at most {MAX_IMAGE_BYTES} bytes")
        resolved_paths.append(str(resolved))
    return tuple(resolved_paths)


def _validate_output_schema(output_schema) -> dict | None:
    if output_schema is None:
        return None
    if not isinstance(output_schema, dict):
        raise ValueError("output_schema must be a JSON Schema object")
    try:
        raw = json.dumps(output_schema, allow_nan=False)
    except (TypeError, ValueError):
        raise ValueError("output_schema must be a JSON-serializable object") from None
    if len(raw.encode("utf-8")) > MAX_OUTPUT_SCHEMA_BYTES:
        raise ValueError(f"output_schema exceeds {MAX_OUTPUT_SCHEMA_BYTES} bytes")
    return json.loads(raw)


def _validate_review_target(
    target_type: str,
    *,
    branch: str | None = None,
    sha: str | None = None,
    commit_title: str | None = None,
    instructions: str | None = None,
) -> tuple[dict, str]:
    if target_type == "uncommitted_changes":
        if any(v is not None for v in (branch, sha, commit_title, instructions)):
            raise ValueError("uncommitted_changes does not accept branch, sha, commit_title, or instructions")
        return {"type": "uncommittedChanges"}, "审查未提交改动"
    if target_type == "base_branch":
        if any(v is not None for v in (sha, commit_title, instructions)):
            raise ValueError("base_branch does not accept sha, commit_title, or instructions")
        cleaned_branch = _text(branch, "branch", 256, True)
        return {"type": "baseBranch", "branch": cleaned_branch}, f"审查分支差异：{cleaned_branch}"
    if target_type == "commit":
        if any(v is not None for v in (branch, instructions)):
            raise ValueError("commit does not accept branch or instructions")
        cleaned_sha = _text(sha, "sha", 128, True)
        cleaned_title = _text(commit_title, "commit_title", 200)
        payload: dict = {"type": "commit", "sha": cleaned_sha}
        if cleaned_title is not None:
            payload["title"] = cleaned_title
        return payload, f"审查提交：{cleaned_sha[:12]}"
    if target_type == "custom":
        if any(v is not None for v in (branch, sha, commit_title)):
            raise ValueError("custom does not accept branch, sha, or commit_title")
        cleaned_instructions = _text(instructions, "instructions", 100_000, True)
        return (
            {"type": "custom", "instructions": cleaned_instructions},
            cleaned_instructions.splitlines()[0][:100],
        )
    raise ValueError("invalid target_type")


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
    job_kind: str = "turn"
    service_tier: str | None = None
    ephemeral: bool = False
    fork_thread_id: str | None = field(default=None, repr=False)
    forked_from_thread_id: str | None = None
    output_schema: dict | None = field(default=None, repr=False)
    images: tuple[str, ...] = field(default=(), repr=False)
    image_count: int = 0
    review_target: dict | None = field(default=None, repr=False)
    initial_prompt: str = field(init=False, repr=False)
    turn_id: str | None = None
    turn: object | None = None
    status: str = "queued"
    output: str = ""
    token_usage: dict[str, int] | None = None
    error: str | None = None
    events: list = field(default_factory=list)
    files: list = field(default_factory=list)
    commands: list = field(default_factory=list)
    events_omitted: int = 0
    files_omitted: int = 0
    commands_omitted: int = 0
    has_shell_commands: bool = False
    turn_diff: str | None = field(default=None, repr=False)
    turn_diff_truncated: bool = False
    file_diffs: list = field(default_factory=list, repr=False)
    file_diffs_bytes: int = field(default=0, repr=False)
    file_diffs_truncated: bool = False
    _command_index: dict[str, int] = field(default_factory=dict, repr=False)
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
    restored: bool = False
    _on_persist: Callable[[Job], None] | None = field(default=None, repr=False)

    def __post_init__(self):
        self.initial_prompt = self.prompt

    def persist(self):
        if self._on_persist is not None:
            self._on_persist(self)

    def _last_activity_age_sec(self, now: float) -> float | None:
        if self.done.is_set() or self.status in TERMINAL_MESSAGES:
            return None
        candidates = [t for t in (self.last_native_event_at, self.last_event_at) if t is not None]
        anchor = max(candidates) if candidates else (self.started_at or self.created_at)
        return round(max(0.0, now - anchor), 1)

    @classmethod
    def from_persisted(cls, record: PersistedJob) -> Job:
        try:
            path_key = _workspace(_canonical_path(Path(record.cwd)))
        except OSError:
            path_key = os.path.normcase(record.cwd)
        job = cls(
            id=record.id,
            chat=record.chat,
            prompt="",
            cwd=record.cwd,
            title=record.title,
            model=record.model,
            effort=record.effort,
            sandbox=record.sandbox,
            timeout_sec=record.timeout_sec,
            thread_id=record.thread_id,
            path_key=path_key,
            job_kind=record.job_kind if record.job_kind in VALID_JOB_KINDS else "turn",
            ephemeral=bool(record.ephemeral),
            forked_from_thread_id=record.forked_from_thread_id,
            turn_id=record.turn_id,
            status=record.status,
            token_usage=record.token_usage,
            error=record.error,
            files=list(record.files),
            commands_omitted=record.command_count,
            has_shell_commands=record.has_shell_commands,
            created_at=record.created_at,
            started_at=record.started_at,
            ended_at=record.ended_at,
            last_event_at=record.last_event_at,
            activity=record.activity,
            restored=True,
        )
        job.done.set()
        return job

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

    def record_command(self, item_id, *, command, status, exit_code=None, duration_ms=None, actions=None):
        self.has_shell_commands = True
        entry = {
            "command": str(command or "")[:240],
            "status": str(status or "completed")[:50],
            "exit_code": exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else None,
            "duration_ms": duration_ms if isinstance(duration_ms, int) and not isinstance(duration_ms, bool) else None,
            "actions": [str(action)[:40] for action in (actions or ()) if action],
        }
        key = str(item_id) if item_id else None
        if key and key in self._command_index:
            self.commands[self._command_index[key]] = entry
            return
        if len(self.commands) >= MAX_COMMANDS:
            del self.commands[0]
            self.commands_omitted += 1
            self._command_index = {
                cmd_id: idx - 1
                for cmd_id, idx in self._command_index.items()
                if idx > 0
            }
        self.commands.append(entry)
        if key:
            self._command_index[key] = len(self.commands) - 1

    def set_turn_diff(self, diff: str | None):
        if not isinstance(diff, str) or not diff:
            self.turn_diff = None
            self.turn_diff_truncated = False
            return
        self.turn_diff, self.turn_diff_truncated = _truncate_utf8(diff, MAX_DIFF_BYTES)

    def record_file_diff(self, path: str, kind: str, diff: str | None):
        if not isinstance(diff, str) or not diff:
            return
        remaining = MAX_DIFF_BYTES - self.file_diffs_bytes
        if remaining <= 0:
            self.file_diffs_truncated = True
            return
        piece, truncated = _truncate_utf8(diff, remaining)
        if truncated:
            self.file_diffs_truncated = True
        if not piece:
            return
        self.file_diffs.append({"path": str(path)[:1024], "kind": str(kind)[:100], "diff": piece})
        self.file_diffs_bytes += len(piece.encode("utf-8"))

    def get_diff(self, path: str | None = None, max_bytes: int | None = None) -> tuple[str, bool, int]:
        if path is not None:
            parts = []
            for entry in self.file_diffs:
                if _paths_match(entry["path"], path):
                    chunk = entry["diff"]
                    if not chunk.lstrip().startswith(("diff --git ", "--- ")):
                        chunk = f"--- {entry['path']} ({entry['kind']})\n{chunk}"
                    parts.append(chunk)
            text = "\n".join(parts)
            if not text and self.turn_diff:
                matched = [
                    section for sec_path, section in _split_diff_sections(self.turn_diff)
                    if sec_path and _paths_match(sec_path, path)
                ]
                text = "".join(matched)
            truncated = bool(text) and (self.file_diffs_truncated or self.turn_diff_truncated)
        elif self.turn_diff:
            text, truncated = self.turn_diff, self.turn_diff_truncated
        elif self.file_diffs:
            parts = []
            for entry in self.file_diffs:
                chunk = entry["diff"]
                if not chunk.lstrip().startswith(("diff --git ", "--- ")):
                    chunk = f"--- {entry['path']} ({entry['kind']})\n{chunk}"
                parts.append(chunk)
            text = "\n".join(parts)
            truncated = self.file_diffs_truncated
        else:
            return "", False, 0

        if not text:
            return "", False, 0
        total_bytes = len(text.encode("utf-8"))
        if max_bytes is not None and total_bytes > max_bytes:
            text, _ = _truncate_utf8(text, max_bytes)
            truncated = True
        return text, truncated, total_bytes

    def _files_with_stats(self) -> list[dict]:
        stats: list[tuple[str, int, int]] = []
        if self.turn_diff:
            for sec_path, section in _split_diff_sections(self.turn_diff):
                if sec_path:
                    added, removed = _count_diff_lines(section)
                    stats.append((sec_path, added, removed))
        if not stats and self.file_diffs:
            by_path: dict[str, list[int]] = {}
            for entry in self.file_diffs:
                added, removed = _count_diff_lines(entry["diff"])
                counts = by_path.setdefault(entry["path"], [0, 0])
                counts[0] += added
                counts[1] += removed
            stats = [(path, counts[0], counts[1]) for path, counts in by_path.items()]
        enriched = []
        for item in self.files:
            copy = dict(item)
            matched = next(((a, r) for sec_path, a, r in stats if _paths_match(sec_path, item["path"])), None)
            if matched is not None:
                copy["added"], copy["removed"] = matched
            enriched.append(copy)
        return enriched

    def conflicts_with(self, other):
        if self.thread_id and other.thread_id and self.thread_id == _thread_id(other.thread_id):
            return True
        if self.fork_thread_id and other.thread_id and self.fork_thread_id == _thread_id(other.thread_id):
            return True
        if other.fork_thread_id and self.thread_id and other.fork_thread_id == _thread_id(self.thread_id):
            return True
        return self.sandbox == other.sandbox == "workspace-write" and _overlap(self.path_key, other.path_key)

    def finish(self):
        self.note(TERMINAL_MESSAGES.get(self.status, self.status))
        if self.status != "completed":
            self.token_usage = None
        self.prompt = ""
        self.output_schema = None
        self.images = ()
        self.review_target = None
        self.turn = None
        self.health = "normal"
        self.ended_at = time.time()
        self.done.set()

    def summary(self) -> dict:
        now = time.time()
        end = self.ended_at or now
        ts_fields = {
            "created_at", "started_at", "ended_at",
            "last_event_at", "last_native_event_at", "last_probe_at",
        }
        fields = (
            "id", "title", "status", "model", "effort", "cwd", "sandbox",
            "thread_id", "turn_id", "created_at", "started_at", "ended_at",
            "last_event_at", "activity", "health", "last_native_event_at", "last_probe_at",
        )
        result = {
            name: (_round_ts(getattr(self, name)) if name in ts_fields else getattr(self, name))
            for name in fields
        }
        result["job_kind"] = self.job_kind
        if self.service_tier:
            result["service_tier"] = self.service_tier
        result["ephemeral"] = self.ephemeral
        result["resumable"] = bool(self.thread_id) and not self.ephemeral
        if self.forked_from_thread_id:
            result["forked_from_thread_id"] = self.forked_from_thread_id
        if self.image_count > 0:
            result["image_count"] = self.image_count
        result["token_usage"] = self.token_usage
        result["elapsed_sec"] = round(max(0.0, end - self.started_at), 2) if self.started_at else 0
        result["last_activity_age_sec"] = self._last_activity_age_sec(now)
        if self.restored:
            result["restored"] = True
        return result

    def detail(self) -> dict:
        output = str(self.output)
        if len(output) > MAX_OUTPUT:
            output = output[:MAX_OUTPUT] + "\n[output truncated]"
        _, _, diff_bytes = self.get_diff()
        events = [{"time": _round_ts(event["time"]), "text": event["text"]} for event in self.events]
        return self.summary() | {
            "output": output,
            "error": self.error, "events": events,
            "files": self._files_with_stats(), "events_omitted": self.events_omitted,
            "files_omitted": self.files_omitted,
            "has_diff": diff_bytes > 0,
            "diff_bytes": diff_bytes,
            "has_shell_commands": self.has_shell_commands,
            "command_count": len(self.commands) + self.commands_omitted,
        }


@dataclass(frozen=True)
class ChatSettings:
    model: str | None = None
    effort: str | None = None
    service_tier: str | None = None
    default_sandbox: str = "read-only"
    default_ephemeral: bool = False
    review_ephemeral: bool = True
    concurrency: int = 2
    default_timeout_sec: int = MAX_TIMEOUT_SEC


DEFAULT_SETTINGS = ChatSettings()


class Manager:
    def __init__(self, runner, store=None):
        self.runner = runner
        self.queues = {}
        self.preferences: dict[str, ChatSettings] = {}
        self.chat_updated_at: dict[str, float] = {}
        self.active = []
        self.blocked_writes: set[str] = set()
        self.closed = False
        self.store = None
        if store is not None:
            self.attach_store(store)

    def attach_store(self, store) -> None:
        self.store = store
        loaded = store.load(max_chats=MAX_CHATS, max_chat_jobs=MAX_CHAT_JOBS, max_jobs=MAX_JOBS)
        all_chats = sorted(
            set(loaded.preferences) | set(loaded.jobs_by_chat),
            key=lambda chat: loaded.chat_updated_at.get(chat, 0.0),
            reverse=True,
        )
        for chat in all_chats:
            if chat not in self.queues and len(self.queues) >= MAX_CHATS:
                continue
            if chat not in self.queues:
                jobs = [Job.from_persisted(record) for record in loaded.jobs_by_chat.get(chat, [])]
                for job in jobs:
                    job._on_persist = self._persist_job
                self.queues[chat] = jobs
            if chat in loaded.preferences and chat not in self.preferences:
                self.preferences[chat] = loaded.preferences[chat]
            self.chat_updated_at.setdefault(chat, loaded.chat_updated_at.get(chat, 0.0))

    def _persist_job(self, job: Job) -> None:
        if self.store is None:
            return
        if job.ephemeral and (job.done.is_set() or job.status in TERMINAL_MESSAGES):
            self.store.delete_job(job.id)
        else:
            self.store.save_job(job)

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
            old_chat, _ = min(
                reclaimable,
                key=lambda entry: max(
                    max((j.ended_at or 0 for j in entry[1]), default=0),
                    self.chat_updated_at.get(entry[0], 0),
                ),
            )
            del self.queues[old_chat]
            self.preferences.pop(old_chat, None)
            self.chat_updated_at.pop(old_chat, None)
            if self.store is not None:
                self.store.delete_chat(old_chat)
        self.queues[chat] = []

    def _evict(self, jobs):
        old = min(
            (j for j in jobs if j.done.is_set()),
            key=lambda j: (0 if j.ephemeral else 1, j.ended_at or j.created_at),
            default=None,
        )
        if old is None:
            raise ValueError("job queue is full")
        self.queues[old.chat].remove(old)
        history.drop_job_cursors(old.chat, old.id)
        if self.store is not None:
            self.store.delete_job(old.id)

    def _check_thread_ref(self, chat, ref_id: str | None) -> None:
        if not ref_id:
            return
        for owner, entries in self.queues.items():
            for existing in entries:
                if existing.thread_id and _thread_id(existing.thread_id) == ref_id:
                    if owner != chat:
                        raise ValueError("thread belongs to another chat")
                    if existing.ephemeral:
                        raise ValueError("Cannot resume or fork an ephemeral thread")

    def _enqueue(
        self,
        chat,
        *,
        prompt: str,
        cwd: str,
        title: str,
        model: str | None,
        effort: str | None,
        sandbox: str,
        timeout_sec: float | None,
        thread_id: str | None,
        fork_thread_id: str | None = None,
        service_tier: str | None = None,
        ephemeral: bool = False,
        job_kind: str = "turn",
        output_schema: dict | None = None,
        images=None,
        review_target: dict | None = None,
    ) -> dict:
        if self.closed:
            raise ValueError("manager is shut down")
        asyncio.get_running_loop()
        chat = self._chat(chat)
        cwd = _text(cwd, "cwd", 4096, True)
        _reject_network_path(cwd, "cwd")
        images = _validate_images(images)
        cwd_path = Path(cwd)
        if not cwd_path.is_absolute() or not cwd_path.is_dir():
            raise ValueError("cwd must be an absolute existing directory")
        cwd_path = _canonical_path(cwd_path)
        if sandbox == "workspace-write" and cwd_path == Path(cwd_path.anchor):
            raise ValueError("cwd must not be a filesystem root for workspace-write")
        cwd = str(cwd_path)
        model = _text(model, "model", 200)
        effort = _text(effort, "effort", 100)
        service_tier = _text(service_tier, "service_tier", 50)
        if service_tier is not None and service_tier not in VALID_SERVICE_TIERS:
            raise ValueError("service_tier must be 'fast', 'flex', or null")
        thread_id = _thread_id(thread_id)
        fork_thread_id = _thread_id(fork_thread_id, "fork_thread_id")
        if thread_id and fork_thread_id:
            raise ValueError("Cannot specify both thread_id and fork_thread_id")
        if ephemeral and thread_id:
            raise ValueError("ephemeral cannot be used when resuming an existing thread_id")
        self._check_thread_ref(chat, thread_id)
        self._check_thread_ref(chat, fork_thread_id)

        defaults = self.preferences.get(chat, DEFAULT_SETTINGS)
        if thread_id is None and fork_thread_id is None:
            model = model if model is not None else defaults.model
            if effort is None and model == defaults.model:
                effort = defaults.effort
            if service_tier is None:
                service_tier = defaults.service_tier
        if sandbox not in VALID_SANDBOXES:
            raise ValueError("invalid sandbox")
        if timeout_sec is None:
            timeout_sec = defaults.default_timeout_sec
        if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)) or not 1 <= timeout_sec <= MAX_TIMEOUT_SEC:
            raise ValueError(f"timeout_sec must be between 1 and {MAX_TIMEOUT_SEC}")

        self._reserve_chat(chat)
        jobs = self.queues[chat]
        if len(jobs) >= MAX_CHAT_JOBS:
            self._evict(jobs)
        all_jobs = [j for entries in self.queues.values() for j in entries]
        if len(all_jobs) >= MAX_JOBS:
            self._evict(all_jobs)
        job = Job(
            uuid.uuid4().hex[:12], chat, prompt, cwd, title, model, effort, sandbox,
            timeout_sec, thread_id, _workspace(cwd_path),
            job_kind=job_kind,
            service_tier=service_tier,
            ephemeral=ephemeral,
            fork_thread_id=fork_thread_id,
            forked_from_thread_id=fork_thread_id,
            output_schema=output_schema,
            images=images,
            image_count=len(images),
            review_target=review_target,
            _on_persist=self._persist_job,
        )
        job.note("等待运行")
        self.chat_updated_at[chat] = time.time()
        jobs.append(job)
        self._schedule()
        if job.status == "queued":
            self._persist_job(job)
        return job.summary()

    def submit(
        self,
        chat,
        *,
        prompt,
        cwd,
        title=None,
        model=None,
        effort=None,
        service_tier=None,
        sandbox=None,
        timeout_sec=None,
        thread_id=None,
        fork_thread_id=None,
        ephemeral=None,
        output_schema=None,
        images=None,
    ):
        _text(prompt, "prompt", 100_000, True)
        defaults = self.preferences.get(self._chat(chat), DEFAULT_SETTINGS)
        resolved_sandbox = defaults.default_sandbox if sandbox is None else sandbox
        if ephemeral is None:
            resolved_ephemeral = False if thread_id is not None else defaults.default_ephemeral
        elif type(ephemeral) is not bool:
            raise ValueError("ephemeral must be a boolean")
        else:
            resolved_ephemeral = ephemeral
        resolved_title = _text(title, "title", 200) if title is not None else prompt.strip().splitlines()[0][:100]
        validated_schema = _validate_output_schema(output_schema)
        return self._enqueue(
            chat,
            prompt=prompt,
            cwd=cwd,
            title=resolved_title,
            model=model,
            effort=effort,
            service_tier=service_tier,
            sandbox=resolved_sandbox,
            timeout_sec=timeout_sec,
            thread_id=thread_id,
            fork_thread_id=fork_thread_id,
            ephemeral=resolved_ephemeral,
            job_kind="turn",
            output_schema=validated_schema,
            images=images,
        )

    async def submit_and_wait(
        self,
        chat,
        *,
        prompt,
        cwd,
        title=None,
        model=None,
        effort=None,
        service_tier=None,
        sandbox=None,
        timeout_sec=None,
        thread_id=None,
        fork_thread_id=None,
        ephemeral=None,
        output_schema=None,
        images=None,
        wait_sec=0,
    ) -> dict:
        wait = _validate_wait_sec(wait_sec)
        summary = self.submit(
            chat,
            prompt=prompt,
            cwd=cwd,
            title=title,
            model=model,
            effort=effort,
            service_tier=service_tier,
            sandbox=sandbox,
            timeout_sec=timeout_sec,
            thread_id=thread_id,
            fork_thread_id=fork_thread_id,
            ephemeral=ephemeral,
            output_schema=output_schema,
            images=images,
        )
        if not wait:
            return summary
        return await self.result(
            chat,
            summary["id"],
            wait,
            include_events=False,
            include_diff=False,
            include_commands=False,
        )

    def submit_review(
        self,
        chat,
        *,
        cwd,
        target_type="uncommitted_changes",
        branch=None,
        sha=None,
        commit_title=None,
        instructions=None,
        title=None,
        model=None,
        effort=None,
        service_tier=None,
        thread_id=None,
        ephemeral=None,
        timeout_sec=None,
    ):
        defaults = self.preferences.get(self._chat(chat), DEFAULT_SETTINGS)
        review_target, default_title = _validate_review_target(
            target_type,
            branch=branch,
            sha=sha,
            commit_title=commit_title,
            instructions=instructions,
        )
        if ephemeral is None:
            resolved_ephemeral = False if thread_id is not None else defaults.review_ephemeral
        elif type(ephemeral) is not bool:
            raise ValueError("ephemeral must be a boolean")
        else:
            resolved_ephemeral = ephemeral
        if resolved_ephemeral and thread_id is not None:
            raise ValueError("ephemeral cannot be used when reviewing on an existing thread_id")
        resolved_title = _text(title, "title", 200) if title is not None else default_title
        return self._enqueue(
            chat,
            prompt=default_title,
            cwd=cwd,
            title=resolved_title,
            model=model,
            effort=effort,
            service_tier=service_tier,
            sandbox="read-only",
            timeout_sec=timeout_sec,
            thread_id=thread_id,
            ephemeral=resolved_ephemeral,
            job_kind="review",
            review_target=review_target,
        )

    async def submit_review_and_wait(
        self,
        chat,
        *,
        cwd,
        target_type="uncommitted_changes",
        branch=None,
        sha=None,
        commit_title=None,
        instructions=None,
        title=None,
        model=None,
        effort=None,
        service_tier=None,
        thread_id=None,
        ephemeral=None,
        timeout_sec=None,
        wait_sec=0,
    ) -> dict:
        wait = _validate_wait_sec(wait_sec)
        summary = self.submit_review(
            chat,
            cwd=cwd,
            target_type=target_type,
            branch=branch,
            sha=sha,
            commit_title=commit_title,
            instructions=instructions,
            title=title,
            model=model,
            effort=effort,
            service_tier=service_tier,
            thread_id=thread_id,
            ephemeral=ephemeral,
            timeout_sec=timeout_sec,
        )
        if not wait:
            return summary
        return await self.result(
            chat,
            summary["id"],
            wait,
            include_events=False,
            include_diff=False,
            include_commands=False,
        )

    def _save_settings(self, chat, settings):
        if settings.service_tier is not None and settings.service_tier not in VALID_SERVICE_TIERS:
            raise ValueError("service_tier must be 'fast', 'flex', or null")
        if settings.default_sandbox not in VALID_SANDBOXES:
            raise ValueError("default_sandbox must be 'read-only' or 'workspace-write'")
        if type(settings.default_ephemeral) is not bool:
            raise ValueError("default_ephemeral must be a boolean")
        if type(settings.review_ephemeral) is not bool:
            raise ValueError("review_ephemeral must be a boolean")
        concurrency = settings.concurrency
        if type(concurrency) is not int or not 1 <= concurrency <= MAX_CONCURRENCY:
            raise ValueError(f"concurrency must be an integer from 1 to {MAX_CONCURRENCY}")
        timeout_sec = settings.default_timeout_sec
        if type(timeout_sec) is not int or not 1 <= timeout_sec <= MAX_TIMEOUT_SEC:
            raise ValueError(f"default_timeout_sec must be an integer from 1 to {MAX_TIMEOUT_SEC}")
        self._reserve_chat(chat)
        self.preferences[chat] = settings
        now = time.time()
        self.chat_updated_at[chat] = now
        if self.store is not None:
            self.store.save_settings(chat, settings, now)
        self._schedule()

    def settings(self, chat):
        chat = self._chat(chat)
        return asdict(self.preferences.get(chat, DEFAULT_SETTINGS))

    def configure(
        self,
        chat,
        *,
        model=_UNSET,
        effort=_UNSET,
        service_tier=_UNSET,
        default_sandbox=_UNSET,
        default_ephemeral=_UNSET,
        review_ephemeral=_UNSET,
        concurrency=_UNSET,
        default_timeout_sec=_UNSET,
    ):
        chat = self._chat(chat)
        previous = self.preferences.get(chat, DEFAULT_SETTINGS)
        settings = ChatSettings(
            model=previous.model if model is _UNSET else _text(model, "model", 200),
            effort=previous.effort if effort is _UNSET else _text(effort, "effort", 100),
            service_tier=previous.service_tier if service_tier is _UNSET else _text(service_tier, "service_tier", 50),
            default_sandbox=previous.default_sandbox if default_sandbox is _UNSET else default_sandbox,
            default_ephemeral=previous.default_ephemeral if default_ephemeral is _UNSET else default_ephemeral,
            review_ephemeral=previous.review_ephemeral if review_ephemeral is _UNSET else review_ephemeral,
            concurrency=previous.concurrency if concurrency is _UNSET else concurrency,
            default_timeout_sec=previous.default_timeout_sec if default_timeout_sec is _UNSET else default_timeout_sec,
        )
        self._save_settings(chat, settings)
        return asdict(settings)

    def list(self, chat, *, statuses=None, job_kind=None, order="asc", offset=0, limit=None):
        chat = self._chat(chat)
        status_set = None
        if statuses is not None:
            if isinstance(statuses, (str, bytes)) or not isinstance(statuses, (list, tuple)) or not statuses:
                raise ValueError("statuses must be a non-empty list of valid statuses")
            invalid = [s for s in statuses if not isinstance(s, str) or s not in VALID_STATUSES]
            if invalid:
                raise ValueError(f"invalid status: {invalid[0]}")
            status_set = set(statuses)
        if job_kind is not None and job_kind not in VALID_JOB_KINDS:
            raise ValueError("invalid job_kind")
        if order not in ("asc", "desc"):
            raise ValueError("order must be 'asc' or 'desc'")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_CHAT_JOBS
        ):
            raise ValueError(f"limit must be an integer between 1 and {MAX_CHAT_JOBS}")

        settings = self.preferences.get(chat, DEFAULT_SETTINGS)
        all_jobs = list(self.queues.get(chat, []))
        matched = [
            j
            for j in all_jobs
            if (status_set is None or j.status in status_set) and (job_kind is None or j.job_kind == job_kind)
        ]
        if order == "desc":
            matched.reverse()
        page = matched[offset : offset + limit] if limit is not None else matched[offset:]
        payload = {"concurrency": settings.concurrency, "jobs": [j.summary() for j in page]}
        if statuses is not None or job_kind is not None or order != "asc" or offset != 0 or limit is not None:
            payload["total_jobs"] = len(all_jobs)
            payload["matched_jobs"] = len(matched)
            payload["has_more"] = (offset + len(page)) < len(matched)
        return payload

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
            if counts[job.chat] >= self.preferences.get(job.chat, DEFAULT_SETTINGS).concurrency:
                continue
            # Older blocked writers go first across chats; readers may pass them.
            blocked = any(job.conflicts_with(other) for other in blockers)
            if job.sandbox == "workspace-write":
                blocked |= any(_overlap(job.path_key, path) for path in self.blocked_writes)
            blockers.append(job)
            if blocked:
                continue
            self.active.append(job)
            job.status = "starting"
            self._persist_job(job)
            job.task = asyncio.create_task(self._run(job))
            counts[job.chat] += 1

    def _request_cancel(self, job, reason):
        if job.done.is_set() or job.cancel_reason or job.status in TERMINAL_MESSAGES:
            return
        job.cancel_reason = reason
        if job.status == "queued":
            job.status = "cancelled"
            job.finish()
            self._persist_job(job)
            self._schedule()
        elif job.entered and job.task and not job.task.done():
            job.task.cancel()

    async def _run(self, job):
        failure = asyncio.Event()
        token = lifecycle.cleanup_failed.set(failure)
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
                # steer() also clears its reference in the acknowledgement callback.
                job.pending_steer = None
                await lifecycle.cancel_tasks(pending)
            if job.status == "timed_out":
                job.error = "Job timed out"
            lifecycle.cleanup_failed.reset(token)
            if failure.is_set():
                job.status = "failed"
                job.error = "Codex process tree cleanup could not be confirmed."
                if job.sandbox == "workspace-write":
                    self.blocked_writes.add(job.path_key)
                    job.error += " Overlapping writes blocked for this worker session."
            self.active.remove(job)
            job.finish()
            self.chat_updated_at[job.chat] = time.time()
            self._persist_job(job)
            self._schedule()

    async def result(
        self,
        chat,
        job_id,
        wait_sec=0,
        *,
        include_events=True,
        include_diff=False,
        include_commands=False,
        since_event_index=None,
        tail_events=None,
    ):
        if since_event_index is not None and (
            isinstance(since_event_index, bool) or not isinstance(since_event_index, int) or since_event_index < 0
        ):
            raise ValueError("since_event_index must be a non-negative integer")
        if tail_events is not None and (
            isinstance(tail_events, bool) or not isinstance(tail_events, int) or not 1 <= tail_events <= MAX_EVENTS
        ):
            raise ValueError(f"tail_events must be an integer between 1 and {MAX_EVENTS}")
        if since_event_index is not None and tail_events is not None:
            raise ValueError("Cannot specify both since_event_index and tail_events")
        job = self.get_job(chat, job_id)
        wait = _validate_wait_sec(wait_sec)
        if wait and not job.done.is_set():
            try:
                await asyncio.wait_for(job.done.wait(), wait)
            except TimeoutError:
                pass
        detail = job.detail()
        want_events = include_events or since_event_index is not None or tail_events is not None
        if not want_events:
            detail.pop("events", None)
            detail.pop("events_omitted", None)
        else:
            base_index = job.events_omitted
            all_events = detail["events"]
            detail["next_event_index"] = base_index + len(all_events)
            if since_event_index is not None:
                start = max(0, since_event_index - base_index)
                detail["events"] = all_events[start:]
                detail["events_truncated_before_cursor"] = since_event_index < base_index
            elif tail_events is not None:
                detail["events"] = all_events[-tail_events:]
        if include_commands:
            detail["commands"] = list(job.commands)
            detail["commands_omitted"] = job.commands_omitted
        if include_diff:
            diff_text, diff_truncated, _ = job.get_diff(max_bytes=RESULT_DIFF_BYTES)
            detail["diff"] = diff_text
            detail["diff_truncated"] = diff_truncated
        return detail

    async def result_many(
        self,
        chat,
        job_ids,
        wait_sec=0,
        *,
        include_events=False,
        include_diff=False,
        include_commands=False,
        since_event_index=None,
        tail_events=None,
    ) -> dict:
        chat = self._chat(chat)
        if include_diff or include_commands:
            raise ValueError("include_diff and include_commands are only supported for a single job_id")
        if since_event_index is not None or tail_events is not None:
            raise ValueError("since_event_index and tail_events are only supported for a single job_id")
        wait = _validate_wait_sec(wait_sec)
        unique_ids = _validate_job_ids(job_ids)

        watched = [self.get_job(chat, jid) for jid in unique_ids]
        if wait and all(not job.done.is_set() for job in watched):
            waiters = [asyncio.create_task(job.done.wait()) for job in watched]
            try:
                await asyncio.wait(waiters, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for waiter in waiters:
                    if not waiter.done():
                        waiter.cancel()
                await asyncio.gather(*waiters, return_exceptions=True)

        ready_jobs = [job for job in watched if job.done.is_set()]
        pending_jobs = [job for job in watched if not job.done.is_set()]

        ready = []
        for job in ready_jobs:
            detail = job.detail()
            if not include_events:
                detail.pop("events", None)
                detail.pop("events_omitted", None)
            ready.append(detail)

        if ready:
            total_bytes = sum(len(item["output"].encode("utf-8")) for item in ready)
            if total_bytes > WAIT_ANY_OUTPUT_BYTES:
                remaining = WAIT_ANY_OUTPUT_BYTES
                order = sorted(range(len(ready)), key=lambda idx: len(ready[idx]["output"].encode("utf-8")))
                notice = "\n[output truncated]"
                notice_bytes = len(notice.encode("utf-8"))
                for pos, idx in enumerate(order):
                    left = len(order) - pos
                    share = remaining // left
                    text = ready[idx]["output"]
                    encoded_len = len(text.encode("utf-8"))
                    if encoded_len <= share:
                        remaining -= encoded_len
                    else:
                        head_budget = max(0, share - notice_bytes)
                        sliced, _ = _truncate_utf8(text, head_budget)
                        ready[idx]["output"] = sliced + notice
                        ready[idx]["output_truncated"] = True
                        remaining -= len(ready[idx]["output"].encode("utf-8"))

        pending = [job.summary() for job in pending_jobs]
        return {"ready": ready, "pending": pending, "timed_out": len(ready) == 0}

    async def cancel(self, chat, job_id):
        job = self.get_job(chat, job_id)
        already_terminal = job.done.is_set() or job.status in TERMINAL_MESSAGES
        self._request_cancel(job, "cancelled")
        await _wait_done([job], CANCEL_WAIT_SEC)
        if not job.done.is_set():
            return job.summary() | {"cancelled": False, "cancel_pending": True,
                                    "already_terminal": already_terminal}
        return job.summary() | {"cancelled": job.status == "cancelled", "already_terminal": already_terminal}

    async def cancel_many(self, chat, job_ids) -> dict:
        chat = self._chat(chat)
        unique_ids = _validate_job_ids(job_ids)
        targets = [self.get_job(chat, jid) for jid in unique_ids]
        already_terminal_ids = {
            j.id for j in targets if j.done.is_set() or j.status in TERMINAL_MESSAGES
        }
        to_cancel = [j for j in targets if j.id not in already_terminal_ids]

        # Cancel queued jobs before active ones so _schedule() cannot promote a job in this batch.
        cancelled_queued = False
        for job in to_cancel:
            if job.status == "queued" and not job.done.is_set() and not job.cancel_reason:
                job.cancel_reason = "cancelled"
                job.status = "cancelled"
                job.finish()
                self._persist_job(job)
                cancelled_queued = True
        for job in to_cancel:
            if not job.done.is_set():
                self._request_cancel(job, "cancelled")
        if cancelled_queued:
            self._schedule()
        if to_cancel:
            await _wait_done(to_cancel, CANCEL_WAIT_SEC)

        pending = [j.summary() for j in to_cancel if not j.done.is_set()]
        targets = [j for j in targets if j.done.is_set() or j.id in already_terminal_ids]

        cancelled = [
            j.summary()
            for j in targets
            if j.id not in already_terminal_ids and j.status == "cancelled"
        ]
        already_terminal = [
            j.summary()
            for j in targets
            if j.id in already_terminal_ids or j.status != "cancelled"
        ]
        return {"cancelled": cancelled, "already_terminal": already_terminal, "pending": pending}

    async def steer(self, chat, job_id, instruction):
        job = self.get_job(chat, job_id)
        if job.job_kind == "review":
            raise ValueError("Native review jobs do not support steering")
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

    def delete_job(self, chat, job_id) -> dict:
        chat = self._chat(chat)
        job_id = _text(job_id, "job_id", 64, True)
        entries = self.queues.get(chat, [])
        job = next((item for item in entries if item.id == job_id), None)
        if job is None:
            return {
                "deleted_id": job_id,
                "deleted_count": 0,
                "already_absent": True,
                "remaining_jobs": len(entries),
            }
        if not job.done.is_set() or job.status not in TERMINAL_MESSAGES:
            raise ValueError("Cannot delete an active job")
        entries.remove(job)
        history.drop_job_cursors(chat, job.id)
        if self.store is not None:
            self.store.delete_job(job.id)
        return {
            "deleted_id": job.id,
            "deleted_count": 1,
            "already_absent": False,
            "remaining_jobs": len(entries),
        }

    def clear_finished(self, chat) -> dict:
        chat = self._chat(chat)
        entries = self.queues.get(chat, [])
        deleted_ids = []
        kept = []
        for job in entries:
            if job.done.is_set() and job.status in TERMINAL_MESSAGES:
                deleted_ids.append(job.id)
            else:
                kept.append(job)
        if deleted_ids:
            self.queues[chat] = kept
            history.drop_job_cursors(chat, *deleted_ids)
            if self.store is not None:
                self.store.delete_jobs(chat, deleted_ids)
        return {
            "deleted_ids": deleted_ids,
            "deleted_count": len(deleted_ids),
            "remaining_jobs": len(kept),
        }

    def clear_all_finished(self) -> dict:
        deleted_count = 0
        active_ids: set[str] = set()
        for chat, entries in list(self.queues.items()):
            deleted_ids = []
            kept = []
            for job in entries:
                if job.done.is_set() and job.status in TERMINAL_MESSAGES:
                    deleted_ids.append(job.id)
                else:
                    kept.append(job)
                    active_ids.add(job.id)
            if deleted_ids:
                self.queues[chat] = kept
                history.drop_job_cursors(chat, *deleted_ids)
                deleted_count += len(deleted_ids)
        db_deleted = 0
        if self.store is not None:
            db_deleted = self.store.delete_all_finished_jobs(active_ids)
            self.store.compact()
        return {
            "deleted_count": deleted_count,
            "db_deleted_count": db_deleted,
            "remaining_active_jobs": len(active_ids),
        }

    def compact_store(self) -> None:
        if self.store is not None:
            self.store.compact()

    async def shutdown(self):
        self.closed = True
        jobs = [job for entries in self.queues.values() for job in entries if not job.done.is_set()]
        for job in jobs:
            self._request_cancel(job, "cancelled")
        await _wait_done(jobs, SHUTDOWN_WAIT_SEC)
        if self.store is not None:
            self.store.close()
            self.store = None
