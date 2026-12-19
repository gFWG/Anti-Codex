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
    m.configure("a", concurrency=1)
    gates[jobs[0]["id"]].set()
    await asyncio.sleep(0)
    assert (await m.result("a", jobs[2]["id"]))["status"] == "queued"
    m.configure("a", concurrency=2)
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
        assert manager.configure("chat", concurrency=8)["concurrency"] == 8
        jobs = [manager.submit("chat", prompt=str(index), title=f"Task {index}", cwd=str(tmp_path)) for index in range(9)]
        await asyncio.sleep(0)
        assert [job["status"] for job in manager.list("chat")["jobs"]] == ["running"] * 8 + ["queued"]
        for invalid in (0, 9, True, 2.5):
            with pytest.raises(ValueError, match="integer from 1 to 8"):
                manager.configure("chat", concurrency=invalid)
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
        m.configure("a", concurrency=9)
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
        m.configure(f"chat-{index}", concurrency=2)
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
    manager.configure("chat", concurrency=1)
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


async def test_submit_and_wait_and_last_activity_age(tmp_path):
    gate = asyncio.Event()

    async def runner(job):
        job.status = "running"
        job.last_native_event_at = job.started_at
        if job.prompt == "quick":
            job.output = "fast-done"
            return
        await gate.wait()
        job.output = "slow-done"

    m = Manager(runner)
    m.configure("a", concurrency=4)
    try:
        # Invalid wait_sec is rejected before queueing any job.
        for bad in (-1, 121, True):
            with pytest.raises(ValueError, match="wait_sec"):
                await m.submit_and_wait("a", prompt="bad", cwd=str(tmp_path), wait_sec=bad)
        assert m.list("a")["jobs"] == []

        # wait_sec=0 returns summary immediately.
        immediate = await m.submit_and_wait("a", prompt="quick", cwd=str(tmp_path), wait_sec=0)
        assert "output" not in immediate
        assert (await m.result("a", immediate["id"], 1))["output"] == "fast-done"

        # wait_sec>0 returns full detail synchronously when finished in time.
        synced = await m.submit_and_wait("a", prompt="quick", cwd=str(tmp_path), wait_sec=2)
        assert synced["status"] == "completed"
        assert synced["output"] == "fast-done"
        assert synced["last_activity_age_sec"] is None

        # wait_sec>0 returns running detail on timeout without cancelling job.
        slow = await m.submit_and_wait("a", prompt="slow", cwd=str(tmp_path), wait_sec=0.05)
        assert slow["status"] == "running"
        assert isinstance(slow["last_activity_age_sec"], float)

        # Cancelling the waiter does not cancel the underlying job.
        waiter = asyncio.create_task(m.result("a", slow["id"], wait_sec=120))
        await asyncio.sleep(0.02)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert m.get_job("a", slow["id"]).status == "running"

        with pytest.raises(ValueError, match="wait_sec"):
            await m.result("a", slow["id"], wait_sec=121)

        gate.set()
        done = await m.result("a", slow["id"], wait_sec=2)
        assert done["status"] == "completed"
        assert done["output"] == "slow-done"
        assert done["last_activity_age_sec"] is None
    finally:
        await m.shutdown()


async def test_result_many_first_completed_budget_and_cancellation(tmp_path):
    from codex_worker.jobs import WAIT_ANY_OUTPUT_BYTES

    gates = {}

    async def runner(job):
        job.status = "running"
        gates[job.prompt] = asyncio.Event()
        await gates[job.prompt].wait()
        if job.prompt == "fail":
            raise RuntimeError("boom")
        job.output = "x" * (160 * 1024) if job.prompt.startswith("big") else f"out:{job.prompt}"

    m = Manager(runner)
    m.configure("a", concurrency=5)
    try:
        j1 = m.submit("a", prompt="slow1", cwd=str(tmp_path))
        j2 = m.submit("a", prompt="fail", cwd=str(tmp_path))
        j3 = m.submit("a", prompt="big1", cwd=str(tmp_path))
        j4 = m.submit("a", prompt="big2", cwd=str(tmp_path))
        j5 = m.submit("a", prompt="big3", cwd=str(tmp_path))
        await asyncio.sleep(0)

        # Reject invalid arguments before waiting.
        for bad_ids in ([], "not-a-list", ["unknown"]):
            with pytest.raises(ValueError):
                await m.result_many("a", bad_ids)
        with pytest.raises(ValueError, match="single job_id"):
            await m.result_many("a", [j1["id"]], include_diff=True)
        with pytest.raises(ValueError, match="single job_id"):
            await m.result_many("a", [j1["id"]], include_commands=True)
        with pytest.raises(ValueError, match="job not found"):
            await m.result_many("other", [j1["id"]])

        # Timeout returns empty ready and all pending.
        timed = await m.result_many("a", [j1["id"], j2["id"], j1["id"]], wait_sec=0.02)
        assert timed["timed_out"] is True
        assert timed["ready"] == []
        assert [item["id"] for item in timed["pending"]] == [j1["id"], j2["id"]]

        # FIRST_COMPLETED returns as soon as any job terminates (including failure).
        task = asyncio.create_task(m.result_many("a", [j1["id"], j2["id"]], wait_sec=5))
        await asyncio.sleep(0.02)
        gates["fail"].set()
        first = await task
        assert first["timed_out"] is False
        assert [item["id"] for item in first["ready"]] == [j2["id"]]
        assert first["ready"][0]["status"] == "failed"
        assert [item["id"] for item in first["pending"]] == [j1["id"]]

        # If any watched job is already terminal, returns immediately even with wait_sec=120.
        immediate = await m.result_many("a", [j1["id"], j2["id"]], wait_sec=120)
        assert [item["id"] for item in immediate["ready"]] == [j2["id"]]

        # Cancelling caller waiter never cancels watched jobs.
        waiter = asyncio.create_task(m.result_many("a", [j1["id"], j3["id"]], wait_sec=120))
        await asyncio.sleep(0.02)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert m.get_job("a", j1["id"]).status == "running"

        # Aggregate 256 KiB output budget caps combined outputs across ready jobs.
        gates["big1"].set()
        gates["big2"].set()
        gates["big3"].set()
        gates["slow1"].set()
        await asyncio.gather(
            m.result("a", j3["id"], 1),
            m.result("a", j4["id"], 1),
            m.result("a", j5["id"], 1),
            m.result("a", j1["id"], 1),
        )
        batched = await m.result_many("a", [j1["id"], j3["id"], j4["id"], j5["id"]], wait_sec=0)
        assert batched["timed_out"] is False
        assert batched["pending"] == []
        total_output_bytes = sum(len(item["output"].encode("utf-8")) for item in batched["ready"])
        assert total_output_bytes <= WAIT_ANY_OUTPUT_BYTES
        by_id = {item["id"]: item for item in batched["ready"]}
        assert by_id[j1["id"]]["output"] == "out:slow1"
        assert "output_truncated" not in by_id[j1["id"]]
        assert by_id[j3["id"]]["output_truncated"] is True
        assert by_id[j4["id"]]["output_truncated"] is True
        assert by_id[j5["id"]]["output_truncated"] is True
    finally:
        await m.shutdown()


async def test_p3_fork_ephemeral_validation_and_review_conflicts(tmp_path):
    from types import SimpleNamespace

    gates = {}
    src_tid = "11111111-1111-4111-8111-111111111111"
    eph_tid = "22222222-2222-4222-8222-222222222222"

    async def runner(job):
        job.status = "running"
        job.turn = SimpleNamespace(steer=None)
        if job.prompt == "ephemeral-src":
            job.thread_id = eph_tid
        if job.prompt.startswith("wait"):
            gates[job.id] = asyncio.Event()
            await gates[job.id].wait()

    m = Manager(runner)
    m.configure("a", concurrency=4)
    try:
        # 1. Two read-only forks from the same fork_thread_id run in parallel.
        f1 = m.submit("a", prompt="wait-f1", cwd=str(tmp_path), fork_thread_id=src_tid)
        f2 = m.submit("a", prompt="wait-f2", cwd=str(tmp_path), fork_thread_id=src_tid, ephemeral=True)
        await asyncio.sleep(0)
        assert m.get_job("a", f1["id"]).status == "running"
        assert m.get_job("a", f2["id"]).status == "running"
        gates[f1["id"]].set()
        gates[f2["id"]].set()
        await asyncio.gather(m.result("a", f1["id"], 1), m.result("a", f2["id"], 1))

        # 2. Fork conflicts with an active job running on the source thread_id.
        src_job = m.submit("a", prompt="wait-src", cwd=str(tmp_path), thread_id=src_tid)
        await asyncio.sleep(0)
        blocked_fork = m.submit("a", prompt="wait-fork", cwd=str(tmp_path), fork_thread_id=src_tid)
        await asyncio.sleep(0)
        assert m.get_job("a", src_job["id"]).status == "running"
        assert m.get_job("a", blocked_fork["id"]).status == "queued"
        gates[src_job["id"]].set()
        await m.result("a", src_job["id"], 1)
        await asyncio.sleep(0)
        assert m.get_job("a", blocked_fork["id"]).status == "running"
        gates[blocked_fork["id"]].set()
        await m.result("a", blocked_fork["id"], 1)

        # 3. Ephemeral threads cannot be resumed or forked; cross-chat isolation applies to fork_thread_id.
        eph_job = m.submit("a", prompt="ephemeral-src", cwd=str(tmp_path), ephemeral=True)
        await m.result("a", eph_job["id"], 1)
        with pytest.raises(ValueError, match="ephemeral"):
            m.submit("a", prompt="resume-eph", cwd=str(tmp_path), thread_id=eph_tid)
        with pytest.raises(ValueError, match="ephemeral"):
            m.submit("a", prompt="fork-eph", cwd=str(tmp_path), fork_thread_id=eph_tid)
        with pytest.raises(ValueError, match="another chat"):
            m.submit("b", prompt="hijack-fork", cwd=str(tmp_path), fork_thread_id=src_tid)

        # 4. Mutual exclusions and validation for images / output_schema / review targets.
        with pytest.raises(ValueError, match="both thread_id and fork_thread_id"):
            m.submit("a", prompt="bad", cwd=str(tmp_path), thread_id=src_tid, fork_thread_id=src_tid)
        with pytest.raises(ValueError, match="ephemeral"):
            m.submit("a", prompt="bad", cwd=str(tmp_path), thread_id=src_tid, ephemeral=True)

        bad_ext = tmp_path / "doc.txt"
        bad_ext.write_text("hi", encoding="utf-8")
        empty_img = tmp_path / "empty.png"
        empty_img.write_bytes(b"")
        good_img = tmp_path / "ok.png"
        good_img.write_bytes(b"\x89PNG\r\n\x1a\n")
        for bad_images in ([], "not-list", ["relative.png"], [str(tmp_path / "missing.png")], [str(bad_ext)], [str(empty_img)], [str(good_img)] * 9):
            with pytest.raises(ValueError):
                m.submit("a", prompt="img", cwd=str(tmp_path), images=bad_images)
        for bad_schema in (["not-dict"], {"bad": float("nan")}, {"k": "x" * 70000}):
            with pytest.raises(ValueError):
                m.submit("a", prompt="schema", cwd=str(tmp_path), output_schema=bad_schema)

        with pytest.raises(ValueError, match="branch"):
            m.submit_review("a", cwd=str(tmp_path), target_type="base_branch")
        with pytest.raises(ValueError, match="uncommitted_changes"):
            m.submit_review("a", cwd=str(tmp_path), target_type="uncommitted_changes", branch="main")
        with pytest.raises(ValueError, match="ephemeral"):
            m.submit_review("a", cwd=str(tmp_path), thread_id=src_tid, ephemeral=True)

        # 5. Native review jobs reject codex_steer.
        rev = m.submit_review("a", cwd=str(tmp_path), title="wait-rev", target_type="custom", instructions="check")
        # Wait until running or submit with prompt="wait" directly via _enqueue? Notice submit_review sets prompt=default_title.
        rev2 = m.submit_review("a", cwd=str(tmp_path), target_type="custom", instructions="wait-rev")
        await asyncio.sleep(0)
        with pytest.raises(ValueError, match="do not support steering"):
            await m.steer("a", rev2["id"], "more")
        gates[rev2["id"]].set()
        await m.result("a", rev2["id"], 1)
    finally:
        await m.shutdown()


async def test_cancel_feedback_resumable_and_rounded_timings(tmp_path):
    gate = asyncio.Event()
    tid = "33333333-3333-4333-8333-333333333333"

    async def runner(job):
        job.status = "running"
        if job.prompt == "block":
            await gate.wait()
        job.thread_id = tid

    m = Manager(runner)
    try:
        fast = m.submit("a", prompt="fast", cwd=str(tmp_path))
        assert fast["resumable"] is False
        done = await m.result("a", fast["id"], 1)
        assert done["resumable"] is True
        assert done["elapsed_sec"] == round(done["elapsed_sec"], 2)
        assert done["created_at"] == round(done["created_at"], 3)
        assert done["events"] and all(ev["time"] == round(ev["time"], 3) for ev in done["events"])

        cancel_completed = await m.cancel("a", fast["id"])
        assert cancel_completed["cancelled"] is False
        assert cancel_completed["already_terminal"] is True

        eph = m.submit("a", prompt="eph", cwd=str(tmp_path), ephemeral=True)
        eph_done = await m.result("a", eph["id"], 1)
        assert eph_done["resumable"] is False

        blocking = m.submit("a", prompt="block", cwd=str(tmp_path))
        await asyncio.sleep(0)
        cancelled = await m.cancel("a", blocking["id"])
        assert cancelled["cancelled"] is True
        assert cancelled["already_terminal"] is False

        cancelled_again = await m.cancel("a", blocking["id"])
        assert cancelled_again["cancelled"] is True
        assert cancelled_again["already_terminal"] is True
    finally:
        gate.set()
        await m.shutdown()


async def test_result_incremental_and_tail_events(tmp_path):
    from codex_worker.jobs import MAX_EVENTS

    gate = asyncio.Event()

    async def runner(job):
        job.status = "running"
        job.note("e1")
        job.note("e2")
        await gate.wait()

    m = Manager(runner)
    try:
        j = m.submit("a", prompt="events", cwd=str(tmp_path))
        await asyncio.sleep(0)
        job = m.get_job("a", j["id"])

        default_res = await m.result("a", j["id"], include_events=False)
        assert "events" not in default_res
        assert "next_event_index" not in default_res
        assert "events_truncated_before_cursor" not in default_res

        full_res = await m.result("a", j["id"], include_events=True)
        assert full_res["next_event_index"] == len(full_res["events"])
        cursor = full_res["next_event_index"]

        caught_up = await m.result("a", j["id"], include_events=False, since_event_index=cursor)
        assert caught_up["events"] == []
        assert caught_up["next_event_index"] == cursor
        assert caught_up["events_truncated_before_cursor"] is False

        job.note("e3")
        job.note("e4")
        delta = await m.result("a", j["id"], include_events=False, since_event_index=cursor)
        assert [ev["text"] for ev in delta["events"]] == ["e3", "e4"]
        assert delta["next_event_index"] == cursor + 2
        assert delta["events_truncated_before_cursor"] is False

        tail = await m.result("a", j["id"], include_events=False, tail_events=2)
        assert [ev["text"] for ev in tail["events"]] == ["e3", "e4"]
        assert tail["next_event_index"] == cursor + 2
        assert "events_truncated_before_cursor" not in tail

        # Exceed MAX_EVENTS to verify sliding-window cursor behavior.
        for idx in range(MAX_EVENTS + 5):
            job.note(f"bulk-{idx}")
        assert job.events_omitted > 0

        stale = await m.result("a", j["id"], include_events=False, since_event_index=0)
        assert stale["events_truncated_before_cursor"] is True
        assert len(stale["events"]) == MAX_EVENTS
        assert stale["next_event_index"] == job.events_omitted + MAX_EVENTS

        in_window = await m.result("a", j["id"], include_events=False, since_event_index=job.events_omitted + 95)
        assert in_window["events_truncated_before_cursor"] is False
        assert len(in_window["events"]) == 5

        for kwargs in (
            {"since_event_index": 0, "tail_events": 1},
            {"since_event_index": -1},
            {"since_event_index": True},
            {"tail_events": 0},
            {"tail_events": MAX_EVENTS + 1},
            {"tail_events": True},
        ):
            with pytest.raises(ValueError):
                await m.result("a", j["id"], **kwargs)

        with pytest.raises(ValueError, match="single job_id"):
            await m.result_many("a", [j["id"]], since_event_index=0)
        with pytest.raises(ValueError, match="single job_id"):
            await m.result_many("a", [j["id"]], tail_events=1)

        gate.set()
        await m.result("a", j["id"], wait_sec=1)
    finally:
        await m.shutdown()


async def test_list_filtering_ordering_and_pagination(tmp_path):
    gate = asyncio.Event()

    async def runner(job):
        job.status = "running"
        if job.prompt.startswith("wait"):
            await gate.wait()

    m = Manager(runner)
    m.configure("a", concurrency=1)
    try:
        done_turn = m.submit("a", prompt="done", title="Done Turn", cwd=str(tmp_path))
        await m.result("a", done_turn["id"], wait_sec=1)
        run_turn = m.submit("a", prompt="wait-1", title="Run Turn", cwd=str(tmp_path))
        await asyncio.sleep(0)
        q_turn = m.submit("a", prompt="wait-2", title="Queued Turn", cwd=str(tmp_path))
        q_rev = m.submit_review("a", title="Queued Review", cwd=str(tmp_path))

        plain = m.list("a")
        assert set(plain) == {"concurrency", "jobs"}
        assert [j["id"] for j in plain["jobs"]] == [done_turn["id"], run_turn["id"], q_turn["id"], q_rev["id"]]

        queued_only = m.list("a", statuses=["queued"])
        assert [j["id"] for j in queued_only["jobs"]] == [q_turn["id"], q_rev["id"]]
        assert queued_only["total_jobs"] == 4
        assert queued_only["matched_jobs"] == 2
        assert queued_only["has_more"] is False

        rev_only = m.list("a", job_kind="review")
        assert [j["id"] for j in rev_only["jobs"]] == [q_rev["id"]]
        assert rev_only["matched_jobs"] == 1

        paged = m.list("a", order="desc", offset=1, limit=2)
        assert [j["id"] for j in paged["jobs"]] == [q_turn["id"], run_turn["id"]]
        assert paged["total_jobs"] == 4
        assert paged["matched_jobs"] == 4
        assert paged["has_more"] is True

        for kwargs in (
            {"statuses": []},
            {"statuses": "queued"},
            {"statuses": ["invalid"]},
            {"job_kind": "other"},
            {"order": "newest"},
            {"offset": -1},
            {"offset": True},
            {"limit": 0},
            {"limit": 33},
            {"limit": True},
        ):
            with pytest.raises(ValueError):
                m.list("a", **kwargs)

        gate.set()
    finally:
        await m.shutdown()


async def test_cancel_many_concurrency_and_queue_race(tmp_path):
    entered = []
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    gates = {}

    async def runner(job):
        entered.append(job.prompt)
        job.status = "running"
        if job.prompt == "done":
            return
        if job.prompt == "cleanup-lock":
            try:
                await asyncio.Event().wait()
            finally:
                cleanup_started.set()
                await release_cleanup.wait()
        gates[job.prompt] = asyncio.Event()
        await gates[job.prompt].wait()

    m = Manager(runner)
    m.configure("a", concurrency=2)
    try:
        done = m.submit("a", prompt="done", cwd=str(tmp_path))
        await m.result("a", done["id"], wait_sec=1)

        r1 = m.submit("a", prompt="r1", cwd=str(tmp_path))
        r2 = m.submit("a", prompt="r2", cwd=str(tmp_path))
        await asyncio.sleep(0)
        q1 = m.submit("a", prompt="q1", cwd=str(tmp_path))
        q2 = m.submit("a", prompt="q2", cwd=str(tmp_path))

        # Validation failures must be atomic and leave active jobs untouched.
        other = m.submit("b", prompt="other", cwd=str(tmp_path))
        await asyncio.sleep(0)
        for bad in ([], "not-a-list", [""], [r1["id"], "missing"], [r1["id"], other["id"]]):
            with pytest.raises(ValueError):
                await m.cancel_many("a", bad)
        assert m.get_job("a", r1["id"]).status == "running"
        assert m.get_job("a", q1["id"]).status == "queued"

        batch = await m.cancel_many("a", [done["id"], r1["id"], q1["id"], r2["id"], r1["id"]])
        assert "q1" not in entered
        assert [item["id"] for item in batch["cancelled"]] == [r1["id"], q1["id"], r2["id"]]
        assert all(item["status"] == "cancelled" for item in batch["cancelled"])
        assert [item["id"] for item in batch["already_terminal"]] == [done["id"]]
        assert batch["already_terminal"][0]["status"] == "completed"

        await asyncio.sleep(0)
        assert "q2" in entered
        assert m.get_job("a", q2["id"]).status == "running"
        gates["q2"].set()
        gates["other"].set()
        await m.result("a", q2["id"], wait_sec=1)

        # Cancelling caller task awaiting cancel_many must not interrupt job cleanup.
        locked = m.submit("a", prompt="cleanup-lock", cwd=str(tmp_path))
        await asyncio.sleep(0)
        waiter = asyncio.create_task(m.cancel_many("a", [locked["id"]]))
        await cleanup_started.wait()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert not m.get_job("a", locked["id"]).done.is_set()
        release_cleanup.set()
        assert (await m.result("a", locked["id"], wait_sec=1))["status"] == "cancelled"
    finally:
        await m.shutdown()


async def test_eviction_prefers_ephemeral_and_delete_clear_methods(tmp_path):
    from codex_worker.jobs import MAX_CHAT_JOBS
    from codex_worker.store import StateStore

    gates = {}

    async def runner(job):
        job.status = "running"
        if job.prompt == "wait":
            gates[job.id] = asyncio.Event()
            await gates[job.id].wait()

    store = StateStore(tmp_path / "state.db")
    m = Manager(runner, store=store)
    m.configure("chat-A", concurrency=1)
    m.configure("chat-B", concurrency=2)
    try:
        # Fill chat-A with 1 persistent job first, then ephemeral jobs up to MAX_CHAT_JOBS.
        persisted = m.submit("chat-A", prompt="keep", cwd=str(tmp_path), ephemeral=False)
        await m.result("chat-A", persisted["id"], wait_sec=1)

        ephs = []
        for idx in range(MAX_CHAT_JOBS - 1):
            ej = m.submit("chat-A", prompt=f"eph-{idx}", cwd=str(tmp_path), ephemeral=True)
            await m.result("chat-A", ej["id"], wait_sec=1)
            ephs.append(ej["id"])

        # Adding one more job evicts the oldest ephemeral job, preserving the older persistent one.
        extra = m.submit("chat-A", prompt="extra", cwd=str(tmp_path), ephemeral=False)
        await m.result("chat-A", extra["id"], wait_sec=1)
        ids_a = [j["id"] for j in m.list("chat-A")["jobs"]]
        assert persisted["id"] in ids_a
        assert ephs[0] not in ids_a

        # Active job cannot be deleted; finished job can be deleted idempotently.
        active = m.submit("chat-A", prompt="wait", cwd=str(tmp_path))
        await asyncio.sleep(0)
        with pytest.raises(ValueError, match="Cannot delete an active job"):
            m.delete_job("chat-A", active["id"])

        # Chat isolation: deleting chat-A job from chat-B is absent/no-op.
        foreign = m.delete_job("chat-B", extra["id"])
        assert foreign == {
            "deleted_id": extra["id"], "deleted_count": 0, "already_absent": True, "remaining_jobs": 0,
        }

        deleted = m.delete_job("chat-A", extra["id"])
        assert deleted["deleted_count"] == 1 and deleted["already_absent"] is False
        again = m.delete_job("chat-A", extra["id"])
        assert again["deleted_count"] == 0 and again["already_absent"] is True

        # clear_finished(chat-A) removes only finished jobs in chat-A, leaving active and chat-B untouched.
        b_done = m.submit("chat-B", prompt="b-done", cwd=str(tmp_path), ephemeral=False)
        await m.result("chat-B", b_done["id"], wait_sec=1)
        cleared_a = m.clear_finished("chat-A")
        assert cleared_a["deleted_count"] == MAX_CHAT_JOBS - 2
        assert [j["id"] for j in m.list("chat-A")["jobs"]] == [active["id"]]
        assert [j["id"] for j in m.list("chat-B")["jobs"]] == [b_done["id"]]

        # Idempotent when no finished jobs remain.
        assert m.clear_finished("chat-A") == {"deleted_ids": [], "deleted_count": 0, "remaining_jobs": 1}

        # clear_all_finished clears finished jobs across all chats while keeping active jobs & preferences.
        cleared_all = m.clear_all_finished()
        assert cleared_all["deleted_count"] == 1
        assert cleared_all["remaining_active_jobs"] == 1
        assert [j["id"] for j in m.list("chat-A")["jobs"]] == [active["id"]]
        assert m.list("chat-B")["jobs"] == []
        assert m.settings("chat-A")["concurrency"] == 1
        assert m.settings("chat-B")["concurrency"] == 2

        gates[active["id"]].set()
        await m.result("chat-A", active["id"], wait_sec=1)
    finally:
        await m.shutdown()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS APFS case-insensitive path test")
async def test_macos_case_insensitive_write_paths_serialize(tmp_path):
    repo = tmp_path / "MixedCaseRepo"
    (repo / ".git").mkdir(parents=True)
    alias = tmp_path / "mixedcaserepo"
    if not alias.exists():
        pytest.skip("Current macOS filesystem is case-sensitive")

    gates = {}
    seen = {}

    async def runner(job):
        job.status = "running"
        seen[job.id] = (job.cwd, job.path_key)
        gates[job.id] = asyncio.Event()
        await gates[job.id].wait()

    m = Manager(runner)
    try:
        first = m.submit("a", prompt="write-1", cwd=str(repo), sandbox="workspace-write")
        second = m.submit("b", prompt="write-2", cwd=str(alias), sandbox="workspace-write")
        await asyncio.sleep(0)
        assert (await m.result("a", first["id"]))["status"] == "running"
        assert (await m.result("b", second["id"]))["status"] == "queued"

        gates[first["id"]].set()
        await m.result("a", first["id"], wait_sec=1)
        await asyncio.sleep(0)
        assert (await m.result("b", second["id"]))["status"] == "running"
        gates[second["id"]].set()
        await m.result("b", second["id"], wait_sec=1)

        assert seen[first["id"]] == seen[second["id"]]
    finally:
        await m.shutdown()
