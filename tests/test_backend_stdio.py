"""Exercise transport failures against the locked SDK and actual stdio child processes."""
import asyncio
import json
from pathlib import Path
import subprocess
import sys


THREAD_ID = "11111111-1111-4111-8111-111111111111"
TURN_ID = "22222222-2222-4222-8222-222222222222"


def serve(scenario, work):
    """Respond to the subset of Codex App Server requests used by these tests."""
    thread = {
        "id": THREAD_ID, "sessionId": THREAD_ID, "cwd": str(work), "modelProvider": "test",
        "cliVersion": "0.175.0", "createdAt": 1, "updatedAt": 1, "source": "cli",
        "preview": "", "ephemeral": False, "status": {"type": "active", "activeFlags": []},
        "turns": [],
    }
    turn = {"id": TURN_ID, "status": "inProgress", "items": []}
    for line in sys.stdin:
        request = json.loads(line)
        method = request["method"]
        with (work / "requests.txt").open("a", encoding="utf-8") as log:
            print(method, file=log)
        if "id" not in request:
            continue
        if method == "initialize":
            result = {"userAgent": "stdio-test/0.175.0"}
        elif method == "thread/start":
            result = {
                "thread": thread, "model": "test", "modelProvider": "test", "cwd": str(work),
                "approvalPolicy": "never", "approvalsReviewer": "user", "sandbox": {"type": "readOnly"},
            }
        elif method == "turn/start":
            if scenario == "lost-ack":
                return
            if scenario == "silent-start":
                continue
            result = {"turn": turn}
        elif method == "thread/read":
            assert request["params"]["threadId"] == THREAD_ID
            if request["params"].get("includeTurns"):
                # An older runtime may label incomplete reconstructed history as completed.
                item = {"id": "final", "type": "agentMessage", "phase": "final_answer", "text": "restored"}
                turn.update(status="completed", items=[item])
                if scenario in {"recorded", "malformed"}:
                    turn["completedAt"] = 2
                thread.update(status={"type": "idle"}, turns=[turn])
            elif scenario in {"recorded", "incomplete"}:
                return  # Drop the running session while its first probe is in flight.
            elif scenario == "unresponsive":
                continue
            elif scenario == "malformed":
                # Leave stdin open after killing the SDK's response reader.
                print("broken JSON", flush=True)
                continue
            result = {"thread": thread}
        elif method == "turn/interrupt":
            continue  # The shell process must still be reaped if interruption never acknowledges.
        elif method == "turn/steer":
            result = {"turnId": TURN_ID}
        else:
            raise AssertionError(f"unexpected method: {method}")
        print(json.dumps({"id": request["id"], "result": result}), flush=True)


if __name__ == "__main__":
    serve(sys.argv[1], Path(sys.argv[2]))
    sys.exit()


import pytest
from openai_codex import CodexConfig
from openai_codex.errors import TransportClosedError

from codex_worker import backend
from codex_worker.jobs import Manager


@pytest.fixture
async def worker(tmp_path, scenario, monkeypatch):
    command = (sys.executable, "-u", __file__, scenario, str(tmp_path))
    monkeypatch.setattr(backend.runtime, "config", lambda cwd: CodexConfig(launch_args_override=command))
    monkeypatch.setenv("CODEX_WORKER_CLI", sys.executable)  # No runtime installation.
    monkeypatch.setattr(backend, "PROBE_INTERVAL", 0.05)
    monkeypatch.setattr(backend, "PROBE_TIMEOUT", 0.15)
    monkeypatch.setattr(backend, "QUIET_AFTER", 0.05)
    monkeypatch.setattr(backend, "INTERRUPT_TIMEOUT", 0.15)
    monkeypatch.setattr(backend, "RPC_TIMEOUT", 1)
    monkeypatch.setattr(backend, "RETRY_DELAYS", (0.01, 0.02, 0.04))

    children = []
    popen = subprocess.Popen

    def spawn(*args, **kwargs):
        child = popen(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", spawn)
    manager = Manager(backend.run_job)
    try:
        yield manager, children
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=3)
        await asyncio.wait_for(manager.shutdown(), 5)


@pytest.mark.parametrize(("scenario", "expected"), [
    ("lost-ack", "failed"), ("silent-start", "failed"),
    ("recorded", "completed"), ("incomplete", "failed"),
    ("unresponsive", "failed"), ("quiet", "cancelled"),
])
async def test_transport_recovery_never_repeats_a_turn(worker, tmp_path, scenario, expected):
    manager, children = worker
    job = manager.submit("chat", cwd=str(tmp_path), prompt="one turn", sandbox="workspace-write")
    if scenario == "quiet":
        async with asyncio.timeout(5):
            while (await manager.result("chat", job["id"]))["health"] != "quiet":
                await asyncio.sleep(0.01)
        assert len(children) == 1 and children[0].poll() is None
        await asyncio.wait_for(manager.cancel("chat", job["id"]), 5)

    detail = await manager.result("chat", job["id"], wait_sec=5)
    assert detail["status"] == expected, detail
    assert detail["thread_id"] == THREAD_ID
    assert detail["turn_id"] == (None if scenario in {"lost-ack", "silent-start"} else TURN_ID)
    if expected == "completed":
        assert detail["output"] == "restored"
    calls = (tmp_path / "requests.txt").read_text(encoding="utf-8").splitlines()
    assert calls.count("turn/start") == 1
    assert calls.count("thread/start") == 1
    assert len(children) >= (2 if scenario in {"recorded", "incomplete", "unresponsive"} else 1)
    assert all(child.poll() is not None for child in children)
    assert not manager.active


@pytest.mark.parametrize("scenario", ["malformed"])
async def test_reader_failure_recovers_and_releases_a_late_control_rpc(worker, tmp_path, monkeypatch, scenario):
    manager, children = worker
    client = backend.AsyncCodex(backend.runtime.config(tmp_path))
    monkeypatch.setattr(backend, "AsyncCodex", lambda config: client)
    close = client.close
    log = tmp_path / "requests.txt"
    late_steer = None

    async def race_close_with_steer():
        nonlocal late_steer
        # A control caller can have a handle even after the reader has reported EOF or bad JSON.
        # Let its stdio write reach the live child before the owned client closes the transport.
        late_steer = asyncio.create_task(client._client.turn_steer(THREAD_ID, TURN_ID, "later"))
        try:
            async with asyncio.timeout(2):
                while "turn/steer" not in log.read_text(encoding="utf-8").splitlines():
                    await asyncio.sleep(0.01)
        finally:
            await close()

    monkeypatch.setattr(client, "close", race_close_with_steer)
    try:
        job = manager.submit("chat", cwd=str(tmp_path), prompt="one turn")
        detail = await manager.result("chat", job["id"], wait_sec=5)
        assert (detail["status"], detail["output"]) == ("completed", "restored"), detail
        calls = log.read_text(encoding="utf-8").splitlines()
        assert calls.count("turn/start") == 1 and "turn/interrupt" not in calls
        assert len(children) == 2 and all(child.poll() is not None for child in children)
        assert late_steer is not None
        with pytest.raises(TransportClosedError):
            await asyncio.wait_for(asyncio.shield(late_steer), 1)
    finally:
        # On a regression the SDK 0.175 reader cannot wake this executor thread itself.
        client._client._sync._router.fail_all(TransportClosedError("test teardown"))
        if late_steer is not None:
            await asyncio.gather(late_steer, return_exceptions=True)
