"""Opt-in live acceptance test. Uses the signed-in Codex account and a disposable workspace."""
import argparse
import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def smoke(root, data, work):
    params = StdioServerParameters(
        command="uvx", args=["--python", "3.12", "--from", str(root / "launcher"),
                             "codex-worker", str(root), str(data)], env=dict(os.environ))
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        names = {tool.name for tool in (await session.list_tools()).tools}
        assert names == {"codex_monitor", "codex_run", "codex_result", "codex_cancel", "codex_steer", "codex_list"}, names
        html = await session.read_resource("ui://codex-worker/monitor.html")
        assert "codex_result" in html.contents[0].text and "<!--bundle-->" not in html.contents[0].text

        async def call(name, args=None, chat="A"):
            meta = {"antigravity.google/conversation_id": chat}
            res = await session.call_tool(name, args or {}, meta=meta, read_timeout_seconds=90)
            assert not res.is_error, res.content
            data = res.structured_content or json.loads(res.content[0].text)
            return data.get("result", data)

        async def finish(job):
            for _ in range(4):
                detail = await call("codex_result", {"job_id": job["id"], "wait_sec": 30, "include_events": True})
                if detail["status"] in {"completed", "cancelled", "failed", "timed_out"}:
                    assert detail["status"] == "completed", (detail["status"], detail["error"], detail["output"])
                    return detail
            raise AssertionError("Live job did not complete")

        assert (await call("codex_monitor"))["limit"] == 2
        await call("codex_list", {"concurrency": 1})
        assert (await call("codex_list", chat="B")) == {"limit": 2, "jobs": []}
        nonce = "worker-" + uuid4().hex[:10]
        write = await call("codex_run", {"title": "Test file edit", "cwd": str(work), "sandbox": "workspace-write",
            "prompt": f"Use apply_patch to add exactly one file marker.txt containing {nonce} and a newline. "
                      "Use the patch tool so the edit is reported by Codex. Reply DONE after writing it."})
        edited = await finish(write)
        assert (work / "marker.txt").read_text(encoding="utf-8").strip() == nonce, edited["output"]
        assert any(Path(f["path"]).name == "marker.txt" for f in edited["files"]), edited["files"]
        print("PASS write / native file-change event", flush=True)
        resumed = await call("codex_run", {"cwd": str(work), "thread_id": edited["thread_id"],
            "prompt": "Without using tools, reply with just the worker- verification string from my previous instruction."})
        reply = await finish(resumed)
        assert reply["thread_id"] == edited["thread_id"] and reply["output"].strip() == nonce, reply["output"]
        print("PASS read-only resume / previous context", flush=True)

        command = "Start-Sleep -Seconds 12" if os.name == "nt" else "sleep 12"
        running = await call("codex_run", {"cwd": str(work),
            "prompt": f"Use the shell tool to run {command} now. Wait for it to exit, then reply FIRST, unless I update the instruction."})
        for _ in range(100):
            detail = await call("codex_result", {"job_id": running["id"], "include_events": True})
            if detail["status"] == "running" and any("命令" in e["text"] for e in detail["events"]):
                break
            await asyncio.sleep(0.3)
        await call("codex_steer", {"job_id": running["id"], "instruction": "After the wait, reply with exactly STEER-OK instead."})
        assert "STEER-OK" in (await finish(running))["output"]
        print("PASS native turn steering", flush=True)
        waiting = await call("codex_run", {"cwd": str(work), "prompt": f"Run {command} and wait for completion."})
        for _ in range(100):
            detail = await call("codex_result", {"job_id": waiting["id"], "include_events": True})
            if detail["status"] == "running" and any("命令" in e["text"] for e in detail["events"]):
                break
            await asyncio.sleep(0.3)
        assert (await call("codex_cancel", {"job_id": waiting["id"]}))["status"] == "cancelled"
        assert (await call("codex_list", chat="B"))["jobs"] == []
        print("PASS running cancellation / isolated queues / embedded panel", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plugin", type=Path, default=Path(__file__).resolve().parents[1] / "plugin")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="codex-worker-acceptance-") as tmp:
        work = Path(tmp) / "work"
        work.mkdir()
        asyncio.run(smoke(args.plugin.resolve(), Path(tmp) / "data", work))
