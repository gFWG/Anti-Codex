import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin" / "worker"))
from codex_worker import backend


def item(kind, **kwargs):
    return NS(type=kind, **kwargs)


def event(method, **kwargs):
    return NS(method=method, payload=NS(**kwargs))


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
    def __init__(self):
        self.notes, self.files = [], []
    def note(self, value):
        self.notes.append(value)
    def changed(self, path, kind):
        self.files.append((path, kind))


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
    async def run_with(self, job, handle):
        client = Client(handle)
        async def prepare(): pass
        with patch.object(backend.runtime, "prepare_runtime", prepare), patch.object(backend.runtime, "config", lambda cwd: cwd), patch.object(backend, "AsyncCodex", lambda config: client):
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
        self.assertEqual(client.thread_options["approval_mode"], backend.ApprovalMode.deny_all)
        self.assertEqual(client.turn_options["effort"], "high")
        self.assertTrue(client.closed)
        self.assertIsNone(job.turn)

    async def test_failure_keeps_partial(self):
        job = Job()
        handle = Handle([event("item/completed", item=item("agentMessage", phase="partial_answer", text="partial")), event("turn/completed", turn=NS(id="turn", status="failed", error=NS(message="failed")))])
        with self.assertRaisesRegex(RuntimeError, "failed"):
            await self.run_with(job, handle)
        self.assertEqual(job.output, "partial")
        self.assertFalse(handle.interrupted)

    async def test_cancel_interrupts_before_close(self):
        job = Job(); handle = Handle(["wait"]); client = Client(handle)
        async def prepare(): pass
        with patch.object(backend.runtime, "prepare_runtime", prepare), patch.object(backend.runtime, "config", lambda cwd: cwd), patch.object(backend, "AsyncCodex", lambda config: client):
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
            async def prepare(): pass
            with patch.object(backend.runtime, "prepare_runtime", prepare), patch.object(backend.runtime, "config", lambda cwd: cwd), patch.object(backend, "AsyncCodex", lambda config: client):
                with self.assertRaisesRegex(RuntimeError, "startup error"):
                    await backend.run_job(job)
            self.assertTrue(client.closed)
            self.assertIsNone(job.turn)

    async def test_safe_activity_and_final_precedence(self):
        job = Job()
        command = item("commandExecution", status="failed", exit_code=2, command="private")
        events = [event("item/started", item=command), event("item/completed", item=command),
                  event("item/completed", item=item("agentMessage", phase="final_answer", text="final")),
                  event("item/completed", item=item("agentMessage", phase="partial_answer", text="late")),
                  event("turn/completed", turn=NS(id="turn", status="completed", error=None))]
        await self.run_with(job, Handle(events))
        self.assertEqual(job.output, "final")
        self.assertIn("命令执行失败（退出码 2）", job.notes)
        self.assertTrue(all("private" not in note for note in job.notes))

    async def test_cancel_during_sdk_entry_waits_then_closes(self):
        job = Job()
        client = Client(Handle([]))
        started = asyncio.Event()
        release = asyncio.Event()
        async def enter():
            started.set()
            await release.wait()
            return client
        # Special methods resolve on the type, so use a small subclass.
        class SlowClient(Client):
            async def __aenter__(self):
                return await enter()
        client = SlowClient(Handle([]))
        async def prepare(): pass
        with patch.object(backend.runtime, "prepare_runtime", prepare), patch.object(backend.runtime, "config", lambda cwd: cwd), patch.object(backend, "AsyncCodex", lambda config: client):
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
            async with backend._owned_client(None):
                self.fail("unresponsive client entered")

        with patch.object(backend, "AsyncCodex", return_value=UnresponsiveHandshake()):
            task = asyncio.create_task(open_client())
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
        self.assertTrue(closed.is_set())


if __name__ == "__main__": unittest.main()


