"""Opt-in live acceptance test. Uses the signed-in Codex account and a disposable workspace."""
import argparse
import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from uuid import uuid4

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from plugin_stdio import worker_process


async def smoke(root, data, work, discovery_only=False):
    params = StdioServerParameters(**worker_process(root, data))
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
        assert tools.keys() == {
            "codex_monitor", "codex_run", "codex_review", "codex_result", "codex_cancel",
            "codex_steer", "codex_list", "codex_settings", "codex_models",
            "codex_history", "codex_diff", "codex_delete_jobs", "codex_cleanup",
        }, tools.keys()
        assert all(tool.annotations and tool.annotations.open_world_hint is False for tool in tools.values())
        assert tools["codex_list"].annotations.read_only_hint is True
        assert tools["codex_review"].annotations.read_only_hint is True
        assert tools["codex_review"].annotations.destructive_hint is False
        assert "concurrency" not in tools["codex_list"].input_schema["properties"]
        assert tools["codex_run"].input_schema["properties"]["timeout_sec"]["default"] is None
        assert tools["codex_run"].input_schema["properties"]["wait_sec"]["maximum"] == 120
        assert tools["codex_result"].input_schema["properties"]["wait_sec"]["maximum"] == 120
        assert "enum" not in json.dumps(tools["codex_run"].input_schema["properties"]["effort"])
        monitor_meta = tools["codex_monitor"].meta
        assert monitor_meta["com.google.antigravity/ui"]["entrypoints"][0]["type"] == "aux_pane"
        for app_tool in ("codex_history", "codex_diff", "codex_delete_jobs", "codex_cleanup"):
            assert tools[app_tool].meta["ui"] == {
                "resourceUri": "ui://codex-worker/monitor.html", "visibility": ["app"],
            }
        html = await session.read_resource("ui://codex-worker/monitor.html")
        ui = html.contents[0].text
        assert len(ui.encode("utf-8")) < 10 * 1024 * 1024
        assert all(tool in ui for tool in (
            "codex_result", "codex_settings", "codex_models", "codex_history",
            "codex_diff", "codex_delete_jobs", "codex_cleanup",
        ))
        assert "waiting_for_conversation" in ui and "missing_conversation_id" in ui
        assert "<!--bundle-->" not in ui and "codex://threads/" not in ui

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

        async def wait_for_command(job):
            for _ in range(100):
                detail = await call("codex_result", {"job_id": job["id"], "include_events": True})
                if detail["status"] == "running" and any(e["text"].startswith("正在执行命令") for e in detail["events"]):
                    return
                await asyncio.sleep(0.3)
            raise AssertionError(f"No running command observed for {job['id']}")

        for unbound_tool in ("codex_monitor", "codex_list"):
            unbound = await session.call_tool(unbound_tool, {})
            assert not unbound.is_error, unbound.content
            unbound_data = unbound.structured_content or json.loads(unbound.content[0].text)
            assert unbound_data.get("result", unbound_data) == {
                "concurrency": 2, "jobs": [], "waiting_for_conversation": True,
            }
        unbound_settings = await session.call_tool("codex_settings", {})
        assert unbound_settings.is_error
        assert unbound_settings.structured_content == {"code": "missing_conversation_id"}

        assert (await call("codex_monitor"))["concurrency"] == 2
        initial = await call("codex_settings")
        assert {
            k: initial[k]
            for k in (
                "model", "effort", "service_tier", "default_sandbox",
                "default_ephemeral", "review_ephemeral", "concurrency", "default_timeout_sec",
            )
        } == {
            "model": None, "effort": None, "service_tier": None, "default_sandbox": "read-only",
            "default_ephemeral": False, "review_ephemeral": True, "concurrency": 2, "default_timeout_sec": 86400,
        }
        assert all(k in initial for k in ("effective_model", "effective_effort", "effective_service_tier"))
        assert (await call("codex_models", {"refresh": False})) == {"models": [], "cached": False}
        if discovery_only:
            print("PASS MCP handshake / eleven tools / monitor resource / chat settings", flush=True)
            return
        catalog = (await call("codex_models"))["models"]
        assert catalog
        assert (await call("codex_models", {"refresh": False}))["models"] == catalog
        chosen = next((model for model in catalog if model["isDefault"]), catalog[0])
        model = chosen["model"]
        supported = {item["reasoningEffort"] for item in chosen["supportedReasoningEfforts"]}
        effort = chosen["defaultReasoningEffort"]
        assert chosen["displayName"] and (not supported or effort in supported), chosen
        defaults = {
            "model": model,
            "effort": effort if supported else None,
            "service_tier": None,
            "default_sandbox": "read-only",
            "default_ephemeral": False,
            "review_ephemeral": True,
            "concurrency": 1,
            "default_timeout_sec": 600,
        }
        expected_defaults = {
            **defaults,
            "effective_model": model,
            "effective_effort": defaults["effort"],
            "effective_service_tier": initial["effective_service_tier"],
        }
        assert await call("codex_settings", {"settings": defaults}) == expected_defaults
        assert await call("codex_settings", {"settings": {"concurrency": 8}}) == {
            **expected_defaults, "concurrency": 8,
        }
        assert (await call("codex_list"))["concurrency"] == 8
        assert await call("codex_settings", {"settings": {"concurrency": 1}}) == expected_defaults
        assert await call("codex_settings", chat="B") == initial
        assert (await call("codex_list"))["concurrency"] == 1
        assert (await call("codex_list", chat="B")) == {"concurrency": 2, "jobs": []}
        print(f"PASS native catalog ({len(catalog)} models) / settings isolation", flush=True)
        nonce = "worker-" + uuid4().hex[:10]
        write = await call("codex_run", {"title": "Test file edit", "cwd": str(work), "sandbox": "workspace-write",
            "prompt": f"Use apply_patch to add exactly one file marker.txt containing {nonce} and a newline. "
                      "Use the patch tool so the edit is reported by Codex. Reply DONE after writing it."})
        assert (write["model"], write["effort"]) == (model, defaults["effort"])
        edited = await finish(write)
        assert edited["health"] == "normal" and edited["last_native_event_at"]
        assert (work / "marker.txt").read_text(encoding="utf-8").strip() == nonce, edited["output"]
        assert any(Path(f["path"]).name == "marker.txt" for f in edited["files"]), edited["files"]
        print("PASS default model and effort / write / native file-change event", flush=True)
        resumed = await call("codex_run", {"cwd": str(work), "thread_id": edited["thread_id"],
            "prompt": "Without using tools, reply with just the worker- verification string from my previous instruction."})
        reply = await finish(resumed)
        assert reply["thread_id"] == edited["thread_id"] and reply["output"].strip() == nonce, reply["output"]
        print("PASS read-only resume / previous context", flush=True)

        history = await call("codex_history", {"job_id": resumed["id"]})
        assert [turn["id"] for turn in history["turns"]] == [edited["turn_id"], reply["turn_id"]], history
        assert any(nonce in message["text"] for message in history["turns"][0]["messages"] if message["role"] == "user")
        assert any(nonce in message["text"] for message in history["turns"][-1]["messages"] if message["role"] == "assistant")
        old = await call("codex_history", {"job_id": edited["id"]})
        assert [turn["id"] for turn in old["turns"]] == [edited["turn_id"]], old
        foreign = await session.call_tool("codex_history", {"job_id": resumed["id"]},
                                          meta={"antigravity.google/conversation_id": "B"})
        assert foreign.is_error
        for detail in (edited, reply):
            if detail["token_usage"] is not None:
                assert all(detail["token_usage"][key] >= 0 for key in ("input_tokens", "output_tokens", "total_tokens"))
        reported = ["reported" if detail["token_usage"] is not None else "unavailable" for detail in (edited, reply)]
        print(f"PASS anchored history / turn isolation / token usage (new: {reported[0]}, resumed: {reported[1]})", flush=True)

        await call("codex_settings", {"settings": {"model": None, "effort": None, "concurrency": 2,
                                                   "default_timeout_sec": 86400}})
        assert await call("codex_settings") == initial

        command = "Start-Sleep -Seconds 12" if os.name == "nt" else "sleep 12"
        running = await call("codex_run", {"cwd": str(work),
            "prompt": f"Use the shell tool to run {command} now. Wait for it to exit, then reply FIRST, unless I update the instruction."})
        await wait_for_command(running)
        await call("codex_steer", {"job_id": running["id"], "instruction": "After the wait, reply with exactly STEER-OK instead."})
        assert "STEER-OK" in (await finish(running))["output"]
        print("PASS native turn steering", flush=True)
        quiet_command = "Start-Sleep -Seconds 90" if os.name == "nt" else "sleep 90"
        waiting = await call("codex_run", {"cwd": str(work), "prompt": f"Run {quiet_command} and wait for completion."})
        await wait_for_command(waiting)
        # Some runtimes emit progress during a silent command. Either the
        # native stream or a successful probe must still be live after 45 s.
        await asyncio.sleep(46)
        detail = await call("codex_result", {"job_id": waiting["id"]})
        assert detail["status"] == "running", detail
        assert time() - max(detail["last_native_event_at"] or 0, detail["last_probe_at"] or 0) < 45
        print("PASS silent command / " + ("thread/read probe" if detail["last_probe_at"] else "native progress"), flush=True)
        assert (await call("codex_cancel", {"job_id": waiting["id"]}))["status"] == "cancelled"
        assert (await call("codex_list", chat="B"))["jobs"] == []
        print("PASS running cancellation / isolated queues / embedded panel", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plugin", type=Path, default=Path(__file__).resolve().parents[1] / "plugin")
    parser.add_argument("--discovery-only", action="store_true", help="Verify the plugin without submitting model tasks")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="codex-worker-acceptance-") as tmp:
        work = Path(tmp) / "work"
        work.mkdir()
        asyncio.run(smoke(args.plugin.resolve(), Path(tmp) / "data", work, args.discovery_only))
