import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin" / "worker"))
from codex_worker.jobs import Manager

pytestmark = pytest.mark.asyncio


async def test_slots_fifo_and_independent_chats(tmp_path):
    gates = {}
    async def runner(job):
        job.status = "running"
        gates[job.id] = asyncio.Event()
        await gates[job.id].wait()
    m = Manager(runner)
    jobs = [m.submit("a", prompt=str(i), cwd=str(tmp_path)) for i in range(3)]
    other = m.submit("b", prompt="b", cwd=str(tmp_path))
    await asyncio.sleep(0)
    assert [x["status"] for x in m.list("a")["jobs"]] == ["running", "running", "queued"]
    assert (await m.result("b", other["id"]))["status"] == "running"
    m.list("a", 1)
    gates[jobs[0]["id"]].set()
    await asyncio.sleep(0)
    assert (await m.result("a", jobs[2]["id"]))["status"] == "queued"
    m.list("a", 2)
    await asyncio.sleep(0)
    assert (await m.result("a", jobs[2]["id"]))["status"] == "running"
    await m.shutdown()


async def test_eight_slots_and_lowering_concurrency_keep_running_jobs(tmp_path):
    gates = {str(index): asyncio.Event() for index in range(9)}

    async def runner(job):
        job.status = "running"
        await gates[job.prompt].wait()

    manager = Manager(runner)
    try:
        assert manager.list("chat", concurrency=8)["concurrency"] == 8
        jobs = [manager.submit("chat", prompt=str(index), title=f"Task {index}", cwd=str(tmp_path)) for index in range(9)]
        await asyncio.sleep(0)
        assert [job["status"] for job in manager.list("chat")["jobs"]] == ["running"] * 8 + ["queued"]
        for invalid in (0, 9, True, 2.5):
            with pytest.raises(ValueError, match="integer from 1 to 8"):
                manager.list("chat", concurrency=invalid)
        manager.configure("chat", model=None, effort=None, concurrency=1)
        assert len(manager.active) == 8
        gates["0"].set()
        assert (await manager.result("chat", jobs[0]["id"], 1))["status"] == "completed"
        assert manager.get_job("chat", jobs[8]["id"]).status == "queued"
        for index in range(1, 8):
            gates[str(index)].set()
        await asyncio.gather(*(manager.result("chat", job["id"], 1) for job in jobs[1:8]))
        await asyncio.sleep(0)
        assert manager.get_job("chat", jobs[8]["id"]).status == "running"
    finally:
        await manager.shutdown()


async def test_write_overlap_thread_lock_and_cleanup(tmp_path):
    left, right = tmp_path / "left", tmp_path / "right"
    for worktree in (left, right):
        worktree.mkdir()
        (worktree / ".git").touch()
    (tmp_path / ".git").touch()
    gate = asyncio.Event()
    cleanup = asyncio.Event()
    async def runner(job):
        job.status = "running"
        try:
            await gate.wait()
        finally:
            await cleanup.wait()
    m = Manager(runner)
    a = m.submit("a", prompt="a", cwd=str(left), sandbox="workspace-write", thread_id="12345678-1234-1234-1234-123456789abc")
    b = m.submit("b", prompt="b", cwd=str(tmp_path), sandbox="workspace-write")
    younger = m.submit("d", prompt="d", cwd=str(right), sandbox="workspace-write")
    c = m.submit("c", prompt="c", cwd=str(right))
    await asyncio.sleep(0)
    assert (await m.result("b", b["id"]))["status"] == "queued"
    # The younger writer only overlaps the queued writer.
    assert (await m.result("d", younger["id"]))["status"] == "queued"
    assert (await m.result("c", c["id"]))["status"] == "running"
    with pytest.raises(ValueError):
        m.submit("b", prompt="foreign", cwd=str(right), thread_id="12345678-1234-1234-1234-123456789abc")
    cancellation = asyncio.create_task(m.cancel("a", a["id"]))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert (await m.result("b", b["id"]))["status"] == "queued"
    cleanup.set()
    await cancellation
    await asyncio.sleep(0)
    assert (await m.result("b", b["id"]))["status"] == "running"
    assert (await m.result("d", younger["id"]))["status"] == "queued"
    gate.set()
    await m.shutdown()


async def test_cancel_startup_exception_and_validation(tmp_path):
    async def runner(job):
        raise RuntimeError("failure")
    m = Manager(runner)
    first = m.submit("a", prompt="first", cwd=str(tmp_path))
    assert (await m.cancel("a", first["id"]))["status"] in ("cancelled", "failed")
    second = m.submit("a", prompt="second", cwd=str(tmp_path))
    result = await m.result("a", second["id"], 1)
    assert result["status"] == "failed" and result["error"] == "failure"
    with pytest.raises(ValueError):
        await m.result("b", second["id"])
    with pytest.raises(ValueError):
        m.submit("a", prompt="x", cwd="relative")
    with pytest.raises(ValueError):
        m.list("a", 9)
    await m.shutdown()


async def test_steer_and_bounded_output(tmp_path):
    gate = asyncio.Event()
    received = []
    class Turn:
        async def steer(self, instruction):
            received.append(instruction)
    async def runner(job):
        job.status = "running"
        job.turn = Turn()
        job.output = "x" * 110_000
        for i in range(220):
            job.note(str(i))
            job.changed(str(i), "edit")
        await gate.wait()
    m = Manager(runner)
    job = m.submit("a", prompt="hello", cwd=str(tmp_path))
    await asyncio.sleep(0)
    await m.steer("a", job["id"], "change direction")
    detail = await m.result("a", job["id"])
    assert received == ["change direction"]
    assert detail["output"].endswith("[output truncated]")
    assert len(detail["events"]) == len(detail["files"]) == 100
    gate.set()
    assert (await m.result("a", job["id"], 1))["status"] == "completed"
    await m.shutdown()


async def test_early_and_repeated_cancellation_preserves_cleanup(tmp_path):
    cleanup_started = asyncio.Event()
    release = asyncio.Event()
    async def runner(job):
        job.status = "running"
        try:
            await asyncio.Event().wait()
        finally:
            cleanup_started.set()
            await release.wait()
    m = Manager(runner)
    early = m.submit("a", prompt="early", cwd=str(tmp_path))
    assert (await m.cancel("a", early["id"]))["status"] == "cancelled"
    active = m.submit("a", prompt="active", cwd=str(tmp_path), sandbox="workspace-write")
    await asyncio.sleep(0)
    one = asyncio.create_task(m.cancel("a", active["id"]))
    await cleanup_started.wait()
    two = asyncio.create_task(m.cancel("a", active["id"]))
    stop = asyncio.create_task(m.shutdown())
    await asyncio.sleep(0)
    assert not one.done() and not two.done() and not stop.done()
    release.set()
    await asyncio.gather(one, two, stop)
    assert (await m.result("a", active["id"]))["status"] == "cancelled"


async def test_retained_thread_ownership_uuid_alias_and_reader_bypass(tmp_path):
    gate = asyncio.Event()
    async def runner(job):
        job.status = "running"
        if job.thread_id:
            job.thread_id = job.thread_id.upper().replace("-", "")
        await gate.wait()
    m = Manager(runner)
    thread = "12345678-1234-1234-1234-123456789abc"
    owner = m.submit("owner", prompt="owner", cwd=str(tmp_path), sandbox="workspace-write", thread_id=thread)
    writer = m.submit("other", prompt="writer", cwd=str(tmp_path), sandbox="workspace-write")
    reader = m.submit("other", prompt="reader", cwd=str(tmp_path))
    await asyncio.sleep(0)
    continuation = m.submit("owner", prompt="resume", cwd=str(tmp_path), thread_id=thread)
    assert (await m.result("owner", continuation["id"]))["status"] == "queued"
    assert (await m.result("other", writer["id"]))["status"] == "queued"
    assert (await m.result("other", reader["id"]))["status"] == "running"
    await m.cancel("owner", owner["id"])
    with pytest.raises(ValueError):
        m.submit("other", prompt="resume", cwd=str(tmp_path), thread_id=thread.upper().replace("-", ""))
    with pytest.raises(ValueError):
        m.submit("other", prompt="resume", cwd=str(tmp_path), thread_id="not-a-uuid")
    gate.set()
    await m.shutdown()


async def test_caps_eviction_and_file_deduplication(tmp_path):
    from codex_worker.jobs import MAX_CHAT_JOBS, MAX_CHATS
    async def runner(job):
        job.changed("same", "edit")
        job.changed("same", "edit")
    m = Manager(runner)
    first = None
    for index in range(MAX_CHAT_JOBS + 1):
        job = m.submit("a", prompt=str(index), cwd=str(tmp_path))
        first = first or job
        detail = await m.result("a", job["id"], 1)
        assert len(detail["files"]) == 1
    with pytest.raises(ValueError):
        await m.result("a", first["id"])
    for index in range(MAX_CHATS + 10):
        m.list(f"chat-{index}", 2)
    assert len(m.queues) <= MAX_CHATS and len(m.preferences) <= MAX_CHATS
    await m.shutdown()

async def test_timeout_and_caller_cancellation_do_not_interrupt_cleanup(tmp_path):
    cleanup = asyncio.Event()
    release = asyncio.Event()
    async def runner(job):
        job.status = "running"
        try:
            await asyncio.Event().wait()
        finally:
            cleanup.set()
            await release.wait()
    m = Manager(runner)
    job = m.submit("a", prompt="timeout", cwd=str(tmp_path), timeout_sec=1)
    await asyncio.wait_for(cleanup.wait(), 2)
    waiter = asyncio.create_task(m.cancel("a", job["id"]))
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert not m.get_job("a", job["id"]).done.is_set()
    release.set()
    detail = await m.result("a", job["id"], 1)
    assert detail["status"] == "timed_out"
    assert detail["error"] == "Job timed out"
    await m.shutdown()


async def test_long_job_deadline_and_health_snapshot(tmp_path, monkeypatch):
    loop = asyncio.get_running_loop()
    monotonic = loop.time
    offset = 0
    monkeypatch.setattr(loop, "time", lambda: monotonic() + offset)
    gate = asyncio.Event()
    second_started = asyncio.Event()

    async def runner(job):
        job.status = "running"
        job.last_native_event_at = 100
        job.last_probe_at = 200
        job.health = "quiet"
        if job.prompt == "queued":
            second_started.set()
        await gate.wait()

    manager = Manager(runner)
    manager.list("chat", concurrency=1)
    try:
        first = manager.submit("chat", prompt="slow", cwd=str(tmp_path))
        second = manager.submit("chat", prompt="queued", cwd=str(tmp_path), timeout_sec=1)
        await asyncio.sleep(0)
        offset = 601
        await asyncio.sleep(0.001)
        running, queued = manager.list("chat")["jobs"]
        assert (running["status"], running["health"]) == ("running", "quiet")
        assert (running["last_native_event_at"], running["last_probe_at"]) == (100, 200)
        assert queued["status"] == "queued"
        offset = 86401
        await asyncio.wait_for(second_started.wait(), 1)
        finished = await manager.result("chat", first["id"])
        assert (finished["status"], finished["health"]) == ("timed_out", "normal")
        assert (await manager.result("chat", second["id"]))["status"] == "running"
        gate.set()
        assert (await manager.result("chat", second["id"], 1))["status"] == "completed"
    finally:
        await manager.shutdown()


async def test_steer_lost_ack_is_not_replayed_or_left_pending(tmp_path, monkeypatch):
    from codex_worker import jobs

    ready = asyncio.Event()
    sent = []
    class Turn:
        async def steer(self, instruction):
            sent.append(instruction)
            await asyncio.Event().wait()

    async def runner(job):
        job.status = "running"
        job.turn = Turn()
        ready.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(jobs, "STEER_ACK_TIMEOUT", 0.01)
    manager = Manager(runner)
    job_id = manager.submit("chat", cwd=str(tmp_path), prompt="test")["id"]
    await ready.wait()
    with pytest.raises(ValueError, match="尚未收到确认"):
        await manager.steer("chat", job_id, "once")
    with pytest.raises(ValueError, match="上一条"):
        await manager.steer("chat", job_id, "again")
    assert sent == ["once"]
    await manager.shutdown()
    assert manager.get_job("chat", job_id).pending_steer is None

async def test_git_sibling_workspaces_and_prompt_preserved(tmp_path):
    repo = tmp_path / "repo"
    left, right = repo / "left", repo / "right"
    left.mkdir(parents=True)
    right.mkdir()
    (repo / ".git").write_text("gitdir: elsewhere")
    gates = {}
    seen = {}
    async def runner(job):
        job.status = "running"
        seen[job.id] = (job.prompt, job.cwd)
        gates[job.id] = asyncio.Event()
        await gates[job.id].wait()
    m = Manager(runner)
    first = m.submit("a", prompt="  keep whitespace\n ", cwd=str(left), sandbox="workspace-write")
    second = m.submit("b", prompt="second", cwd=str(right), sandbox="workspace-write")
    await asyncio.sleep(0)
    assert seen[first["id"]] == ("  keep whitespace\n ", str(left.resolve()))
    assert (await m.result("b", second["id"]))["status"] == "queued"
    gates[first["id"]].set()
    await m.result("a", first["id"], 1)
    await asyncio.sleep(0)
    assert (await m.result("b", second["id"]))["status"] == "running"
    await m.shutdown()


async def test_symlink_cwd_resolved_before_runner(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(target, target_is_directory=True)
    except OSError:
        if sys.platform != "win32":
            raise
        import _winapi
        try:
            _winapi.CreateJunction(str(target), str(alias))
        except PermissionError:
            pytest.skip("Windows permissions prevent creating a directory link in this test environment")
    seen = []
    async def runner(job):
        seen.append(job.cwd)
    m = Manager(runner)
    job = m.submit("a", prompt="test", cwd=str(alias))
    await m.result("a", job["id"], 1)
    assert seen == [str(target.resolve())]
    await m.shutdown()


async def test_job_diff_stats_commands_and_non_completed_token_cleanup(tmp_path):
    from codex_worker.jobs import MAX_COMMANDS

    gate = asyncio.Event()

    async def runner(job):
        job.status = "running"
        job.token_usage = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
        job.changed(str(tmp_path / "src/app.py"), "update")
        job.set_turn_diff(
            "diff --git a/src/app.py b/src/app.py\n"
            "--- a/src/app.py\n"
            "+++ b/src/app.py\n"
            "@@ -1,2 +1,3 @@\n"
            " keep\n"
            "-old\n"
            "+new1\n"
            "+new2\n"
        )
        for i in range(MAX_COMMANDS + 3):
            job.record_command(f"cmd-{i}", command=f"echo {i}", status="inProgress")
            job.record_command(f"cmd-{i}", command=f"echo {i}", status="completed", exit_code=0, duration_ms=12)
        await gate.wait()

    m = Manager(runner)
    job = m.submit("a", prompt="diff", cwd=str(tmp_path), sandbox="workspace-write")
    await asyncio.sleep(0)
    listed = m.list("a")["jobs"][0]
    assert listed["token_usage"] == {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
    gate.set()
    detail = await m.result("a", job["id"], 1, include_diff=True, include_commands=True)
    assert detail["files"] == [{"path": str(tmp_path / "src/app.py"), "kind": "update", "added": 2, "removed": 1}]
    assert detail["has_diff"] is True and detail["diff_truncated"] is False
    assert detail["has_shell_commands"] is True and detail["command_count"] == MAX_COMMANDS + 3
    assert len(detail["commands"]) == MAX_COMMANDS and detail["commands_omitted"] == 3
    assert detail["commands"][0]["command"] == "echo 3"
    assert detail["commands"][-1]["status"] == "completed"

    # Cancelled/failed jobs expose live token_usage while running and clear it on finish.
    cancel_gate = asyncio.Event()

    async def cancel_runner(j):
        j.status = "running"
        j.token_usage = {"input_tokens": 50, "output_tokens": 10, "total_tokens": 60}
        cancel_gate.set()
        await asyncio.Event().wait()

    m2 = Manager(cancel_runner)
    cjob = m2.submit("a", prompt="run", cwd=str(tmp_path))
    await cancel_gate.wait()
    assert (await m2.result("a", cjob["id"]))["token_usage"] == {
        "input_tokens": 50, "output_tokens": 10, "total_tokens": 60,
    }
    await m2.cancel("a", cjob["id"])
    assert (await m2.result("a", cjob["id"]))["token_usage"] is None
    await m.shutdown()
    await m2.shutdown()
