from contextlib import asynccontextmanager
import json
from types import SimpleNamespace

import pytest
from openai_codex.errors import MethodNotFoundError, TransportClosedError
from openai_codex.generated.v2_all import ThreadTurnsListResponse, Turn

from codex_worker import history


def job(**overrides):
    return SimpleNamespace(**({
        "id": "job", "chat": "chat", "thread_id": "thread", "turn_id": "current",
        "initial_prompt": "  原始文本\n", "output": "最后输出", "cwd": ".",
    } | overrides))


def user(item_id, text):
    return {"id": item_id, "type": "userMessage", "content": [{"type": "text", "text": text}]}


def answer(item_id, text, phase="final_answer"):
    return {"id": item_id, "type": "agentMessage", "text": text, "phase": phase}


def turn(turn_id, *items):
    return {"id": turn_id, "status": "completed", "items": list(items)}


class Reader:
    def __init__(self, pages, legacy=()):
        self.pages = pages
        self.legacy = legacy
        self.reads = []

    async def initialize(self):
        return None

    async def request(self, method, params, *, response_model):
        assert method == "thread/turns/list"
        assert params["threadId"] == "thread"
        assert params["sortDirection"] == "desc" and params["itemsView"] == "full"
        assert response_model is ThreadTurnsListResponse
        self.reads.append(("page", params["cursor"]))
        page = self.pages[params["cursor"]]
        if isinstance(page, Exception):
            raise page
        turns, next_cursor = page
        return response_model.model_validate({"data": turns, "nextCursor": next_cursor})

    async def thread_read(self, thread_id, *, include_turns):
        assert thread_id == "thread" and include_turns
        self.reads.append(("legacy", thread_id))
        return SimpleNamespace(thread=SimpleNamespace(
            id=thread_id, turns=[Turn.model_validate(item) for item in self.legacy],
        ))


def install_reader(monkeypatch, reader):
    @asynccontextmanager
    async def owned_client(candidate, *, entry_timeout):
        assert candidate is reader
        assert entry_timeout > 0
        yield reader

    monkeypatch.setattr(history, "AsyncCodexClient", lambda _: reader)
    monkeypatch.setattr(history.runtime, "config", lambda cwd: cwd)
    monkeypatch.setattr(history.runtime, "owned_client", owned_client)


async def test_native_history_stops_at_job_and_keeps_steer_in_native_order(monkeypatch):
    current = turn(
        "current", user("prompt", "  <button>原文</button>\n"),
        answer("progress", "not a final response", "commentary"),
        user("steer", "追加指令"), answer("reply", "答案"),
        answer("reply", "答案"),
    )
    reader = Reader({
        None: ([turn("newer", user("future", "隐藏后续内容")), current, turn("older", answer("old", "旧回答", None))], "before-older"),
        "before-older": ([turn("first", user("first-prompt", "first"))], None),
    })
    install_reader(monkeypatch, reader)
    task = job()

    result = await history.read_history("chat", task)

    assert [entry["id"] for entry in result["turns"]] == ["older", "current"]
    assert [item["text"] for item in result["turns"][0]["messages"]] == ["原文不可用", "旧回答"]
    assert [(item["id"], item["role"], item["text"]) for item in result["turns"][1]["messages"]] == [
        ("prompt", "user", "  <button>原文</button>\n"),
        ("steer", "user", "追加指令"),
        ("reply", "assistant", "答案"),
    ]
    cursor = result["next_cursor"]
    assert cursor and cursor != "before-older"
    with pytest.raises(ValueError, match="当前聊天"):
        await history.read_history("different-chat", task, cursor)
    with pytest.raises(ValueError, match="游标"):
        await history.read_history("chat", job(id="different-job"), cursor)
    with pytest.raises(ValueError, match="游标"):
        await history.read_history("chat", job(turn_id="newer"), cursor)
    before = await history.read_history("chat", task, cursor)
    assert [entry["id"] for entry in before["turns"]] == ["first"]
    assert before["next_cursor"] is None
    assert reader.reads == [("page", None), ("page", "before-older")]


async def test_bounded_seek_uses_only_local_turn_until_target_is_found(monkeypatch):
    monkeypatch.setattr(history, "_MAX_SEEK_PAGES", 1)
    reader = Reader({
        None: ([turn("newer", user("future", "后续输入"))], "seek"),
        "seek": ([turn("current", answer("native", "原生结果")), turn("older", user("old", "旧内容"))], None),
    })
    install_reader(monkeypatch, reader)
    task = job()

    first = await history.read_history("chat", task)
    assert first["notice"] == history._SEEKING
    assert [entry["id"] for entry in first["turns"]] == ["current"]
    assert [item["text"] for item in first["turns"][0]["messages"]] == ["  原始文本\n", "最后输出"]
    found = await history.read_history("chat", task, first["next_cursor"])
    assert [entry["id"] for entry in found["turns"]] == ["older", "current"]
    assert [item["text"] for item in found["turns"][1]["messages"]] == ["  原始文本\n", "原生结果"]


async def test_unacknowledged_turn_does_not_open_native_history(monkeypatch):
    reader = Reader({})
    install_reader(monkeypatch, reader)
    queued = job(turn_id=None, output="")
    result = await history.read_history("chat", queued)
    assert result["turns"][0]["id"] == "job:job"
    assert result["turns"][0]["messages"][0]["text"] == queued.initial_prompt
    assert result["next_cursor"] is None
    assert not reader.reads


async def test_missing_turn_never_displays_newer_or_unanchored_records(monkeypatch):
    reader = Reader({None: ([turn("newer", user("future", "后续输入"))], None)})
    install_reader(monkeypatch, reader)
    result = await history.read_history("chat", job(output=""))
    assert result["notice"] == history._UNAVAILABLE
    assert [entry["id"] for entry in result["turns"]] == ["current"]
    assert result["next_cursor"] is None


async def test_legacy_fallback_paginates_at_exact_boundary(monkeypatch):
    monkeypatch.setattr(history, "_TURNS_PER_PAGE", 2)
    reader = Reader(
        {None: MethodNotFoundError(-32601, "method not found")},
        [turn("first", user("first", "first")), turn("second"), turn("current"), turn("newer")],
    )
    install_reader(monkeypatch, reader)
    task = job()
    result = await history.read_history("chat", task)
    assert [entry["id"] for entry in result["turns"]] == ["second", "current"]
    oldest = await history.read_history("chat", task, result["next_cursor"])
    assert [entry["id"] for entry in oldest["turns"]] == ["first"]
    assert reader.reads == [("page", None), ("legacy", "thread"), ("legacy", "thread")]


async def test_native_transport_failure_does_not_trigger_legacy_read(monkeypatch):
    reader = Reader({None: TransportClosedError("connection closed")})
    install_reader(monkeypatch, reader)
    result = await history.read_history("chat", job())
    assert result["notice"] == history._READ_FAILED
    assert result["retryable"] is True
    assert result["turns"][0]["messages"][0]["text"] == "  原始文本\n"
    assert reader.reads == [("page", None)]


async def test_body_cursor_preserves_oversized_text_and_is_replayable(monkeypatch):
    monkeypatch.setattr(history, "_PAYLOAD_BYTES", 4096)
    text = "😀汉字\r\n\t" * 1000
    reader = Reader({None: ([turn("current", user("input", "small"), answer("output", text))], None)})
    install_reader(monkeypatch, reader)
    task = job()

    page = await history.read_history("chat", task)
    assert len(json.dumps(page, ensure_ascii=True)) < history._PAYLOAD_BYTES
    message = page["turns"][0]["messages"][-1]
    cursor = message["more_cursor"]
    assert cursor
    first_chunk = await history.read_history("chat", task, cursor)
    retried = await history.read_history("chat", task, cursor)
    assert retried["text"] == first_chunk["text"]
    with pytest.raises(ValueError, match="游标"):
        await history.read_history("chat", job(id="other"), cursor)

    chunks = [message["text"]]
    while cursor:
        chunk = await history.read_history("chat", task, cursor)
        assert len(json.dumps(chunk, ensure_ascii=True)) < history._PAYLOAD_BYTES
        chunks.append(chunk["text"])
        cursor = chunk["next_cursor"]
    assert "".join(chunks) == text
    assert reader.reads == [("page", None)]


async def test_byte_budget_continues_with_earlier_messages_in_same_turn(monkeypatch):
    monkeypatch.setattr(history, "_PAYLOAD_BYTES", 4096)
    native = turn("current", *(user(str(index), "字" * 200) for index in range(10)))
    reader = Reader({None: ([native], None)})
    install_reader(monkeypatch, reader)
    task = job(output="")
    page = await history.read_history("chat", task)
    messages = []
    while True:
        assert len(json.dumps(page, ensure_ascii=True)) < history._PAYLOAD_BYTES
        assert [entry["id"] for entry in page["turns"]] == ["current"]
        messages[0:0] = [item["id"] for item in page["turns"][0]["messages"]]
        if page["next_cursor"] is None:
            break
        page = await history.read_history("chat", task, page["next_cursor"])
    assert messages == [str(index) for index in range(10)]
    assert reader.reads == [("page", None)]


async def test_ephemeral_history_short_circuits_without_opening_client(monkeypatch):
    reader = Reader({})
    install_reader(monkeypatch, reader)
    eph_job = job(ephemeral=True, initial_prompt="ephemeral question", output="ephemeral answer")
    result = await history.read_history("chat", eph_job)
    assert result["notice"] is None
    assert result["next_cursor"] is None
    assert [m["text"] for m in result["turns"][0]["messages"]] == ["ephemeral question", "ephemeral answer"]
    assert not reader.reads


async def test_multimodal_and_review_items_render_in_history(monkeypatch):
    review_turn = turn(
        "current",
        {"id": "u1", "type": "userMessage", "content": [
            {"type": "text", "text": "inspect ui"},
            {"type": "localImage", "path": "/tmp/screen.png"},
            {"type": "image", "url": "data:image/png;base64,AA=="},
        ]},
        {"id": "r1", "type": "enteredReviewMode", "review": "current changes"},
        {"id": "r2", "type": "exitedReviewMode", "review": "No bugs found."},
    )
    reader = Reader({None: ([review_turn], None)})
    install_reader(monkeypatch, reader)
    result = await history.read_history("chat", job(output=""))
    msgs = result["turns"][0]["messages"]
    assert [(m["role"], m["text"]) for m in msgs] == [
        ("user", "inspect ui\n[图片: screen.png]\n[图片]"),
        ("user", "[代码审查] current changes"),
        ("assistant", "No bugs found."),
    ]


async def test_drop_and_clear_cursors_reclaim_cache_bytes(monkeypatch):
    history.clear_cursors()
    reader = Reader({
        None: ([turn("current", user("u", "hi")), turn("older", answer("a", "old"))], "next-cur"),
    })
    install_reader(monkeypatch, reader)
    j1 = job(id="job-1", chat="chat-a")
    j2 = job(id="job-2", chat="chat-a")
    j3 = job(id="job-1", chat="chat-b")

    res1 = await history.read_history("chat-a", j1)
    res2 = await history.read_history("chat-a", j2)
    res3 = await history.read_history("chat-b", j3)
    assert len(history._cursors) == 3
    assert history._cursor_bytes > 0

    history.drop_job_cursors("chat-a", "job-1")
    with pytest.raises(history.HistoryCursorExpired):
        await history.read_history("chat-a", j1, res1["next_cursor"])
    # Same job_id in another chat and sibling job in same chat remain valid.
    assert history._get_cursor(("chat-a", j2.id, j2.thread_id, j2.turn_id), res2["next_cursor"]) is not None
    assert history._get_cursor(("chat-b", j3.id, j3.thread_id, j3.turn_id), res3["next_cursor"]) is not None

    cleared = history.clear_cursors()
    assert cleared == 2
    assert len(history._cursors) == 0
    assert history._cursor_bytes == 0
