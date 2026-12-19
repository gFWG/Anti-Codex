import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin" / "worker"))
from codex_worker import backend


def item(kind, **kwargs):
    return NS(type=kind, **kwargs)


def event(method, **kwargs):
    return NS(method=method, payload=NS(**kwargs))


def token_usage(input_tokens, output_tokens, *, thread_id="actual-thread", turn_id="turn", total_tokens=None):
    counts = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens if total_tokens is None else total_tokens,
        "cached_input_tokens": 0,
        "reasoning_output_tokens": 0,
    }
    payload = backend.ThreadTokenUsageUpdatedNotification(
        thread_id=thread_id, turn_id=turn_id, token_usage={"total": counts, "last": counts},
    )
    return NS(method="thread/tokenUsage/updated", payload=payload)


class Job:
    prompt = "hello"
    cwd = "C:/work"
    sandbox = "workspace-write"
    model = "model"
    effort = "high"
    thread_id = None
    turn_id = None
    turn = None
    status = "queued"
    output = ""
    token_usage = None
    def __init__(self):
        self.notes, self.files, self.commands, self.file_diffs = [], [], [], []
        self.turn_diff = None
    def note(self, value):
        self.notes.append(value)
    def changed(self, path, kind):
        self.files.append((path, kind))
    def record_command(self, item_id, **entry):
        self.commands.append((item_id, entry))
    def set_turn_diff(self, diff):
        self.turn_diff = diff
    def record_file_diff(self, path, kind, diff):
        if diff:
            self.file_diffs.append((path, kind, diff))


class Handle:
    id = "turn"
    def __init__(self, events):
        self.events, self.interrupted = events, False
    async def stream(self):
        for e in self.events:
            if e == "wait":
                await asyncio.Event().wait()
            yield e
    async def interrupt(self):
        self.interrupted = True


class Client:
    def __init__(self, handle):
        self.handle = handle
        self.thread_options = None
        self.turn_options = None
        self.id = "actual-thread"
        self.closed = False
    async def __aenter__(self): return self
    async def __aexit__(self, *args): self.closed = True
    async def thread_start(self, **kwargs):
        self.thread_options = kwargs
        return self
    async def thread_resume(self, thread_id, **kwargs):
        self.resumed = thread_id
        self.thread_options = kwargs
        return self
    async def turn(self, prompt, **kwargs):
        self.turn_options = kwargs
        return self.handle


class BackendTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(backend.runtime, "prepare_runtime"))
        self.client_type = self.enterContext(patch.object(backend, "AsyncCodex"))

    async def run_with(self, job, handle):
        client = Client(handle)
        self.client_type.return_value = client
        await backend.run_job(job)
        return client

    async def test_mapping_and_resume(self):
        change = NS(path="old", kind=NS(root=NS(type="update", move_path="new")))
        events = [event("item/completed", item=NS(root=item("agentMessage", phase="commentary", text="secret"))),
                  event("item/completed", item=NS(root=item("fileChange", status="completed", changes=[change]))),
                  event("item/completed", item=NS(root=item("agentMessage", phase="final_answer", text="answer"))),
                  event("turn/completed", turn=NS(id="turn", status="completed", error=None))]
        job = Job(); job.thread_id = "previous"
        client = await self.run_with(job, Handle(events))
        self.assertEqual(job.output, "answer")
        self.assertEqual(job.files, [("old", "delete"), ("new", "add")])
        self.assertEqual(client.resumed, "previous")
        self.assertIs(client.thread_options["include_turns"], False)
        self.assertEqual(client.thread_options["approval_mode"], backend.ApprovalMode.deny_all)
        self.assertEqual(client.turn_options["effort"], "high")
        self.assertTrue(client.closed)
        self.assertIsNone(job.turn)

    async def test_failure_keeps_partial(self):
        job = Job()
        handle = Handle([
            token_usage(40, 8),
            event("item/completed", item=item("agentMessage", phase="partial_answer", text="partial")),
            event("turn/completed", turn=NS(id="turn", status="failed", error=NS(message="failed"))),
        ])
        with self.assertRaisesRegex(RuntimeError, "failed"):
            await self.run_with(job, handle)
        self.assertEqual(job.output, "partial")
        self.assertIsNone(job.token_usage)
        self.assertFalse(handle.interrupted)

    async def test_token_usage_excludes_other_threads_and_turns(self):
        terminal = event("turn/completed", turn=NS(id="turn", status="completed"))
        job = Job()
        await self.run_with(job, Handle([
            token_usage(40, 8),
            token_usage(400, 80, thread_id="different-thread"),
            token_usage(400, 80, turn_id="different-turn"),
            terminal,
        ]))
        self.assertEqual(job.token_usage, {"input_tokens": 40, "output_tokens": 8, "total_tokens": 48})

    async def test_invalidated_token_totals_remain_unavailable(self):
        terminal = event("turn/completed", turn=NS(id="turn", status="completed"))
        for incompatible_count in (token_usage(15, 4), token_usage(0, 0, total_tokens=100000)):
            with self.subTest(incompatible_count=incompatible_count):
                job = Job()
                await self.run_with(job, Handle([
                    token_usage(40, 8),
                    incompatible_count,
                    token_usage(50, 10),
                    terminal,
                ]))
                self.assertIsNone(job.token_usage)

    async def test_cancel_interrupts_before_close(self):
        job = Job(); handle = Handle(["wait"]); client = Client(handle)
        self.client_type.return_value = client
        task = asyncio.create_task(backend.run_job(job))
        while job.turn is None: await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError): await task
        self.assertTrue(handle.interrupted)
        self.assertTrue(client.closed)
        self.assertEqual(job.status, "cancelled")
        self.assertIsNone(job.turn)

    async def test_start_and_resume_errors_close_client(self):
        for resume in (False, True):
            job = Job()
            if resume: job.thread_id = "old"
            client = Client(Handle([]))
            async def fail(*args, **kwargs): raise RuntimeError("startup error")
            client.thread_resume = fail
            client.thread_start = fail
            self.client_type.return_value = client
            with self.assertRaisesRegex(RuntimeError, "startup error"):
                await backend.run_job(job)
            self.assertTrue(client.closed)
            self.assertIsNone(job.turn)

    async def test_reconnect_before_submission_and_close_each_attempt(self):
        self.enterContext(patch.object(backend, "RETRY_DELAYS", (0, 0, 0)))
        terminal = event("turn/completed", turn=NS(id="turn", status="completed"))
        failed = Client(Handle([]))
        failed.thread_start = AsyncMock(side_effect=backend.TransportClosedError("disconnected"))
        ready = Client(Handle([terminal]))
        ready.turn = AsyncMock(wraps=ready.turn)
        self.client_type.side_effect = [failed, ready]
        await backend.run_job(Job())
        self.assertTrue(failed.closed and ready.closed)
        self.assertIsNone(failed.turn_options)
        ready.turn.assert_awaited_once()

    async def test_quiet_active_thread_keeps_running_and_accepts_native_events(self):
        events = asyncio.Queue()
        class LiveHandle(Handle):
            async def stream(self):
                while True:
                    yield await events.get()
        self.enterContext(patch.object(backend, "PROBE_INTERVAL", 0.01))
        self.enterContext(patch.object(backend, "QUIET_AFTER", 0.01))
        client = Client(LiveHandle([]))
        client.read = AsyncMock(return_value=NS(thread=NS(id=client.id, status=NS(type="active"))))
        self.client_type.return_value = client
        job = Job()
        task = asyncio.create_task(backend.run_job(job))
        try:
            async with asyncio.timeout(2):
                while getattr(job, "health", None) != "quiet":
                    await asyncio.sleep(0.005)
                self.assertTrue(job.last_probe_at)
                self.assertIsNone(getattr(job, "last_native_event_at", None))
                await events.put(event("error", will_retry=True))
                while job.health != "retrying":
                    await asyncio.sleep(0)
                self.assertTrue(job.last_native_event_at)
                await events.put(event("item/reasoning/textDelta", delta="unused"))
                while job.health != "normal":
                    await asyncio.sleep(0)
                await events.put(event("turn/completed", turn=NS(id="turn", status="completed")))
                await task
            self.assertFalse(client.handle.interrupted)
            self.assertFalse(any("unused" in note for note in job.notes))
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_legacy_probe_does_not_cancel_the_turn(self):
        self.enterContext(patch.object(backend, "PROBE_INTERVAL", 0.01))
        finish = asyncio.Event()
        class LiveHandle(Handle):
            async def stream(self):
                await finish.wait()
                yield event("turn/completed", turn=NS(id=self.id, status="completed"))
        client = Client(LiveHandle([]))
        client.read = AsyncMock(side_effect=backend.MethodNotFoundError(-32601, "thread/read unavailable"))
        self.client_type.return_value = client
        job = Job()
        task = asyncio.create_task(backend.run_job(job))
        try:
            async with asyncio.timeout(2):
                while not any("兼容" in note for note in job.notes):
                    await asyncio.sleep(0.005)
                finish.set()
                await task
            self.assertFalse(client.handle.interrupted)
            client.read.assert_awaited_once()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_slow_probe_with_live_events_stays_single_flight(self):
        probed = asyncio.Event()
        finish = asyncio.Event()
        class ActiveHandle(Handle):
            async def stream(self):
                # Let a probe start, then resume native activity during the query.
                await probed.wait()
                while not finish.is_set():
                    yield event("item/agentMessage/delta", delta="unused")
                    await asyncio.sleep(0.01)
                yield event("turn/completed", turn=NS(id=self.id, status="completed"))
        async def slow_read():
            probed.set()
            await asyncio.Event().wait()
        self.enterContext(patch.object(backend, "PROBE_INTERVAL", 0.01))
        self.enterContext(patch.object(backend, "PROBE_TIMEOUT", 0.1))
        client = Client(ActiveHandle([]))
        client.read = AsyncMock(side_effect=slow_read)
        self.client_type.return_value = client
        task = asyncio.create_task(backend.run_job(Job()))
        try:
            async with asyncio.timeout(3):
                await probed.wait()
                await asyncio.sleep(0.25)
                finish.set()
                await task
            client.read.assert_awaited_once()
            self.assertFalse(client.handle.interrupted)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_idle_thread_recovers_exact_turn_on_original_connection(self):
        self.enterContext(patch.object(backend, "PROBE_INTERVAL", 0.01))
        client = Client(Handle(["wait"]))
        job = Job()
        answer = NS(id="turn", status="completed", completed_at=100, items=[
            item("agentMessage", phase="final_answer", text="recovered"),
        ])
        idle = NS(id=client.id, status=NS(type="idle"))
        client.read = AsyncMock(side_effect=[NS(thread=idle), NS(thread=NS(**vars(idle), turns=[answer]))])
        self.client_type.return_value = client
        await asyncio.wait_for(backend.run_job(job), 2)
        self.assertEqual(job.output, "recovered")
        self.assertTrue(client.closed)
        self.assertFalse(client.handle.interrupted)
        self.assertEqual(client.read.await_args.kwargs, {"include_turns": True})

    async def test_safe_activity_and_final_precedence(self):
        job = Job()
        command = item("commandExecution", id="cmd1", status="failed", exit_code=2, duration_ms=1500,
                       command="pytest -q\necho second line",
                       command_actions=[NS(root=NS(type="unknown"))])
        events = [event("item/started", item=command), event("item/completed", item=command),
                  NS(method="error", payload=backend.UnknownNotification(params={"turnId": "turn"})),
                  event("item/completed", item=item("agentMessage", phase="final_answer", text="final")),
                  event("item/completed", item=item("agentMessage", phase="partial_answer", text="late")),
                  event("turn/completed", turn=NS(id="turn", status="completed", error=None))]
        await self.run_with(job, Handle(events))
        self.assertEqual(job.output, "final")
        self.assertIn("正在执行命令：pytest -q …", job.notes)
        self.assertIn("命令执行失败（退出码 2，1.5s）：pytest -q …", job.notes)
        self.assertTrue(all("secret" not in note for note in job.notes))
        self.assertEqual(job.commands[-1][1]["status"], "failed")
        self.assertEqual(job.commands[-1][1]["exit_code"], 2)
        self.assertEqual(job.commands[-1][1]["duration_ms"], 1500)

    def test_command_action_inference_for_powershell_wrappers(self):
        cases = [
            (
                '"C:\\Program Files\\PowerShell\\7\\pwsh.exe" -Command "rg --files -g \'README*\'"',
                ["unknown"],
                ["search"],
            ),
            (
                '"C:\\Program Files\\PowerShell\\7\\pwsh.exe" -Command \'Get-ChildItem -Force | Select-Object Name\'',
                [],
                ["listFiles"],
            ),
            (
                '"C:\\Program Files\\PowerShell\\7\\pwsh.exe" -NoProfile -Command \'Get-Content README.md -TotalCount 60\'',
                ["unknown"],
                ["read"],
            ),
            (
                'powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -Command "gci && gc README.md"',
                ["unknown"],
                ["listFiles", "read"],
            ),
            (
                "pytest -q",
                ["unknown"],
                ["unknown"],
            ),
        ]
        for command_text, native_types, expected in cases:
            cmd_item = item(
                "commandExecution",
                id="cmd",
                command=command_text,
                command_actions=[NS(root=NS(type=t)) for t in native_types],
            )
            self.assertEqual(backend._extract_command_actions(cmd_item), expected)

    def test_command_action_inference_for_posix_shell_wrappers(self):
        cases = [
            (
                '/bin/zsh -lc "rg --files"',
                ["unknown"],
                ["search"],
            ),
            (
                "/bin/bash -c 'ls -la && cat README.md'",
                [],
                ["listFiles", "read"],
            ),
            (
                'sh -l -c "grep foo bar.py"',
                ["unknown"],
                ["search"],
            ),
            (
                "/usr/bin/env zsh -lc 'head -n 20 README.md'",
                ["unknown"],
                ["read"],
            ),
            (
                "pytest -q",
                ["unknown"],
                ["unknown"],
            ),
        ]
        for command_text, native_types, expected in cases:
            cmd_item = item(
                "commandExecution",
                id="cmd",
                command=command_text,
                command_actions=[NS(root=NS(type=t)) for t in native_types],
            )
            self.assertEqual(backend._extract_command_actions(cmd_item), expected)

    async def test_metadata_backfill_reroute_live_usage_and_diffs(self):
        live_usages = []
        handle = Handle([
            event("turn/diff/updated", thread_id="actual-thread", turn_id="turn",
                  diff="--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-a\n+b\n"),
            event("model/rerouted", thread_id="actual-thread", turn_id="turn", to_model="gpt-6.3-astra"),
            token_usage(25, 5),
            event("item/completed", item=NS(root=item(
                "fileChange", status="completed",
                changes=[NS(path="app.py", kind=NS(root=NS(type="update", move_path=None)), diff="@@ -1 +1 @@\n-a\n+b\n")],
            ))),
            event("turn/completed", turn=NS(id="turn", status="completed", error=None)),
        ])
        orig_stream = handle.stream

        async def observing_stream():
            async for ev in orig_stream():
                yield ev
                live_usages.append(job.token_usage)

        handle.stream = observing_stream
        job = Job()
        job.model = None
        job.effort = None
        client = Client(handle)
        client._client = NS()

        async def thread_start(**kwargs):
            client.thread_options = kwargs
            return NS(model="gpt-6-luna", reasoning_effort=NS(value="persistent"), thread=NS(id="actual-thread"))

        client._client.thread_start = thread_start
        async def api_thread_start(**kwargs):
            await client._client.thread_start(**kwargs)
            return client
        client.thread_start = api_thread_start
        self.client_type.return_value = client

        await backend.run_job(job)
        self.assertEqual(job.model, "gpt-6.3-astra")
        self.assertEqual(job.effort, "persistent")
        self.assertIn("模型已切换为 gpt-6.3-astra", job.notes)
        self.assertIn("文件修改完成（1 个文件：app.py）", job.notes)
        self.assertIn({"input_tokens": 25, "output_tokens": 5, "total_tokens": 30}, live_usages)
        self.assertIn("+b", job.turn_diff)
        self.assertEqual(job.file_diffs[0][0], "app.py")

    async def test_resume_does_not_overwrite_explicit_effort(self):
        job = Job()
        job.thread_id = "prev-thread"
        job.model = None
        job.effort = "low"
        client = Client(Handle([event("turn/completed", turn=NS(id="turn", status="completed", error=None))]))
        client._client = NS()

        async def thread_resume(thread_id, **kwargs):
            return NS(model="gpt-6.3-astra", reasoning_effort=NS(value="persistent"), thread=NS(id=thread_id))

        client._client.thread_resume = thread_resume
        async def api_thread_resume(thread_id, **kwargs):
            await client._client.thread_resume(thread_id, **kwargs)
            return client
        client.thread_resume = api_thread_resume
        self.client_type.return_value = client

        await backend.run_job(job)
        self.assertEqual(job.model, "gpt-6.3-astra")
        self.assertEqual(job.effort, "low")

    async def test_cancel_during_sdk_entry_waits_then_closes(self):
        job = Job()
        started = asyncio.Event()
        release = asyncio.Event()
        class SlowClient(Client):
            async def __aenter__(self):
                started.set()
                await release.wait()
                return self
        client = SlowClient(Handle([]))
        self.client_type.return_value = client
        task = asyncio.create_task(backend.run_job(job))
        await started.wait()
        task.cancel()
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        release.set()
        with self.assertRaises(asyncio.CancelledError): await task
        self.assertTrue(client.closed)
        self.assertEqual(job.status, "cancelled")
        self.assertIsNone(job.turn)

    def test_bounded(self):
        result = backend._bounded("a" * 70000 + "end")
        self.assertLessEqual(len(result), backend.OUTPUT_LIMIT)
        self.assertIn("[Output truncated]", result)
        self.assertTrue(result.endswith("end"))

    async def test_cancel_during_unanswered_handshake(self):
        started, closed = asyncio.Event(), asyncio.Event()

        class UnresponsiveHandshake:
            async def __aenter__(self):
                started.set()
                await closed.wait()
                raise RuntimeError("transport closed")

            async def close(self):
                closed.set()

        async def open_client():
            async with backend.runtime.owned_client(UnresponsiveHandshake()):
                self.fail("unresponsive client entered")

        task = asyncio.create_task(open_client())
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        self.assertTrue(closed.is_set())

    async def test_service_tier_passed_when_set_and_omitted_when_none(self):
        terminal = event("turn/completed", turn=NS(id="turn", status="completed", error=None))
        job_default = Job()
        default_client = await self.run_with(job_default, Handle([terminal]))
        self.assertNotIn("service_tier", default_client.thread_options)
        self.assertNotIn("service_tier", default_client.turn_options)

        job_fast = Job()
        job_fast.service_tier = "fast"
        fast_client = await self.run_with(job_fast, Handle([terminal]))
        self.assertEqual(fast_client.thread_options["service_tier"], "fast")
        self.assertEqual(fast_client.turn_options["service_tier"], "fast")


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_handshake_cleanup_wakes_initialize_sent_after_reader_failure(self):
        from openai_codex import AsyncCodex, CodexConfig
        from codex_worker import runtime

        peer = "import sys; print('{bad json', flush=True); list(sys.stdin)"
        client = AsyncCodex(CodexConfig(launch_args_override=(sys.executable, "-u", "-c", peer)))
        low = client._client
        raw = low._sync
        initialize = low.initialize
        sent_late = asyncio.Event()
        async def late_initialize():
            while raw._reader_thread.is_alive():
                await asyncio.sleep(0.005)
            sent_late.set()
            return await initialize()

        async def enter():
            async with runtime.owned_client(client, entry_timeout=1):
                self.fail("invalid peer initialized")

        with patch.object(low, "initialize", late_initialize):
            task = asyncio.create_task(enter())
            try:
                done, _ = await asyncio.wait({task}, timeout=4)
                self.assertIn(task, done)
                with self.assertRaises(TimeoutError):
                    await task
                self.assertTrue(sent_late.is_set())
                self.assertFalse(raw._router._response_waiters)
                self.assertIsNone(raw._proc)
            finally:
                # A regression must fail the test without hanging pytest's executor.
                raw._router.fail_all(backend.TransportClosedError("test teardown"))
                await asyncio.gather(task, return_exceptions=True)

    async def test_preparation_timeout_cleans_up_before_releasing_install_lock(self):
        from codex_worker import runtime

        closed = asyncio.Event()
        async def install():
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()

        with patch.dict(runtime.os.environ, CODEX_WORKER_CLI=""), \
             patch.object(runtime, "PREPARE_TIMEOUT", 0.02), \
             patch.object(runtime, "_install_runtime", install):
            with self.assertRaisesRegex(RuntimeError, "超时"):
                await runtime.prepare_runtime()
        self.assertTrue(closed.is_set())
        self.assertFalse(runtime._install_lock.locked())

    async def test_fork_ephemeral_images_output_schema_and_review(self):
        # 1. Fork + ephemeral + images + output_schema
        schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "additionalProperties": False}
        job = Job()
        job.model = None
        job.effort = None
        job.fork_thread_id = "11111111-1111-4111-8111-111111111111"
        job.forked_from_thread_id = job.fork_thread_id
        job.ephemeral = True
        job.images = ("/tmp/a.png", "/tmp/b.jpg")
        job.output_schema = schema

        handle = Handle([event("turn/completed", turn=NS(id="turn", status="completed", error=None))])
        client = Client(handle)
        client.id = "forked-thread-id"
        client._client = NS()

        async def low_fork(thread_id, **kwargs):
            return NS(model="gpt-6.3-astra", reasoning_effort=NS(value="high"), thread=NS(id="forked-thread-id"))

        client._client.thread_fork = low_fork

        async def api_fork(thread_id, **kwargs):
            client.forked = (thread_id, kwargs)
            await client._client.thread_fork(thread_id, **kwargs)
            return client

        client.thread_fork = api_fork
        captured_turn = {}

        async def api_turn(prompt, **kwargs):
            captured_turn["input"] = prompt
            captured_turn["kwargs"] = kwargs
            return handle

        client.turn = api_turn

        with patch.object(backend.runtime, "prepare_runtime"), \
             patch.object(backend, "AsyncCodex", return_value=client):
            await backend.run_job(job)

        self.assertEqual(client.forked[0], "11111111-1111-4111-8111-111111111111")
        self.assertIs(client.forked[1]["ephemeral"], True)
        self.assertIs(client.forked[1]["include_turns"], False)
        self.assertEqual(job.thread_id, "forked-thread-id")
        self.assertEqual((job.model, job.effort), ("gpt-6.3-astra", "high"))
        self.assertEqual(
            captured_turn["input"],
            [backend.TextInput("hello"), backend.LocalImageInput("/tmp/a.png"), backend.LocalImageInput("/tmp/b.jpg")],
        )
        self.assertEqual(captured_turn["kwargs"]["output_schema"], schema)

        # 2. Ephemeral disconnect skips _read_saved_result.
        eph_job = Job()
        eph_job.ephemeral = True
        eph_handle = Handle([RuntimeError("stream dropped")])
        eph_handle.stream = AsyncMock(side_effect=RuntimeError("dropped"))

        async def broken_stream():
            if False:
                yield None
            raise RuntimeError("dropped")

        eph_handle.stream = broken_stream
        eph_client = Client(eph_handle)
        with patch.object(backend.runtime, "prepare_runtime"), \
             patch.object(backend, "AsyncCodex", return_value=eph_client), \
             patch.object(backend, "_read_saved_result") as read_saved:
            with self.assertRaisesRegex(RuntimeError, "临时会话连接中断"):
                await backend.run_job(eph_job)
        read_saved.assert_not_called()

        # 3. Native review passes model_reasoning_effort and captures exitedReviewMode.
        rev_job = Job()
        rev_job.job_kind = "review"
        rev_job.sandbox = "read-only"
        rev_job.ephemeral = True
        rev_job.effort = "high"
        rev_job.review_target = {"type": "uncommittedChanges"}
        rev_handle = Handle([
            event("item/started", item=NS(root=item("enteredReviewMode", review="uncommitted changes"))),
            event("item/completed", item=NS(root=item("exitedReviewMode", review="Looks clean."))),
            event("turn/completed", turn=NS(id="turn", status="completed", error=None)),
        ])
        rev_client = Client(rev_handle)
        with patch.object(backend.runtime, "prepare_runtime"), \
             patch.object(backend, "AsyncCodex", return_value=rev_client), \
             patch.object(backend, "_start_review_turn", AsyncMock(return_value=rev_handle)) as start_rev:
            await backend.run_job(rev_job)
        self.assertEqual(rev_client.thread_options["config"], {"model_reasoning_effort": "high"})
        self.assertIs(rev_client.thread_options["ephemeral"], True)
        start_rev.assert_awaited_once_with(rev_client, "actual-thread", {"type": "uncommittedChanges"})
        self.assertEqual(rev_job.output, "Looks clean.")
        self.assertIn("开始代码审查：uncommitted changes", rev_job.notes)
        self.assertIn("代码审查完成", rev_job.notes)


if __name__ == "__main__": unittest.main()


