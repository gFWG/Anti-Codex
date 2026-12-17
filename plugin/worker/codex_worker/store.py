"""Lightweight SQLite WAL persistence for chat settings and job index."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from typing import TYPE_CHECKING, BinaryIO
import uuid

from .jobs import (
    ChatSettings,
    MAX_CONCURRENCY,
    MAX_FILES,
    MAX_TIMEOUT_SEC,
    TERMINAL_MESSAGES,
    VALID_SANDBOXES,
    VALID_SERVICE_TIERS,
)

if TYPE_CHECKING:
    from .jobs import Job

SCHEMA_VERSION = 3

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS chat_settings (
    chat TEXT PRIMARY KEY,
    model TEXT,
    effort TEXT,
    service_tier TEXT,
    default_sandbox TEXT NOT NULL DEFAULT 'read-only',
    default_ephemeral INTEGER NOT NULL DEFAULT 0,
    review_ephemeral INTEGER NOT NULL DEFAULT 1,
    concurrency INTEGER NOT NULL,
    default_timeout_sec INTEGER NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS job_index (
    id TEXT PRIMARY KEY,
    chat TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL,
    model TEXT,
    effort TEXT,
    cwd TEXT NOT NULL,
    sandbox TEXT NOT NULL,
    timeout_sec REAL NOT NULL,
    thread_id TEXT,
    turn_id TEXT,
    created_at REAL NOT NULL,
    started_at REAL,
    ended_at REAL,
    last_event_at REAL,
    activity TEXT,
    error TEXT,
    token_usage_json TEXT,
    files_json TEXT,
    has_shell_commands INTEGER NOT NULL DEFAULT 0,
    command_count INTEGER NOT NULL DEFAULT 0,
    ephemeral INTEGER NOT NULL DEFAULT 0,
    forked_from_thread_id TEXT,
    job_kind TEXT NOT NULL DEFAULT 'turn',
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_job_index_chat_created ON job_index (chat, created_at);
CREATE INDEX IF NOT EXISTS idx_job_index_updated ON job_index (updated_at);
"""

_CHAT_SETTINGS_MIGRATIONS = (
    ("service_tier", "TEXT"),
    ("default_sandbox", "TEXT NOT NULL DEFAULT 'read-only'"),
    ("default_ephemeral", "INTEGER NOT NULL DEFAULT 0"),
    ("review_ephemeral", "INTEGER NOT NULL DEFAULT 1"),
)

_JOB_INDEX_MIGRATIONS = (
    ("ephemeral", "INTEGER NOT NULL DEFAULT 0"),
    ("forked_from_thread_id", "TEXT"),
    ("job_kind", "TEXT NOT NULL DEFAULT 'turn'"),
)


def _migrate(conn: sqlite3.Connection) -> None:
    existing_settings = {row["name"] for row in conn.execute("PRAGMA table_info(chat_settings)").fetchall()}
    for column, definition in _CHAT_SETTINGS_MIGRATIONS:
        if column not in existing_settings:
            conn.execute(f"ALTER TABLE chat_settings ADD COLUMN {column} {definition}")
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(job_index)").fetchall()}
    for column, definition in _JOB_INDEX_MIGRATIONS:
        if column not in existing:
            conn.execute(f"ALTER TABLE job_index ADD COLUMN {column} {definition}")


@dataclass(frozen=True)
class PersistedJob:
    id: str
    chat: str
    title: str
    status: str
    model: str | None
    effort: str | None
    cwd: str
    sandbox: str
    timeout_sec: float
    thread_id: str | None
    turn_id: str | None
    created_at: float
    started_at: float | None
    ended_at: float | None
    last_event_at: float | None
    activity: str | None
    error: str | None
    token_usage: dict[str, int] | None
    files: list[dict[str, str]]
    has_shell_commands: bool
    command_count: int
    ephemeral: bool = False
    forked_from_thread_id: str | None = None
    job_kind: str = "turn"


@dataclass
class LoadedState:
    preferences: dict[str, ChatSettings]
    chat_updated_at: dict[str, float]
    jobs_by_chat: dict[str, list[PersistedJob]]


def _warn(message: str) -> None:
    print(f"[codex-worker] {message}", file=sys.stderr, flush=True)


def _backup_corrupt_db(path: Path) -> None:
    stamp = int(time.time())
    suffix = 0
    while True:
        candidate = path.with_name(f"{path.name}.corrupt-{stamp}" + (f"-{suffix}" if suffix else ""))
        if not candidate.exists():
            break
        suffix += 1
    path.replace(candidate)
    for sidecar in ("-wal", "-shm", "-journal"):
        sidecar_path = Path(f"{path}{sidecar}")
        try:
            if sidecar_path.exists():
                sidecar_path.replace(Path(f"{candidate}{sidecar}"))
        except OSError as exc:
            _warn(f"Failed to back up {sidecar_path}: {exc}")
    _warn(f"Backed up corrupt state database to {candidate}")


def _lock_instance(handle: BinaryIO) -> None:
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _thread_uuid(row: sqlite3.Row, field: str) -> str | None:
    value = row[field]
    if value is None:
        return None
    if isinstance(value, str):
        try:
            return str(uuid.UUID(value))
        except ValueError:
            pass
    _warn(f"Ignoring invalid {field} for job {row['id']}")
    return None


def _parse_token_usage(raw: str | None) -> dict[str, int] | None:
    if not raw:
        return None
    data = json.loads(raw)
    if not isinstance(data, dict):
        return None
    parsed: dict[str, int] = {}
    for key in ("input_tokens", "output_tokens", "total_tokens"):
        value = data.get(key)
        if type(value) is not int or value < 0:
            return None
        parsed[key] = value
    return parsed


def _parse_files(raw: str | None) -> list[dict[str, str]]:
    if not raw:
        return []
    data = json.loads(raw)
    if not isinstance(data, list):
        return []
    result: list[dict[str, str]] = []
    for item in data[:MAX_FILES]:
        if isinstance(item, dict) and isinstance(item.get("path"), str) and isinstance(item.get("kind"), str):
            result.append({"path": item["path"][:1024], "kind": item["kind"][:100]})
    return result


class StateStore:
    """SQLite-backed eager persistence store for chat settings and job metadata."""

    def __init__(self, path: str | Path):
        self._lock_file: BinaryIO | None = None
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn: sqlite3.Connection | None = self._open_connection()

    @classmethod
    def open_default(cls) -> StateStore | None:
        raw = os.environ.get("PLUGIN_DATA")
        if not isinstance(raw, str) or not raw.strip():
            return None
        try:
            directory = Path(raw.strip())
            directory.mkdir(parents=True, exist_ok=True)
            handle = (directory / "state.lock").open("a+b")
            try:
                try:
                    _lock_instance(handle)
                except (PermissionError, BlockingIOError) as exc:
                    _warn(f"Another Worker instance is running ({exc}); continuing in-memory without persistence.")
                    return None
                store = cls(directory / "state.db")
                store._lock_file = handle
                handle = None
                return store
            finally:
                if handle is not None:
                    handle.close()
        except (OSError, sqlite3.Error) as exc:
            _warn(f"State persistence disabled ({exc}); continuing in-memory.")
            return None

    def _connect_and_init(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=0.25, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            with conn:
                conn.executescript(_SCHEMA_SQL)
                _migrate(conn)
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.execute("PRAGMA busy_timeout=5000")
        except Exception:
            conn.close()
            raise
        return conn

    def _open_connection(self) -> sqlite3.Connection:
        try:
            for _ in range(3):
                try:
                    return self._connect_and_init()
                except sqlite3.OperationalError:
                    time.sleep(0.5)
            return self._connect_and_init()
        except sqlite3.OperationalError:
            raise
        except sqlite3.DatabaseError as exc:
            _warn(f"State database {self.path} is unreadable ({exc}); recreating.")
            _backup_corrupt_db(self.path)
            return self._connect_and_init()

    def load(self, *, max_chats: int, max_chat_jobs: int, max_jobs: int) -> LoadedState:
        preferences: dict[str, ChatSettings] = {}
        chat_updated_at: dict[str, float] = {}
        raw_jobs_by_chat: dict[str, list[tuple[PersistedJob, float]]] = {}
        if self._conn is None:
            return LoadedState(preferences, chat_updated_at, {})

        try:
            settings_rows = self._conn.execute(
                "SELECT chat, model, effort, service_tier, default_sandbox, "
                "default_ephemeral, review_ephemeral, concurrency, default_timeout_sec, updated_at FROM chat_settings"
            ).fetchall()
            job_rows = self._conn.execute(
                "SELECT id, chat, title, status, model, effort, cwd, sandbox, timeout_sec, "
                "thread_id, turn_id, created_at, started_at, ended_at, last_event_at, "
                "activity, error, token_usage_json, files_json, has_shell_commands, "
                "command_count, ephemeral, forked_from_thread_id, job_kind, updated_at FROM job_index"
            ).fetchall()
        except sqlite3.Error as exc:
            _warn(f"Failed to load state from {self.path}: {exc}")
            return LoadedState({}, {}, {})

        for row in settings_rows:
            try:
                chat = row["chat"]
                concurrency = row["concurrency"]
                timeout_sec = row["default_timeout_sec"]
                updated_at = float(row["updated_at"])
                if not isinstance(chat, str) or not chat.strip():
                    continue
                if type(concurrency) is not int or not 1 <= concurrency <= MAX_CONCURRENCY:
                    continue
                if type(timeout_sec) is not int or not 1 <= timeout_sec <= MAX_TIMEOUT_SEC:
                    continue
                model = row["model"] if isinstance(row["model"], str) and row["model"].strip() else None
                effort = row["effort"] if isinstance(row["effort"], str) and row["effort"].strip() else None
                raw_tier = row["service_tier"].strip() if isinstance(row["service_tier"], str) else None
                service_tier = raw_tier if raw_tier in VALID_SERVICE_TIERS else None
                raw_sandbox = row["default_sandbox"]
                default_sandbox = raw_sandbox if raw_sandbox in VALID_SANDBOXES else "read-only"
                default_ephemeral = bool(row["default_ephemeral"])
                review_ephemeral = bool(row["review_ephemeral"])
                preferences[chat] = ChatSettings(
                    model=model,
                    effort=effort,
                    service_tier=service_tier,
                    default_sandbox=default_sandbox,
                    default_ephemeral=default_ephemeral,
                    review_ephemeral=review_ephemeral,
                    concurrency=concurrency,
                    default_timeout_sec=timeout_sec,
                )
                chat_updated_at[chat] = max(chat_updated_at.get(chat, 0.0), updated_at)
            except (TypeError, ValueError) as exc:
                _warn(f"Skipping malformed chat_settings row: {exc}")

        for row in job_rows:
            try:
                job_id = row["id"]
                chat = row["chat"]
                title = row["title"]
                status = row["status"]
                cwd = row["cwd"]
                sandbox = row["sandbox"]
                timeout_sec = float(row["timeout_sec"])
                created_at = float(row["created_at"])
                updated_at = float(row["updated_at"])
                if not all(isinstance(v, str) and v for v in (job_id, chat, title, status, cwd, sandbox)):
                    continue
                if sandbox not in ("read-only", "workspace-write"):
                    continue
                started_at = float(row["started_at"]) if row["started_at"] is not None else None
                ended_at = float(row["ended_at"]) if row["ended_at"] is not None else None
                last_event_at = float(row["last_event_at"]) if row["last_event_at"] is not None else None
                thread_id = _thread_uuid(row, "thread_id")
                turn_id = row["turn_id"] if isinstance(row["turn_id"], str) and row["turn_id"] else None
                model = row["model"] if isinstance(row["model"], str) and row["model"] else None
                effort = row["effort"] if isinstance(row["effort"], str) and row["effort"] else None
                activity = row["activity"] if isinstance(row["activity"], str) else None
                error = row["error"] if isinstance(row["error"], str) else None
                token_usage = _parse_token_usage(row["token_usage_json"])
                files = _parse_files(row["files_json"])
                has_shell_commands = bool(row["has_shell_commands"])
                command_count = max(0, int(row["command_count"] or 0))
                ephemeral = bool(row["ephemeral"])
                forked_from_thread_id = _thread_uuid(row, "forked_from_thread_id")
                job_kind = row["job_kind"] if row["job_kind"] in ("turn", "review") else "turn"

                if ephemeral and status in TERMINAL_MESSAGES:
                    continue
                if ended_at is None:
                    ended_at = next(t for t in (last_event_at, started_at, created_at) if t is not None)
                if status not in TERMINAL_MESSAGES:
                    status = "interrupted"
                    activity = "Worker 重启中断"
                    token_usage = None
                    if not error:
                        if ephemeral:
                            error = "Worker 重启导致临时会话任务中断（无持久化记录可恢复）。请检查工作区后重新提交。"
                        elif thread_id:
                            error = "Worker 重启导致任务中断。继续前请先检查工作区与原会话（thread_id）。"
                        else:
                            error = "Worker 重启导致排队任务中断（尚未提交到 Codex）。"

                record = PersistedJob(
                    id=job_id,
                    chat=chat,
                    title=title,
                    status=status,
                    model=model,
                    effort=effort,
                    cwd=cwd,
                    sandbox=sandbox,
                    timeout_sec=timeout_sec,
                    thread_id=thread_id,
                    turn_id=turn_id,
                    created_at=created_at,
                    started_at=started_at,
                    ended_at=ended_at,
                    last_event_at=last_event_at,
                    activity=activity,
                    error=error,
                    token_usage=token_usage,
                    files=files,
                    has_shell_commands=has_shell_commands,
                    command_count=command_count,
                    ephemeral=ephemeral,
                    forked_from_thread_id=forked_from_thread_id,
                    job_kind=job_kind,
                )
                raw_jobs_by_chat.setdefault(chat, []).append((record, updated_at))
                chat_updated_at[chat] = max(chat_updated_at.get(chat, 0.0), updated_at, created_at)
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                _warn(f"Skipping malformed job_index row: {exc}")

        all_chats = set(preferences) | set(raw_jobs_by_chat)
        ranked_chats = sorted(all_chats, key=lambda c: chat_updated_at.get(c, 0.0), reverse=True)[:max_chats]
        kept_chats = set(ranked_chats)

        preferences = {c: preferences[c] for c in ranked_chats if c in preferences}
        chat_updated_at = {c: chat_updated_at.get(c, 0.0) for c in ranked_chats}

        per_chat_trimmed: list[PersistedJob] = []
        for chat in ranked_chats:
            entries = sorted(
                (rec for rec, _ in raw_jobs_by_chat.get(chat, [])),
                key=lambda r: r.created_at,
                reverse=True,
            )[:max_chat_jobs]
            per_chat_trimmed.extend(entries)

        if len(per_chat_trimmed) > max_jobs:
            per_chat_trimmed.sort(key=lambda r: r.created_at, reverse=True)
            per_chat_trimmed = per_chat_trimmed[:max_jobs]

        jobs_by_chat: dict[str, list[PersistedJob]] = {c: [] for c in kept_chats if c in raw_jobs_by_chat}
        for rec in per_chat_trimmed:
            jobs_by_chat.setdefault(rec.chat, []).append(rec)
        for entries in jobs_by_chat.values():
            entries.sort(key=lambda r: r.created_at)

        return LoadedState(preferences=preferences, chat_updated_at=chat_updated_at, jobs_by_chat=jobs_by_chat)

    def save_settings(self, chat: str, settings: ChatSettings, updated_at: float) -> None:
        if self._conn is None:
            return
        try:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO chat_settings (
                        chat, model, effort, service_tier, default_sandbox,
                        default_ephemeral, review_ephemeral, concurrency, default_timeout_sec, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(chat) DO UPDATE SET
                        model = excluded.model,
                        effort = excluded.effort,
                        service_tier = excluded.service_tier,
                        default_sandbox = excluded.default_sandbox,
                        default_ephemeral = excluded.default_ephemeral,
                        review_ephemeral = excluded.review_ephemeral,
                        concurrency = excluded.concurrency,
                        default_timeout_sec = excluded.default_timeout_sec,
                        updated_at = excluded.updated_at
                    """,
                    (
                        chat,
                        settings.model,
                        settings.effort,
                        settings.service_tier,
                        settings.default_sandbox,
                        1 if settings.default_ephemeral else 0,
                        1 if settings.review_ephemeral else 0,
                        settings.concurrency,
                        settings.default_timeout_sec,
                        updated_at,
                    ),
                )
        except sqlite3.Error as exc:
            _warn(f"Failed to persist settings for {chat}: {exc}")

    def save_job(self, job: Job) -> None:
        if self._conn is None:
            return
        now = time.time()
        files_payload = [
            {"path": str(item["path"])[:1024], "kind": str(item["kind"])[:100]}
            for item in (job.files or [])[:MAX_FILES]
            if isinstance(item, dict) and "path" in item and "kind" in item
        ]
        token_usage_json = (
            json.dumps(job.token_usage, separators=(",", ":"))
            if job.token_usage is not None
            else None
        )
        files_json = json.dumps(files_payload, separators=(",", ":"))
        command_count = len(job.commands) + job.commands_omitted
        try:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO job_index (
                        id, chat, title, status, model, effort, cwd, sandbox, timeout_sec,
                        thread_id, turn_id, created_at, started_at, ended_at, last_event_at,
                        activity, error, token_usage_json, files_json, has_shell_commands,
                        command_count, ephemeral, forked_from_thread_id, job_kind, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        chat = excluded.chat,
                        title = excluded.title,
                        status = excluded.status,
                        model = excluded.model,
                        effort = excluded.effort,
                        cwd = excluded.cwd,
                        sandbox = excluded.sandbox,
                        timeout_sec = excluded.timeout_sec,
                        thread_id = excluded.thread_id,
                        turn_id = excluded.turn_id,
                        created_at = excluded.created_at,
                        started_at = excluded.started_at,
                        ended_at = excluded.ended_at,
                        last_event_at = excluded.last_event_at,
                        activity = excluded.activity,
                        error = excluded.error,
                        token_usage_json = excluded.token_usage_json,
                        files_json = excluded.files_json,
                        has_shell_commands = excluded.has_shell_commands,
                        command_count = excluded.command_count,
                        ephemeral = excluded.ephemeral,
                        forked_from_thread_id = excluded.forked_from_thread_id,
                        job_kind = excluded.job_kind,
                        updated_at = excluded.updated_at
                    """,
                    (
                        job.id,
                        job.chat,
                        job.title,
                        job.status,
                        job.model,
                        job.effort,
                        job.cwd,
                        job.sandbox,
                        float(job.timeout_sec),
                        job.thread_id,
                        job.turn_id,
                        float(job.created_at),
                        job.started_at,
                        job.ended_at,
                        job.last_event_at,
                        job.activity,
                        job.error,
                        token_usage_json,
                        files_json,
                        1 if job.has_shell_commands else 0,
                        command_count,
                        1 if getattr(job, "ephemeral", False) else 0,
                        getattr(job, "forked_from_thread_id", None),
                        getattr(job, "job_kind", "turn"),
                        now,
                    ),
                )
        except sqlite3.Error as exc:
            _warn(f"Failed to persist job {job.id}: {exc}")

    def delete_job(self, job_id: str) -> None:
        if self._conn is None:
            return
        try:
            with self._conn:
                self._conn.execute("DELETE FROM job_index WHERE id = ?", (job_id,))
        except sqlite3.Error as exc:
            _warn(f"Failed to delete job {job_id}: {exc}")

    def delete_jobs(self, chat: str, job_ids: list[str]) -> None:
        if self._conn is None or not job_ids:
            return
        placeholders = ",".join("?" for _ in job_ids)
        try:
            with self._conn:
                self._conn.execute(
                    f"DELETE FROM job_index WHERE chat = ? AND id IN ({placeholders})",
                    (chat, *job_ids),
                )
        except sqlite3.Error as exc:
            _warn(f"Failed to delete jobs for {chat}: {exc}")

    def delete_all_finished_jobs(self, active_job_ids: set[str]) -> int:
        if self._conn is None:
            return 0
        try:
            with self._conn:
                if not active_job_ids:
                    cursor = self._conn.execute("DELETE FROM job_index")
                else:
                    ordered = tuple(sorted(active_job_ids))
                    placeholders = ",".join("?" for _ in ordered)
                    cursor = self._conn.execute(
                        f"DELETE FROM job_index WHERE id NOT IN ({placeholders})",
                        ordered,
                    )
                return max(0, int(cursor.rowcount or 0))
        except sqlite3.Error as exc:
            _warn(f"Failed to clear finished jobs: {exc}")
            return 0

    def compact(self) -> None:
        if self._conn is None:
            return
        try:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self._conn.execute("VACUUM")
        except sqlite3.Error as exc:
            _warn(f"Failed to compact state database: {exc}")

    def delete_chat(self, chat: str) -> None:
        if self._conn is None:
            return
        try:
            with self._conn:
                self._conn.execute("DELETE FROM job_index WHERE chat = ?", (chat,))
                self._conn.execute("DELETE FROM chat_settings WHERE chat = ?", (chat,))
        except sqlite3.Error as exc:
            _warn(f"Failed to delete chat {chat}: {exc}")

    def close(self) -> None:
        if self._conn is None:
            return
        conn = self._conn
        self._conn = None
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
        try:
            conn.close()
        except sqlite3.Error:
            pass
        finally:
            if self._lock_file is not None:
                self._lock_file.close()
                self._lock_file = None
