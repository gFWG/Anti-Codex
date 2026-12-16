import asyncio
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin" / "worker"))
from codex_worker import jobs, runtime
from openai_codex import client as sdk_client


@pytest.mark.asyncio
async def test_interrupt_does_not_wait_for_blocked_writer(monkeypatch):
    from codex_worker import backend

    monkeypatch.setattr(backend, "INTERRUPT_TIMEOUT", 0.05)
    release = threading.Event()
    started = threading.Event()
    finished = asyncio.Event()

    def write():
        started.set()
        release.wait(3)

    async def interrupt():
        writer = asyncio.create_task(asyncio.to_thread(write))
        try:
            await asyncio.shield(writer)
        except asyncio.CancelledError:
            await writer
            raise RuntimeError("pipe closed")
        finally:
            finished.set()

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            release.set()

    async def run():
        async with runtime.owned_client(Client()):
            await backend._interrupt(Mock(interrupt=interrupt))

    task = asyncio.create_task(run())
    try:
        done, _ = await asyncio.wait({task}, timeout=1)
        assert task in done
        task.result()
        assert release.is_set()
        await asyncio.wait_for(finished.wait(), 1)
        assert started.is_set()
    finally:
        release.set()
        await task


@pytest.mark.asyncio
async def test_blocked_close(monkeypatch, capsys):
    monkeypatch.setattr(runtime, "CLOSE_TIMEOUT", 0.04)
    release = threading.Event()

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            await asyncio.to_thread(release.wait, 3)

    try:
        async with asyncio.timeout(1), runtime.owned_client(Client()):
            pass
        assert "close timed out" in capsys.readouterr().err
    finally:
        release.set()


@pytest.mark.asyncio
async def test_late_entry(monkeypatch):
    monkeypatch.setattr(runtime, "ENTRY_CLEANUP_TIMEOUT", 0.04)
    release, closed = asyncio.Event(), asyncio.Event()

    class Client:
        async def __aenter__(self):
            await release.wait()
            return self

        async def __aexit__(self, *_):
            closed.set()

    async with asyncio.timeout(1):
        with pytest.raises(TimeoutError):
            async with runtime.owned_client(Client(), entry_timeout=0.01):
                pytest.fail("unexpected entry")
        release.set()
        await closed.wait()


def _alive(pid):
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        stat = Path(f"/proc/{pid}/stat")
        try:
            return not stat.exists() or stat.read_text().split(") ")[1][0] != "Z"
        except FileNotFoundError:
            return False
    import ctypes as ct
    from ctypes import wintypes as wt
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wt.HANDLE
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        assert ct.get_last_error() == 87
        return False
    try:
        code = wt.DWORD()
        assert kernel.GetExitCodeProcess(wt.HANDLE(handle), ct.byref(code))
        return code.value == 259
    finally:
        kernel.CloseHandle(wt.HANDLE(handle))


def test_sdk_tree(tmp_path):
    pidfile = tmp_path / "pid"
    script = """
import subprocess, sys, time
from pathlib import Path
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
Path(sys.argv[1]).write_text(str(child.pid))
time.sleep(60)
"""
    assert sdk_client.subprocess is not subprocess
    proc = sdk_client.subprocess.Popen([sys.executable, "-c", script, str(pidfile)])
    try:
        if os.name == "nt":
            import ctypes as ct
            member = ct.c_int()
            assert runtime._kernel.IsProcessInJob(ct.c_void_p(proc._handle),
                                                  ct.c_void_p(proc._codex_job), ct.byref(member))
            assert member.value
        else:
            assert os.getsid(proc.pid) == proc.pid
        deadline = time.monotonic() + 5
        while not pidfile.exists() or not pidfile.stat().st_size:
            assert time.monotonic() < deadline
            time.sleep(0.02)
        pid = int(pidfile.read_text())
        assert _alive(pid)
    finally:
        runtime.kill_process_tree(proc)
    assert proc.returncode is not None
    deadline = time.monotonic() + 5
    while _alive(pid):
        assert time.monotonic() < deadline
        time.sleep(0.02)


@pytest.mark.asyncio
async def test_pending_keeps_writer_and_shutdown_closes_store(monkeypatch, tmp_path):
    monkeypatch.setattr(jobs, "CANCEL_WAIT_SEC", 0.03)
    monkeypatch.setattr(jobs, "SHUTDOWN_WAIT_SEC", 0.03)
    started, release = asyncio.Event(), asyncio.Event()

    async def runner(job):
        job.status = "running"
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await release.wait()

    manager = jobs.Manager(runner)
    store = manager.store = Mock()
    args = dict(cwd=str(tmp_path), sandbox="workspace-write", prompt="write")
    jid = manager.submit("a", **args)["id"]
    job = manager.get_job("a", jid)
    try:
        async with asyncio.timeout(2):
            await started.wait()
            result = await manager.cancel("a", jid)
            assert result["cancel_pending"] and not result["cancelled"]
            batch = await manager.cancel_many("a", [jid])
            assert not batch["cancelled"] and not batch["already_terminal"]
            assert [item["id"] for item in batch["pending"]] == [jid]
            assert manager.submit("b", **args)["status"] == "queued"
            await manager.shutdown()
            store.close.assert_called_once()
            assert not job.done.is_set()
    finally:
        release.set()
        await asyncio.wait_for(job.done.wait(), 2)


@pytest.mark.asyncio
async def test_real_blocked_stdin(monkeypatch):
    from openai_codex import CodexConfig
    from openai_codex.async_client import AsyncCodexClient

    monkeypatch.setattr(runtime, "CLOSE_TIMEOUT", 0.2)
    command = (sys.executable, "-c", "import time; time.sleep(10)")
    client = AsyncCodexClient(CodexConfig(launch_args_override=command))
    async with asyncio.timeout(4):
        async with runtime.owned_client(client):
            proc = client._sync._proc
            writer = asyncio.create_task(asyncio.to_thread(proc.stdin.write, "x" * 2_000_000))
            await asyncio.sleep(0.1)
            assert not writer.done()
        assert proc.returncode is not None
        assert client._sync._proc is None
        with pytest.raises(OSError):
            await writer


@pytest.mark.asyncio
async def test_cleanup_deadline_resists_cancellation(monkeypatch):
    for name in ("ENTRY_CLEANUP_TIMEOUT", "CLOSE_TIMEOUT", "KILL_WAIT_SEC"):
        monkeypatch.setattr(runtime, name, 0.02)
    release = asyncio.Event()

    async def stuck():
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()

    task = asyncio.create_task(runtime._finish_cleanup(stuck()))
    try:
        await asyncio.sleep(0.01)
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=1)
        assert task in done
        with pytest.raises(RuntimeError, match="deadline"):
            task.result()
    finally:
        release.set()


def test_wait_timeout_does_not_mark_killed(monkeypatch):
    proc = Mock(pid=123, _codex_job=None, _codex_killed=False)
    if os.name != "nt":
        monkeypatch.setattr(os, "killpg", Mock())
    proc.wait.side_effect = subprocess.TimeoutExpired("codex", 5)
    with pytest.raises(subprocess.TimeoutExpired):
        runtime.kill_process_tree(proc)
    assert not proc._codex_killed


def test_failed_tree_kill_falls_back_but_stays_unconfirmed(monkeypatch):
    proc = Mock(pid=123, _codex_job=42, _codex_killed=False)
    proc.poll.return_value = 1
    if os.name == "nt":
        kernel = Mock()
        kernel.TerminateJobObject.return_value = 0
        monkeypatch.setattr(runtime, "_kernel", kernel)
    else:
        monkeypatch.setattr(os, "killpg", Mock(side_effect=PermissionError()))
    with pytest.raises(RuntimeError, match="termination failed"):
        runtime.kill_process_tree(proc)
    proc.kill.assert_called_once()
    assert not proc._codex_killed


@pytest.mark.asyncio
async def test_stuck_kill_quarantines_only_overlapping_writes(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime, "CLOSE_TIMEOUT", 0.02)
    monkeypatch.setattr(runtime, "KILL_WAIT_SEC", 0.02)
    release = threading.Event()
    monkeypatch.setattr(runtime, "kill_process_tree", lambda proc: release.wait(4))

    async def runner(job):
        if job.prompt == "first":
            try:
                await runtime._terminate(object())
            except RuntimeError:
                pass  # Simulate a backend recovery handler.

    manager = jobs.Manager(runner)
    args = dict(cwd=str(tmp_path), sandbox="workspace-write")
    try:
        first = manager.submit("a", prompt="first", **args)
        job = manager.get_job("a", first["id"])
        await asyncio.wait_for(job.done.wait(), 1)
        assert job.status == "failed" and "blocked" in job.error
        assert not manager.active
        assert manager.submit("b", prompt="other", **args)["status"] == "queued"
        assert manager.submit("c", prompt="read", cwd=str(tmp_path))["status"] != "queued"
    finally:
        release.set()
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["probe", "steer"])
async def test_stubborn_rpc_does_not_delay_cleanup(monkeypatch, tmp_path, kind):
    from codex_worker import backend, lifecycle

    monkeypatch.setattr(lifecycle, "DRAIN_TIMEOUT", 0.03)
    monkeypatch.setattr(backend, "PROBE_INTERVAL", 0.01)
    started, release = asyncio.Event(), asyncio.Event()

    async def stuck():
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()
            raise RuntimeError("late RPC error")

    async def stream():
        await release.wait()
        yield None

    async def runner(job):
        if kind == "probe":
            await backend._receive_turn(job, Mock(read=stuck), Mock(stream=stream), None)
        else:
            job.pending_steer = asyncio.create_task(stuck())
            await started.wait()

    manager = jobs.Manager(runner)
    jid = manager.submit("a", prompt="run", cwd=str(tmp_path))["id"]
    job = manager.get_job("a", jid)
    try:
        await asyncio.wait_for(started.wait(), 1)
        if kind == "probe":
            job.task.cancel()
        await asyncio.wait_for(job.done.wait(), 1)
        assert job.pending_steer is None
        assert job.status == ("cancelled" if kind == "probe" else "completed")
    finally:
        release.set()
        await manager.shutdown()
