import asyncio
from contextlib import asynccontextmanager
import sqlite3
import sys
from pathlib import Path

import pytest
from openai_codex.generated.v2_all import ThreadTurnsListResponse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin" / "worker"))
from codex_worker import history
from codex_worker.jobs import MAX_CHAT_JOBS, MAX_CHATS, Manager
from codex_worker.store import StateStore


def test_open_default_respects_plugin_data_env(monkeypatch, tmp_path):
    monkeypatch.delenv("PLUGIN_DATA", raising=False)
    assert StateStore.open_default() is None
    monkeypatch.setenv("PLUGIN_DATA", "   ")
    assert StateStore.open_default() is None
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    store = StateStore.open_default()
    assert store is not None
    assert store.path == tmp_path / "state.db"
    store.close()


async def test_persist_and_reload_settings_and_jobs_across_restarts(tmp_path):
    db_path = tmp_path / "state.db"
    thread_uuid = "12345678-1234-1234-1234-123456789abc"
    other_thread = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"

    async def runner(job):
        job.status = "running"
        job.thread_id = thread_uuid
        job.turn_id = "turn-1"
        job.output = "secret output should not persist"
        job.token_usage = {"input_tokens": 11, "output_tokens": 7, "total_tokens": 18}
        job.changed(str(tmp_path / "app.py"), "update")
        job.set_turn_diff("diff --git a/app.py b/app.py\n+x\n")
        job.record_command("cmd-1", command="pytest", status="completed", exit_code=0, duration_ms=100)
        job.persist()

    store1 = StateStore(db_path)
    m1 = Manager(runner, store=store1)
    m1.configure(
        "chat-A",
        model="gpt-6.3-astra",
        effort="persistent",
        service_tier="fast",
        default_sandbox="workspace-write",
        default_ephemeral=True,
        review_ephemeral=False,
        concurrency=4,
        default_timeout_sec=600,
    )
    done_job = m1.submit(
        "chat-A", prompt="secret prompt", cwd=str(tmp_path), title="Done Task",
        sandbox="workspace-write", ephemeral=False,
    )
    detail = await m1.result("chat-A", done_job["id"], 1, include_diff=True, include_commands=True)
    assert detail["status"] == "completed"
    eph_done = m1.submit("chat-A", prompt="eph prompt", cwd=str(tmp_path), title="Eph Done", sandbox="workspace-write")
    assert (await m1.result("chat-A", eph_done["id"], 1))["status"] == "completed"
    assert any(item["id"] == eph_done["id"] for item in m1.list("chat-A")["jobs"])
    store1.close()

    # Simulate an ungraceful crash leaving queued / starting / running rows in SQLite.
    with sqlite3.connect(db_path) as raw:
        for idx, (jid, status, tid) in enumerate([
            ("job-running", "running", other_thread),
            ("job-queued", "queued", None),
        ]):
            raw.execute(
                """
                INSERT INTO job_index (
                    id, chat, title, status, model, effort, cwd, sandbox, timeout_sec,
                    thread_id, turn_id, created_at, started_at, ended_at, last_event_at,
                    activity, error, token_usage_json, files_json, has_shell_commands,
                    command_count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    jid, "chat-A", f"Interrupted {idx}", status, "gpt-6", "high",
                    str(tmp_path), "workspace-write", 600.0, tid,
                    "turn-live" if tid else None, 100.0 + idx, 101.0 + idx, None,
                    102.0 + idx, "正在执行命令", None,
                    '{"input_tokens":5,"output_tokens":2,"total_tokens":7}',
                    "[]", 0, 0, 102.0 + idx,
                ),
            )

    # First restart: settings and completed job return; in-flight rows hydrate as interrupted.
    store2 = StateStore(db_path)
    m2 = Manager(runner, store=store2)
    assert m2.settings("chat-A") == {
        "model": "gpt-6.3-astra",
        "effort": "persistent",
        "service_tier": "fast",
        "default_sandbox": "workspace-write",
        "default_ephemeral": True,
        "review_ephemeral": False,
        "concurrency": 4,
        "default_timeout_sec": 600,
    }
    listed = m2.list("chat-A")
    assert listed["concurrency"] == 4
    by_id = {item["id"]: item for item in listed["jobs"]}
    assert eph_done["id"] not in by_id
    assert by_id[done_job["id"]]["status"] == "completed"
    assert by_id[done_job["id"]]["restored"] is True
    assert by_id[done_job["id"]]["token_usage"] == {"input_tokens": 11, "output_tokens": 7, "total_tokens": 18}

    restored_detail = await m2.result("chat-A", done_job["id"])
    assert restored_detail["output"] == ""
    assert restored_detail["events"] == []
    assert restored_detail["has_diff"] is False
    assert restored_detail["has_shell_commands"] is True
    assert restored_detail["command_count"] == 1
    assert restored_detail["files"] == [{"path": str(tmp_path / "app.py"), "kind": "update"}]

    assert by_id["job-running"]["status"] == "interrupted"
    assert by_id["job-running"]["restored"] is True
    assert by_id["job-running"]["thread_id"] == other_thread
    assert by_id["job-running"]["token_usage"] is None
    assert by_id["job-queued"]["status"] == "interrupted"
    assert m2.get_job("chat-A", "job-running").done.is_set()

    # Cross-chat thread isolation persists across restart.
    with pytest.raises(ValueError, match="thread belongs to another chat"):
        m2.submit("chat-B", prompt="hijack", cwd=str(tmp_path), thread_id=other_thread)

    # Same-chat resume on an interrupted job's thread_id succeeds immediately (no write lock).
    resumed = m2.submit("chat-A", prompt="resume", cwd=str(tmp_path), sandbox="workspace-write", thread_id=other_thread)
    assert (await m2.result("chat-A", resumed["id"], 1))["status"] == "completed"
    store2.close()

    # Read-only hydration did not clobber raw non-terminal rows on startup, so another
    # restart (or a sibling process sharing PLUGIN_DATA) sees consistent state.
    with sqlite3.connect(db_path) as raw:
        row = raw.execute("SELECT status FROM job_index WHERE id = 'job-running'").fetchone()
        assert row == ("running",)

    store3 = StateStore(db_path)
    m3 = Manager(runner, store=store3)
    assert any(j["id"] == "job-running" and j["status"] == "interrupted" for j in m3.list("chat-A")["jobs"])
    await m3.shutdown()


async def test_store_syncs_eviction_and_recovers_from_corrupt_db(tmp_path):
    db_path = tmp_path / "state.db"

    async def runner(job):
        job.status = "completed"

    store = StateStore(db_path)
    mgr = Manager(runner, store=store)
    for i in range(MAX_CHAT_JOBS + 3):
        job = mgr.submit("chat-evict", prompt=str(i), cwd=str(tmp_path))
        await mgr.result("chat-evict", job["id"], 1)

    for i in range(MAX_CHATS + 4):
        mgr.configure(f"c-{i}", concurrency=2)
    await mgr.shutdown()

    store2 = StateStore(db_path)
    loaded = store2.load(max_chats=MAX_CHATS, max_chat_jobs=MAX_CHAT_JOBS, max_jobs=128)
    assert "chat-evict" not in loaded.preferences
    assert "chat-evict" not in loaded.jobs_by_chat
    assert len(loaded.preferences) <= MAX_CHATS
    store2.close()

    # Corrupt DB is backed up and cleanly recreated.
    db_path.write_bytes(b"not a sqlite database")
    recovered = StateStore(db_path)
    assert any(p.name.startswith("state.db.corrupt-") for p in tmp_path.iterdir())
    assert recovered.load(max_chats=MAX_CHATS, max_chat_jobs=MAX_CHAT_JOBS, max_jobs=128).jobs_by_chat == {}
    recovered.close()


async def test_history_falls_back_to_plugin_data_when_restored_cwd_is_missing(monkeypatch, tmp_path):
    missing_cwd = tmp_path / "deleted-worktree"
    missing_cwd.mkdir()
    db_path = tmp_path / "state.db"
    plugin_data = tmp_path / "pdata"
    plugin_data.mkdir()
    monkeypatch.setenv("PLUGIN_DATA", str(plugin_data))

    async def runner(job):
        job.thread_id = "12345678-1234-1234-1234-123456789abc"
        job.turn_id = "turn-missing"

    store = StateStore(db_path)
    m1 = Manager(runner, store=store)
    submitted = m1.submit("chat-h", prompt="hello", cwd=str(missing_cwd))
    await m1.result("chat-h", submitted["id"], 1)
    await m1.shutdown()

    missing_cwd.rmdir()

    store2 = StateStore(db_path)
    m2 = Manager(runner, store=store2)
    restored = m2.get_job("chat-h", submitted["id"])
    assert restored.restored is True

    seen_cwds = []

    class Reader:
        async def initialize(self):
            return None

        async def request(self, method, params, *, response_model):
            assert method == "thread/turns/list"
            return ThreadTurnsListResponse.model_validate({"data": [], "nextCursor": None})

    @asynccontextmanager
    async def fake_owned(client, *, entry_timeout):
        yield client

    monkeypatch.setattr(history.runtime, "config", lambda cwd: seen_cwds.append(str(cwd)) or cwd)
    monkeypatch.setattr(history, "AsyncCodexClient", lambda cfg: Reader())
    monkeypatch.setattr(history.runtime, "owned_client", fake_owned)

    page = await history.read_history("chat-h", restored)
    assert seen_cwds == [str(plugin_data)]
    assert page["turns"][0]["messages"][0]["text"] == "重启前未保存提示词原文"
    await m2.shutdown()


async def test_v1_to_v2_migration_and_p3_metadata_persistence(tmp_path):
    db_path = tmp_path / "state.db"
    src_tid = "11111111-1111-4111-8111-111111111111"
    eph_tid = "22222222-2222-4222-8222-222222222222"

    # Build a legacy v1 SQLite database before opening with StateStore v2.
    with sqlite3.connect(db_path) as raw:
        raw.executescript(
            """
            CREATE TABLE chat_settings (
                chat TEXT PRIMARY KEY,
                model TEXT,
                effort TEXT,
                concurrency INTEGER NOT NULL,
                default_timeout_sec INTEGER NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE job_index (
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
                updated_at REAL NOT NULL
            );
            PRAGMA user_version = 1;
            """
        )
        raw.execute(
            "INSERT INTO chat_settings VALUES (?, ?, ?, ?, ?, ?)",
            ("chat-v1", "gpt-6", "high", 3, 600, 100.0),
        )
        raw.execute(
            """
            INSERT INTO job_index VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "legacy-1", "chat-v1", "Legacy Job", "completed", "gpt-6", "high",
                str(tmp_path), "read-only", 600.0, src_tid, "turn-1",
                100.0, 101.0, 105.0, 105.0, "已完成", None, None, "[]", 0, 0, 105.0,
            ),
        )

    store = StateStore(db_path)
    with sqlite3.connect(db_path) as raw:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 3
        settings_cols = {r[1] for r in raw.execute("PRAGMA table_info(chat_settings)").fetchall()}
        assert {"service_tier", "default_sandbox", "default_ephemeral", "review_ephemeral"}.issubset(settings_cols)
        cols = {r[1] for r in raw.execute("PRAGMA table_info(job_index)").fetchall()}
        assert {"ephemeral", "forked_from_thread_id", "job_kind"}.issubset(cols)

    async def runner(job):
        job.status = "completed"
        job.thread_id = eph_tid
        job.turn_id = "turn-new"

    mgr = Manager(runner, store=store)
    assert mgr.settings("chat-v1") == {
        "model": "gpt-6",
        "effort": "high",
        "service_tier": None,
        "default_sandbox": "read-only",
        "default_ephemeral": False,
        "review_ephemeral": True,
        "concurrency": 3,
        "default_timeout_sec": 600,
    }
    legacy_job = mgr.get_job("chat-v1", "legacy-1")
    assert (legacy_job.ephemeral, legacy_job.forked_from_thread_id, legacy_job.job_kind) == (False, None, "turn")

    forked = mgr.submit("chat-v1", prompt="fork", cwd=str(tmp_path), fork_thread_id=src_tid, ephemeral=True)
    await mgr.result("chat-v1", forked["id"], 1)
    rev = mgr.submit_review("chat-v1", cwd=str(tmp_path), target_type="uncommitted_changes")
    await mgr.result("chat-v1", rev["id"], 1)
    kept_rev = mgr.submit_review("chat-v1", cwd=str(tmp_path), target_type="uncommitted_changes", ephemeral=False)
    await mgr.result("chat-v1", kept_rev["id"], 1)
    in_mem = {j["id"]: j for j in mgr.list("chat-v1")["jobs"]}
    assert in_mem[forked["id"]]["ephemeral"] is True
    assert in_mem[forked["id"]]["forked_from_thread_id"] == src_tid
    assert in_mem[rev["id"]]["job_kind"] == "review"
    await mgr.shutdown()

    # Simulate an interrupted ephemeral job and a legacy completed ephemeral row in SQLite.
    with sqlite3.connect(db_path) as raw:
        raw.executemany(
            """
            INSERT INTO job_index (
                id, chat, title, status, model, effort, cwd, sandbox, timeout_sec,
                thread_id, turn_id, created_at, started_at, ended_at, last_event_at,
                activity, error, token_usage_json, files_json, has_shell_commands,
                command_count, ephemeral, forked_from_thread_id, job_kind, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "eph-crash", "chat-v1", "Crashed Review", "running", None, None,
                    str(tmp_path), "read-only", 600.0, eph_tid, "turn-x",
                    200.0, 201.0, None, 202.0, "开始代码审查", None, None, "[]", 0, 0,
                    1, src_tid, "review", 202.0,
                ),
                (
                    "eph-legacy-done", "chat-v1", "Legacy Eph Done", "completed", None, None,
                    str(tmp_path), "read-only", 600.0, eph_tid, "turn-y",
                    205.0, 206.0, 207.0, 207.0, "已完成", None, None, "[]", 0, 0,
                    1, None, "turn", 207.0,
                ),
            ],
        )

    store2 = StateStore(db_path)
    mgr2 = Manager(runner, store=store2)
    by_id = {j["id"]: j for j in mgr2.list("chat-v1")["jobs"]}
    assert forked["id"] not in by_id
    assert rev["id"] not in by_id
    assert "eph-legacy-done" not in by_id
    assert by_id[kept_rev["id"]]["job_kind"] == "review"
    assert by_id[kept_rev["id"]]["ephemeral"] is False
    assert by_id["eph-crash"]["status"] == "interrupted"
    assert "临时会话" in mgr2.get_job("chat-v1", "eph-crash").error
    await mgr2.shutdown()

    # Startup load remained read-only for the legacy row in SQLite.
    with sqlite3.connect(db_path) as raw:
        assert raw.execute("SELECT id FROM job_index WHERE id = 'eph-legacy-done'").fetchone() == ("eph-legacy-done",)


def test_default_lock_released_on_close(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    first = StateStore.open_default()
    assert first is not None
    try:
        assert StateStore.open_default() is None
        assert "Another Worker" in capsys.readouterr().err
    finally:
        first.close()
    reopened = StateStore.open_default()
    assert reopened is not None
    reopened.close()


def test_exclusive_lock_preserves_database(tmp_path):
    path = tmp_path / "state.db"
    StateStore(path).close()
    raw = sqlite3.connect(path, isolation_level=None)
    try:
        raw.execute(
            "INSERT INTO chat_settings (chat, model, effort, concurrency, default_timeout_sec, updated_at) "
            "VALUES ('saved', NULL, NULL, 3, 600, 1)"
        )
        raw.execute("BEGIN EXCLUSIVE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            StateStore(path)
        assert not list(tmp_path.glob("*.corrupt-*"))
    finally:
        raw.close()
    store = StateStore(path)
    loaded = store.load(max_chats=1, max_chat_jobs=1, max_jobs=1)
    assert loaded.preferences["saved"].concurrency == 3
    store.close()


@pytest.mark.parametrize("fail_main", [True, False])
def test_backup_move_failure_preserves_sidecars(tmp_path, monkeypatch, fail_main, capsys):
    from codex_worker.store import _backup_corrupt_db

    path = tmp_path / "state.db"
    wal = tmp_path / "state.db-wal"
    path.write_bytes(b"garbage")
    wal.write_bytes(b"data")
    replace = Path.replace

    def fail_move(self, target):
        if self == (path if fail_main else wal):
            raise PermissionError("busy")
        return replace(self, target)

    monkeypatch.setattr(Path, "replace", fail_move)
    if fail_main:
        with pytest.raises(PermissionError):
            _backup_corrupt_db(path)
        assert path.read_bytes() == b"garbage"
    else:
        _backup_corrupt_db(path)
        assert "busy" in capsys.readouterr().err
        assert next(tmp_path.glob("state.db.corrupt-*")).read_bytes() == b"garbage"
    assert wal.read_bytes() == b"data"


async def test_restored_terminal_times_and_thread_ids(tmp_path, capsys):
    async def runner(job):
        pass

    store = StateStore(tmp_path / "state.db")
    store._conn.executemany(
        """INSERT INTO job_index
           (id, chat, title, status, cwd, sandbox, timeout_sec, created_at, started_at,
            last_event_at, ended_at, updated_at, thread_id, forked_from_thread_id)
           VALUES (?, 'chat', 'task', 'completed', ?, 'read-only', 600, 1, ?, ?, ?, 10, ?, ?)""",
        [(str(i), str(tmp_path), 2 if i else None, 3 if i >= 2 else None,
          None if i < 3 else 4, "bad" if i == 1 else None,
          "bad" if i == 1 else "A" * 32) for i in range(MAX_CHAT_JOBS)],
    )
    mgr = Manager(runner, store=store)
    jobs = {job.id: job for job in mgr.queues["chat"]}
    assert [jobs[str(i)].ended_at for i in range(3)] == [1, 2, 3]
    assert jobs["1"].thread_id is jobs["1"].forked_from_thread_id is None
    assert jobs["2"].forked_from_thread_id == "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    warnings = capsys.readouterr().err
    assert "invalid thread_id" in warnings and "invalid forked_from_thread_id" in warnings
    jobs["0"].ended_at = None  # Exercise the in-memory eviction fallback too.
    submitted = mgr.submit("chat", prompt="next", cwd=str(tmp_path),
                           thread_id="12345678-1234-1234-1234-123456789abc")
    assert jobs["0"] not in mgr.queues["chat"]
    await mgr.result("chat", submitted["id"], 1)
    await mgr.shutdown()


async def test_store_batch_delete_and_compact_preserve_settings_and_active_rows(tmp_path):
    db_path = tmp_path / "state.db"
    store = StateStore(db_path)
    gate = asyncio.Event()

    async def runner(job):
        job.status = "running"
        if job.prompt == "wait":
            await gate.wait()

    mgr = Manager(runner, store=store)
    mgr.configure("chat-A", concurrency=3)
    mgr.configure("chat-B", concurrency=4)

    a1 = mgr.submit("chat-A", prompt="done1", cwd=str(tmp_path))
    a2 = mgr.submit("chat-A", prompt="done2", cwd=str(tmp_path))
    b1 = mgr.submit("chat-B", prompt="done3", cwd=str(tmp_path))
    await asyncio.gather(
        mgr.result("chat-A", a1["id"], 1),
        mgr.result("chat-A", a2["id"], 1),
        mgr.result("chat-B", b1["id"], 1),
    )

    active = mgr.submit("chat-A", prompt="wait", cwd=str(tmp_path))
    await asyncio.sleep(0)

    store.delete_jobs("chat-A", [a1["id"], a2["id"]])
    with sqlite3.connect(db_path) as raw:
        ids = {row[0] for row in raw.execute("SELECT id FROM job_index").fetchall()}
        assert ids == {b1["id"], active["id"]}

    deleted = store.delete_all_finished_jobs({active["id"]})
    assert deleted == 1
    store.compact()

    with sqlite3.connect(db_path) as raw:
        ids = {row[0] for row in raw.execute("SELECT id FROM job_index").fetchall()}
        chats = {row[0] for row in raw.execute("SELECT chat FROM chat_settings").fetchall()}
        assert ids == {active["id"]}
        assert chats == {"chat-A", "chat-B"}

    gate.set()
    await mgr.shutdown()
