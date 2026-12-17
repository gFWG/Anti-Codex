"""Read a job's conversation history without resuming or subscribing to it."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import json
import os
from pathlib import Path
import secrets
import sys
from typing import TYPE_CHECKING

from openai_codex.async_client import AsyncCodexClient
from openai_codex.errors import CodexError, MethodNotFoundError
from openai_codex.generated.v2_all import ThreadTurnsListResponse, Turn
from pydantic import ValidationError

from . import runtime

if TYPE_CHECKING:
    from .jobs import Job


_TURNS_PER_PAGE = 4
_MAX_SEEK_PAGES = 3
_READ_TIMEOUT = 7
_PAYLOAD_BYTES = 448 * 1024
_MAX_CURSOR_ENTRIES = 256
_MAX_CURSOR_BYTES = 64 * 1024 * 1024
_EXPIRED = "历史游标已失效，请重新加载历史。"
_SEEKING = "正在定位此任务在会话中的轮次。"
_UNAVAILABLE = "Codex 暂无此任务的可读历史。"
_READ_FAILED = "读取 Codex 历史失败，请重试。"


class HistoryCursorExpired(ValueError):
    pass


@dataclass(frozen=True)
class _Page:
    cursor: str | None = None
    anchored: bool = False
    legacy: bool = False


@dataclass(frozen=True)
class _Message:
    id: str
    role: str
    text: str
    fallback: bool = False


@dataclass(frozen=True)
class _Turn:
    id: str
    messages: tuple[_Message, ...]
    current: bool = False


@dataclass(frozen=True)
class _Buffer:
    turns: tuple[_Turn, ...]
    after: _Page | None


@dataclass(frozen=True)
class _Body:
    text: str
    offset: int


_Scope = tuple[str, str, str | None, str | None]
_Position = _Page | _Buffer | _Body
_cursors: OrderedDict[str, tuple[_Scope, _Position, int]] = OrderedDict()
_cursor_bytes = 0
# Prevent parallel sidebars from starting unbounded native readers. This semaphore
# is separate from both the job execution queue and Antigravity's view limit.
_readers = asyncio.Semaphore(2)


def _cursor(scope: _Scope, position: _Position | None, issued: set[str]) -> str | None:
    global _cursor_bytes
    if position is None:
        return None
    if isinstance(position, _Body):
        size = sys.getsizeof(position.text)
    elif isinstance(position, _Buffer):
        size = sum(sys.getsizeof(message.text) for turn in position.turns for message in turn.messages)
    else:
        size = sys.getsizeof(position.cursor)
    # Keep every continuation in the current response usable, even if a single
    # native page is larger than the normal cache budget.
    while len(_cursors) >= _MAX_CURSOR_ENTRIES or _cursor_bytes + size > _MAX_CURSOR_BYTES:
        victim = next((key for key in _cursors if key not in issued), None)
        if victim is None:
            break
        _cursor_bytes -= _cursors.pop(victim)[2]
    key = secrets.token_urlsafe(24)
    _cursors[key] = (scope, position, size)
    _cursor_bytes += size
    issued.add(key)
    return key


def _get_cursor(scope: _Scope, cursor: str) -> _Position:
    entry = _cursors.get(cursor) if len(cursor) == 32 else None
    if entry is None or entry[0] != scope:
        raise HistoryCursorExpired(_EXPIRED)
    _cursors.move_to_end(cursor)
    return entry[1]


def drop_job_cursors(chat: str, *job_ids: str) -> None:
    """Drop cached history pagination cursors belonging to the given job IDs."""
    global _cursor_bytes
    if not job_ids:
        return
    targets = set(job_ids)
    victims = [key for key, (scope, _, _) in _cursors.items() if scope[0] == chat and scope[1] in targets]
    for key in victims:
        _cursor_bytes = max(0, _cursor_bytes - _cursors.pop(key)[2])


def clear_cursors() -> int:
    """Clear all cached history pagination cursors."""
    global _cursor_bytes
    count = len(_cursors)
    _cursors.clear()
    _cursor_bytes = 0
    return count


def _native_messages(turn: Turn) -> list[_Message]:
    messages = {}
    for wrapped in turn.items:
        item = wrapped.root
        if item.type == "userMessage":
            parts = []
            for raw in item.content:
                part = raw.root
                if part.type == "text" and part.text:
                    parts.append(part.text)
                elif part.type == "localImage" and part.path:
                    parts.append(f"[图片: {Path(part.path).name or part.path}]")
                elif part.type == "image":
                    parts.append("[图片]")
            body = "\n".join(parts)
            if body:
                messages[item.id] = _Message(item.id, "user", body)
        elif item.type == "agentMessage" and item.text:
            phase = getattr(item.phase, "value", item.phase)
            if phase in (None, "final_answer"):
                messages[item.id] = _Message(item.id, "assistant", item.text)
        elif item.type == "enteredReviewMode":
            review = getattr(item, "review", "")
            label = f"[代码审查] {review}" if review else "[代码审查]"
            messages[item.id] = _Message(item.id, "user", label)
        elif item.type == "exitedReviewMode" and getattr(item, "review", ""):
            messages[item.id] = _Message(item.id, "assistant", item.review)
    return list(messages.values())


def _display_turn(turn: Turn | None, job: Job) -> _Turn:
    current = turn is None or turn.id == job.turn_id
    turn_id = turn.id if turn is not None else job.turn_id or f"job:{job.id}"
    messages = _native_messages(turn) if turn is not None else []
    if not any(item.role == "user" for item in messages):
        original = job.initial_prompt if current else ""
        missing_text = "重启前未保存提示词原文" if (current and getattr(job, "restored", False)) else "原文不可用"
        messages.insert(0, _Message(
            f"{turn_id}:input-unavailable" if not current else f"job:{job.id}:input",
            "user", original or missing_text, fallback=True,
        ))
    if current and job.output and not any(item.role == "assistant" for item in messages):
        messages.append(_Message(f"job:{job.id}:output", "assistant", job.output, fallback=True))
    return _Turn(turn_id, tuple(messages), current)


def _json_size(value) -> int:
    # Count ASCII-escaped JSON. This is conservative for transports that emit UTF-8.
    return len(json.dumps(value, separators=(",", ":")))


def _take_text(text: str, offset: int) -> tuple[str, int]:
    low, high = offset, min(len(text), offset + _PAYLOAD_BYTES // 2)
    while low < high:
        middle = (low + high + 1) // 2
        if _json_size(text[offset:middle]) <= _PAYLOAD_BYTES // 2:
            low = middle
        else:
            high = middle - 1
    return text[offset:low], low


def _pack(scope: _Scope, pending: _Buffer, notice: str | None = None) -> dict:
    issued = set()
    turns = []
    remaining = _PAYLOAD_BYTES - 1024
    after = pending.after
    for index, turn in enumerate(pending.turns):
        serialized = {"id": turn.id, "current": turn.current, "messages": []}
        # Reserve the turn wrapper and separators before adding any text.
        turn_size = _json_size(serialized) + 2
        start_budget = remaining - turn_size
        for offset, item in enumerate(reversed(turn.messages)):
            message = {"id": item.id, "role": item.role, "text": item.text, "fallback": item.fallback}
            end = len(item.text)
            if _json_size(message) > _PAYLOAD_BYTES // 2:
                message["text"], end = _take_text(item.text, 0)
            size = _json_size(message) + 64  # separator and optional body cursor
            if size > start_budget and (turns or serialized["messages"]):
                unread = _Turn(turn.id, turn.messages[:len(turn.messages) - offset], turn.current)
                after = _Buffer((unread, *pending.turns[index + 1:]), pending.after)
                break
            if end < len(item.text):
                message["more_cursor"] = _cursor(scope, _Body(item.text, end), issued)
            serialized["messages"].append(message)
            start_budget -= size
        if serialized["messages"]:
            serialized["messages"].reverse()
            turns.append(serialized)
            remaining = start_budget
        if isinstance(after, _Buffer):
            break
    turns.reverse()
    return {"turns": turns, "next_cursor": _cursor(scope, after, issued), "notice": notice}


def _legacy_page(snapshot, job: Job, page: _Page) -> tuple[list[Turn], _Page | None, bool]:
    if snapshot.thread.id != job.thread_id:
        return [], None, False
    older = []
    sought_id = page.cursor if page.anchored else job.turn_id
    found = False
    for turn in reversed(snapshot.thread.turns):
        if found:
            older.append(turn)
        elif turn.id == sought_id:
            found = True
            if not page.anchored:
                older.append(turn)
        if len(older) > _TURNS_PER_PAGE:
            return older[:-1], _Page(older[-2].id, True, True), True
    return older, None, found


async def _read_page(job: Job, page: _Page) -> tuple[list[Turn], _Page | None, bool]:
    cwd = job.cwd if Path(job.cwd).is_dir() else (os.environ.get("PLUGIN_DATA") or ".")
    client = AsyncCodexClient(runtime.config(cwd))
    async with runtime.owned_client(client, entry_timeout=_READ_TIMEOUT) as reader:
        await reader.initialize()
        if not page.legacy:
            position = page.cursor
            try:
                for _ in range(_MAX_SEEK_PAGES):
                    native = await reader.request(
                        "thread/turns/list",
                        {"threadId": job.thread_id, "cursor": position, "limit": _TURNS_PER_PAGE,
                         "sortDirection": "desc", "itemsView": "full"},
                        response_model=ThreadTurnsListResponse,
                    )
                    if position is not None and native.next_cursor == position:
                        raise ValueError(_READ_FAILED)
                    for index, turn in enumerate(native.data):
                        if page.anchored or turn.id == job.turn_id:
                            following = _Page(native.next_cursor, True) if native.next_cursor is not None else None
                            return native.data[index:], following, True
                    position = native.next_cursor
                    if position is None:
                        return [], None, page.anchored
                return [], _Page(position, page.anchored), page.anchored
            except MethodNotFoundError:
                if page.anchored:
                    raise HistoryCursorExpired(_EXPIRED) from None
                # Only a declared missing method triggers the pre-pagination protocol.
        snapshot = await reader.thread_read(job.thread_id, include_turns=True)
        return _legacy_page(snapshot, job, page)


async def read_history(owner_chat: str, job: Job, cursor: str | None = None) -> dict:
    if owner_chat != job.chat:
        raise ValueError("当前聊天无法读取此任务的历史。")
    scope = (owner_chat, job.id, job.thread_id, job.turn_id)
    position = _get_cursor(scope, cursor) if cursor is not None else _Page()
    if isinstance(position, _Body):
        text, end = _take_text(position.text, position.offset)
        more = _Body(position.text, end) if end < len(position.text) else None
        return {"text": text, "next_cursor": _cursor(scope, more, set())}
    if isinstance(position, _Buffer):
        return _pack(scope, position)
    if not job.thread_id or not job.turn_id:
        return _pack(scope, _Buffer((_display_turn(None, job),), None))
    if getattr(job, "ephemeral", False):
        return _pack(scope, _Buffer((_display_turn(None, job),), None))

    try:
        async with asyncio.timeout(_READ_TIMEOUT), _readers:
            native, following, found = await _read_page(job, position)
    except (CodexError, OSError, TimeoutError, ValidationError):
        if cursor is not None:
            raise ValueError(_READ_FAILED) from None
        return _pack(scope, _Buffer((_display_turn(None, job),), None), _READ_FAILED) | {"retryable": True}

    turns = tuple(_display_turn(turn, job) for turn in native)
    if not found:
        if cursor is None:
            turns = (_display_turn(None, job),)
        notice = _SEEKING if following is not None else _UNAVAILABLE
    else:
        notice = None
    return _pack(scope, _Buffer(turns, following), notice)
