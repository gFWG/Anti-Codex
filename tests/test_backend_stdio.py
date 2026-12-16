"""Exercise transport failures against the locked SDK and actual stdio child processes."""
import asyncio
import json
from pathlib import Path
import subprocess
import sys


THREAD_ID = "11111111-1111-4111-8111-111111111111"
TURN_ID = "22222222-2222-4222-8222-222222222222"
PREVIOUS_TURN_ID = "33333333-3333-4333-8333-333333333333"


def usage_event(thread_id, turn_id, input_tokens, output_tokens):
    counts = {
        "inputTokens": input_tokens, "outputTokens": output_tokens,
        "totalTokens": input_tokens + output_tokens,
        "cachedInputTokens": 0, "reasoningOutputTokens": 0,
    }
    return {
        "method": "thread/tokenUsage/updated",
        "params": {
            "threadId": thread_id, "turnId": turn_id,
            "tokenUsage": {"total": counts, "last": counts},
        },
    }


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
        notifications = []
        with (work / "requests.txt").open("a", encoding="utf-8") as log:
            print(method, file=log)
        if "id" not in request:
            continue
        if method == "initialize":
            result = {"userAgent": "stdio-test/0.175.0"}
        elif method in ("thread/start", "thread/resume", "thread/fork"):
            if method == "thread/fork":
                if request["params"].get("ephemeral") and not request["params"].get("excludeTurns"):
                    err = {"id": request["id"], "error": {"code": -32600, "message": "ephemeral paginated thread/fork requires `excludeTurns: true`"}}
                    sys.stdout.write(json.dumps(err) + "\n")
                    sys.stdout.flush()
                    continue
                thread["ephemeral"] = bool(request["params"].get("ephemeral", False))
            if method in ("thread/resume", "thread/fork"):
                assert request["params"].get("excludeTurns") is True, request["params"]
            result = {
                "thread": thread, "model": "test-model", "modelProvider": "test", "cwd": str(work),
                "reasoningEffort": "persistent",
                "approvalPolicy": "never", "approvalsReviewer": "user", "sandbox": {"type": "readOnly"},
            }
            if method == "thread/resume" and scenario == "resume-usage":
                notifications = [usage_event(THREAD_ID, PREVIOUS_TURN_ID, 100, 20)]
            elif method == "thread/resume" and scenario == "resume-no-baseline":
                notifications = [usage_event("different-thread", PREVIOUS_TURN_ID, 100, 20)]
            elif method == "thread/fork" and scenario == "fork-usage":
                notifications = [usage_event(THREAD_ID, PREVIOUS_TURN_ID, 100, 20)]
        elif method == "review/start":
            result = {"reviewThreadId": THREAD_ID, "turn": turn}
            if scenario == "review-ok":
                notifications = [
                    {
                        "method": "item/started",
                        "params": {
                            "threadId": THREAD_ID,
                            "turnId": TURN_ID,
                            "startedAtMs": 1,
                            "item": {"id": "rev1", "type": "enteredReviewMode", "review": "uncommitted"},
                        },
                    },
                    {
                        "method": "item/completed",
                        "params": {
                            "threadId": THREAD_ID,
                            "turnId": TURN_ID,
                            "completedAtMs": 2,
                            "item": {"id": "rev2", "type": "exitedReviewMode", "review": "STDIO-REVIEW-OK"},
                        },
                    },
                    {
                        "method": "turn/completed",
                        "params": {"threadId": THREAD_ID, "turn": {**turn, "status": "completed"}},
                    },
                ]
        elif method == "turn/start":
            if scenario == "lost-ack":
                return
            if scenario == "silent-start":
                continue
            result = {"turn": turn}
            if scenario == "ephemeral-drop":
                sys.stdout.write(json.dumps({"id": request["id"], "result": result}) + "\n")
                sys.stdout.flush()
                return
            if scenario in {"fresh-usage", "recorded", "resume-usage", "resume-no-baseline", "fork-usage"}:
                base_input, base_output = (100, 20) if scenario.startswith(("resume-", "fork-")) else (0, 0)
                notifications = [
                    usage_event(THREAD_ID, TURN_ID, base_input + 20, base_output + 4),
                    usage_event(THREAD_ID, TURN_ID, base_input + 30, base_output + 8),
                    usage_event(THREAD_ID, TURN_ID, base_input + 30, base_output + 8),
                ]
                if scenario != "recorded":
                    notifications.append({
                        "method": "turn/completed",
                        "params": {"threadId": THREAD_ID, "turn": {**turn, "status": "completed"}},
                    })
        elif method == "thread/read":
            assert request["params"]["threadId"] == THREAD_ID
            if request["params"].get("includeTurns"):
                # An older runtime may label incomplete reconstructed history as completed.
                item = {"id": "final", "type": "agentMessage", "phase": "final_answer", "text": "restored"}
                if scenario == "review-recorded":
                    item = {"id": "rev2", "type": "exitedReviewMode", "review": "REVIEW-RECOVERED"}
                fchange = {
                    "id": "fc1", "type": "fileChange", "status": "completed",
                    "changes": [{"path": "note.txt", "kind": {"type": "update"}, "diff": "@@ -1 +1 @@\n-a\n+b\n"}],
                }
                cmd = {
                    "id": "cmd1", "type": "commandExecution", "status": "completed",
                    "command": "pytest -q", "commandActions": [], "cwd": str(work),
                    "exitCode": 0, "durationMs": 42,
                }
                turn.update(status="completed", items=[fchange, cmd, item])
                if scenario in {"recorded", "malformed", "review-recorded"}:
                    turn["completedAt"] = 2
                thread.update(status={"type": "idle"}, turns=[turn])
            elif scenario in {"recorded", "incomplete", "review-recorded"}:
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
        # The native resume replay follows the response on the same connection.
        messages = [{"id": request["id"], "result": result}, *notifications]
        sys.stdout.write("".join(json.dumps(message) + "\n" for message in messages))
        sys.stdout.flush()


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
    monkeypatch.setattr(backend, "RPC_TIMEOUT", 3)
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

    detail = await manager.result("chat", job["id"], wait_sec=10, include_diff=True, include_commands=True)
    assert detail["status"] == expected, detail
    assert detail["thread_id"] == THREAD_ID
    assert detail["model"] == "test-model"
    assert detail["effort"] == "persistent"
    assert detail["turn_id"] == (None if scenario in {"lost-ack", "silent-start"} else TURN_ID)
    if expected == "completed":
        assert detail["output"] == "restored"
        assert "+b" in detail["diff"]
        assert detail["commands"][0]["command"] == "pytest -q"
    assert detail["token_usage"] is None
    calls = (tmp_path / "requests.txt").read_text(encoding="utf-8").splitlines()
    assert calls.count("turn/start") == 1
    assert calls.count("thread/start") == 1
    assert len(children) >= (2 if scenario in {"recorded", "incomplete", "unresponsive"} else 1)
    assert all(child.poll() is not None for child in children)
    assert not manager.active


@pytest.mark.parametrize(("scenario", "expected"), [
    ("fresh-usage", {"input_tokens": 30, "output_tokens": 8, "total_tokens": 38}),
    ("resume-usage", {"input_tokens": 30, "output_tokens": 8, "total_tokens": 38}),
    ("resume-no-baseline", None),
])
async def test_token_usage_follows_the_original_turn(worker, tmp_path, scenario, expected):
    manager, children = worker
    is_resume = scenario.startswith("resume-")
    job = manager.submit("chat", cwd=str(tmp_path), prompt="count tokens",
                         thread_id=THREAD_ID if is_resume else None)
    detail = await manager.result("chat", job["id"], wait_sec=10)
    assert detail["status"] == "completed", detail
    assert detail["token_usage"] == expected
    calls = (tmp_path / "requests.txt").read_text(encoding="utf-8").splitlines()
    assert calls.count("turn/start") == 1
    assert calls.count("thread/resume" if is_resume else "thread/start") == 1
    assert "thread/read" not in calls
    assert len(children) == 1 and children[0].poll() is not None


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
        detail = await manager.result("chat", job["id"], wait_sec=10)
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


@pytest.mark.parametrize(("scenario", "ephemeral"), [("fork-usage", False), ("fork-usage", True)])
async def test_stdio_fork_consumes_replay_and_completes(worker, tmp_path, scenario, ephemeral):
    manager, children = worker
    source_thread = "44444444-4444-4444-8444-444444444444"
    job = manager.submit("chat", cwd=str(tmp_path), prompt="fork check", fork_thread_id=source_thread, ephemeral=ephemeral)
    detail = await manager.result("chat", job["id"], wait_sec=10)
    assert detail["status"] == "completed", detail
    assert detail["ephemeral"] is ephemeral
    assert detail["thread_id"] == THREAD_ID
    assert detail["forked_from_thread_id"] == source_thread
    assert detail["token_usage"] == {"input_tokens": 30, "output_tokens": 8, "total_tokens": 38}
    calls = (tmp_path / "requests.txt").read_text(encoding="utf-8").splitlines()
    assert calls.count("thread/fork") == 1
    assert calls.count("turn/start") == 1
    assert len(children) == 1 and children[0].poll() is not None


@pytest.mark.parametrize("scenario", ["ephemeral-drop"])
async def test_stdio_ephemeral_disconnect_skips_thread_read(worker, tmp_path, scenario):
    manager, children = worker
    job = manager.submit("chat", cwd=str(tmp_path), prompt="ephemeral", ephemeral=True)
    detail = await manager.result("chat", job["id"], wait_sec=10)
    assert detail["status"] == "failed", detail
    assert "临时会话连接中断" in detail["error"]
    calls = (tmp_path / "requests.txt").read_text(encoding="utf-8").splitlines()
    assert calls.count("thread/start") == 1
    assert "thread/read" not in calls
    assert len(children) == 1


@pytest.mark.parametrize("scenario", ["review-ok", "review-recorded"])
async def test_stdio_native_review_and_recovery(worker, tmp_path, scenario):
    manager, children = worker
    job = manager.submit_review(
        "chat",
        cwd=str(tmp_path),
        target_type="uncommitted_changes",
        ephemeral=(scenario == "review-ok"),
    )
    detail = await manager.result("chat", job["id"], wait_sec=10)
    assert detail["status"] == "completed", detail
    expected_output = "STDIO-REVIEW-OK" if scenario == "review-ok" else "REVIEW-RECOVERED"
    assert detail["output"] == expected_output
    calls = (tmp_path / "requests.txt").read_text(encoding="utf-8").splitlines()
    assert calls.count("review/start") == 1
    assert "turn/start" not in calls
    assert all(child.poll() is not None for child in children)
