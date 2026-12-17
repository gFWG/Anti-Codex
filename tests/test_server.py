import asyncio
import json
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.mcpserver.exceptions import ToolError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin" / "worker"))
from codex_worker import server
from codex_worker.jobs import MAX_TIMEOUT_SEC, RESULT_DIFF_BYTES, Manager


def make_ctx(chat: str = "chat-A"):
    return SimpleNamespace(request_context=SimpleNamespace(meta={"antigravity.google/conversation_id": chat}))


def _stdio_params(tmp_path: Path) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "codex_worker.server"],
        env={**os.environ, "PLUGIN_DATA": str(tmp_path), "CODEX_HOME": str(tmp_path)},
    )


@pytest.fixture
async def isolated_manager(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    gates = {}

    async def runner(job):
        job.status = "running"
        if job.prompt == "wait":
            gates[job.id] = asyncio.Event()
            await gates[job.id].wait()
        job.output = f"ran:{job.effort}"

    mgr = Manager(runner)
    monkeypatch.setattr(server, "manager", mgr)
    try:
        yield mgr, gates
    finally:
        await mgr.shutdown()


async def test_tool_schemas_annotations_and_visibility():
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    assert set(tools) == {
        "codex_monitor", "codex_history", "codex_diff", "codex_delete_jobs", "codex_cleanup",
        "codex_run", "codex_review", "codex_list", "codex_settings", "codex_models", "codex_result",
        "codex_cancel", "codex_steer",
    }
    expected = {
        "codex_monitor": (True, False, True, False),
        "codex_history": (True, False, True, False),
        "codex_diff": (True, False, True, False),
        "codex_delete_jobs": (False, True, True, False),
        "codex_cleanup": (False, True, True, False),
        "codex_models": (True, False, True, False),
        "codex_result": (True, False, True, False),
        "codex_list": (True, False, True, False),
        "codex_review": (True, False, False, False),
        "codex_settings": (False, False, True, False),
        "codex_cancel": (False, False, True, False),
        "codex_steer": (False, False, False, False),
        "codex_run": (False, True, False, False),
    }
    for name, (ro, dest, idem, ow) in expected.items():
        ann = tools[name].annotations
        assert ann is not None, name
        assert (ann.read_only_hint, ann.destructive_hint, ann.idempotent_hint, ann.open_world_hint) == (ro, dest, idem, ow), name

    user_tools = (
        "codex_monitor", "codex_run", "codex_review", "codex_list",
        "codex_settings", "codex_models", "codex_result", "codex_cancel", "codex_steer",
    )
    for name in user_tools:
        tool = tools[name]
        assert tool.description and tool.description.strip(), name
        for prop_name, prop_schema in tool.input_schema.get("properties", {}).items():
            desc = prop_schema.get("description")
            assert isinstance(desc, str) and desc.strip(), f"{name}.{prop_name} missing description"

    run_props = tools["codex_run"].input_schema["properties"]
    assert "enum" not in json.dumps(run_props["effort"])
    assert run_props["wait_sec"]["maximum"] == 120
    for key in ("fork_thread_id", "ephemeral", "output_schema", "images"):
        assert key in run_props

    review_props = tools["codex_review"].input_schema["properties"]
    for key in ("target_type", "branch", "sha", "commit_title", "instructions", "ephemeral", "wait_sec"):
        assert key in review_props

    list_props = tools["codex_list"].input_schema["properties"]
    assert "concurrency" not in list_props
    for key in ("statuses", "job_kind", "order", "offset", "limit"):
        assert key in list_props

    result_props = tools["codex_result"].input_schema["properties"]
    assert result_props["wait_sec"]["maximum"] == 120
    for key in ("since_event_index", "tail_events"):
        assert key in result_props

    cancel_props = tools["codex_cancel"].input_schema["properties"]
    assert "job_id" in cancel_props and "job_ids" in cancel_props

    settings_props = tools["codex_settings"].input_schema["$defs"]["SettingsInput"]["properties"]
    assert "enum" not in json.dumps(settings_props["effort"])
    assert settings_props["concurrency"]["type"] == "integer"
    assert settings_props["default_timeout_sec"]["type"] == "integer"
    for prop_name, prop_schema in settings_props.items():
        desc = prop_schema.get("description")
        assert isinstance(desc, str) and desc.strip(), f"SettingsInput.{prop_name} missing description"

    for app_tool in ("codex_diff", "codex_delete_jobs", "codex_cleanup"):
        assert tools[app_tool].meta["ui"] == {
            "resourceUri": "ui://codex-worker/monitor.html",
            "visibility": ["app"],
        }


async def test_effort_values_and_persistent(isolated_manager, tmp_path):
    ctx = make_ctx("chat-effort")
    updated = await server.codex_settings(ctx, server.SettingsInput(effort="persistent"))
    assert updated == {
        "model": None,
        "effort": "persistent",
        "service_tier": None,
        "default_sandbox": "read-only",
        "default_ephemeral": False,
        "review_ephemeral": True,
        "concurrency": 2,
        "default_timeout_sec": MAX_TIMEOUT_SEC,
        "effective_model": None,
        "effective_effort": "persistent",
        "effective_service_tier": None,
    }
    job = await server.codex_run(ctx, prompt="check", cwd=str(tmp_path), effort="future-tier")
    assert job["effort"] == "future-tier"
    detail = await server.codex_result(ctx, job["id"], wait_sec=1)
    assert detail["status"] == "completed"
    assert detail["output"] == "ran:future-tier"


async def test_settings_patch_semantics_and_null_validation(isolated_manager):
    ctx = make_ctx("chat-patch")
    initial = await server.codex_settings(ctx, server.SettingsInput(
        model="gpt-6.3-astra",
        effort="persistent",
        service_tier="fast",
        default_sandbox="workspace-write",
        default_ephemeral=True,
        review_ephemeral=False,
        concurrency=4,
        default_timeout_sec=300,
    ))
    assert initial == {
        "model": "gpt-6.3-astra",
        "effort": "persistent",
        "service_tier": "fast",
        "default_sandbox": "workspace-write",
        "default_ephemeral": True,
        "review_ephemeral": False,
        "concurrency": 4,
        "default_timeout_sec": 300,
        "effective_model": "gpt-6.3-astra",
        "effective_effort": "persistent",
        "effective_service_tier": "fast",
    }

    # Partial update preserves untouched fields.
    patched = await server.codex_settings(ctx, server.SettingsInput(concurrency=6))
    assert patched == {
        "model": "gpt-6.3-astra",
        "effort": "persistent",
        "service_tier": "fast",
        "default_sandbox": "workspace-write",
        "default_ephemeral": True,
        "review_ephemeral": False,
        "concurrency": 6,
        "default_timeout_sec": 300,
        "effective_model": "gpt-6.3-astra",
        "effective_effort": "persistent",
        "effective_service_tier": "fast",
    }

    # Empty patch leaves everything unchanged.
    assert await server.codex_settings(ctx, server.SettingsInput()) == patched

    # Explicit null clears model and service_tier without clearing non-nullable fields.
    cleared = await server.codex_settings(
        ctx, server.SettingsInput.model_validate({"model": None, "service_tier": None}),
    )
    assert cleared == {
        "model": None,
        "effort": "persistent",
        "service_tier": None,
        "default_sandbox": "workspace-write",
        "default_ephemeral": True,
        "review_ephemeral": False,
        "concurrency": 6,
        "default_timeout_sec": 300,
        "effective_model": None,
        "effective_effort": "persistent",
        "effective_service_tier": None,
    }

    # Explicit null on non-nullable fields is rejected.
    with pytest.raises(ToolError, match="concurrency"):
        await server.codex_settings(ctx, server.SettingsInput.model_validate({"concurrency": None}))
    with pytest.raises(ToolError, match="default_timeout_sec"):
        await server.codex_settings(ctx, server.SettingsInput.model_validate({"default_timeout_sec": None}))
    with pytest.raises(ToolError, match="default_sandbox"):
        await server.codex_settings(ctx, server.SettingsInput.model_validate({"default_sandbox": None}))
    with pytest.raises(ToolError, match="default_ephemeral"):
        await server.codex_settings(ctx, server.SettingsInput.model_validate({"default_ephemeral": None}))
    with pytest.raises(ToolError, match="review_ephemeral"):
        await server.codex_settings(ctx, server.SettingsInput.model_validate({"review_ephemeral": None}))


async def test_codex_result_and_codex_diff_filtering_and_bounds(isolated_manager, tmp_path):
    mgr, gates = isolated_manager
    ctx = make_ctx("chat-diff")
    summary = await server.codex_run(ctx, prompt="wait", cwd=str(tmp_path), sandbox="workspace-write")
    job = mgr.get_job("chat-diff", summary["id"])
    await asyncio.sleep(0)

    large_diff = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1,2 @@\n line\n+added\n"
        + ("+x" * 2000 + "\n") * 40
        + "diff --git a/b.py b/b.py\n--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n-old\n+new\n"
    )
    job.changed("a.py", "update")
    job.changed("b.py", "update")
    job.set_turn_diff(large_diff)
    job.record_command("c1", command="pytest -q", status="completed", exit_code=0, duration_ms=1200, actions=["unknown"])
    gates[job.id].set()
    await mgr.result("chat-diff", job.id, 1)

    default_res = await server.codex_result(ctx, job.id)
    assert "events" not in default_res
    assert "events_omitted" not in default_res
    assert "diff" not in default_res
    assert "commands" not in default_res
    assert default_res["has_diff"] is True
    assert default_res["diff_bytes"] > RESULT_DIFF_BYTES
    assert default_res["has_shell_commands"] is True
    assert default_res["command_count"] == 1

    full_res = await server.codex_result(ctx, job.id, include_diff=True, include_commands=True, include_events=True)
    assert full_res["diff_truncated"] is True
    assert len(full_res["diff"].encode("utf-8")) <= RESULT_DIFF_BYTES
    assert full_res["commands"] == [{
        "command": "pytest -q",
        "status": "completed",
        "exit_code": 0,
        "duration_ms": 1200,
        "actions": ["unknown"],
    }]
    assert full_res["commands_omitted"] == 0
    assert full_res["events"]

    # App-only codex_diff pagination + path filtering + chat isolation.
    first_chunk = await server.codex_diff(ctx, job.id, offset=0, limit=100)
    assert first_chunk.is_error is False
    data1 = first_chunk.structured_content
    assert len(data1["diff"]) == 100
    assert data1["next_offset"] == 100

    b_only = await server.codex_diff(ctx, job.id, path="b.py")
    assert "+new" in b_only.structured_content["diff"]
    assert "a.py" not in b_only.structured_content["diff"]

    foreign = await server.codex_diff(make_ctx("chat-B"), job.id)
    assert foreign.is_error is True


EXPECTED_MISSING_MESSAGE = "Open Codex Worker in an Antigravity App conversation."
EXPECTED_WAITING = {"concurrency": 2, "jobs": [], "waiting_for_conversation": True}


def _parse_payload(result):
    data = result.structured_content
    if data is None:
        data = json.loads(result.content[0].text)
    return data.get("result", data)


def _assert_missing_conversation(result):
    assert result.is_error is True
    assert result.structured_content == {"code": "missing_conversation_id"}
    assert result.content and result.content[0].text == EXPECTED_MISSING_MESSAGE


async def test_stdio_missing_conversation_and_unmasked_tool_errors(tmp_path):
    async with stdio_client(_stdio_params(tmp_path)) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()

        for meta in (None, {}, {"antigravity.google/conversation_id": "   "}):
            monitor = await session.call_tool("codex_monitor", {}, meta=meta)
            assert monitor.is_error is False
            assert monitor.content and monitor.content[0].text
            assert _parse_payload(monitor) == EXPECTED_WAITING

            listed = await session.call_tool("codex_list", {}, meta=meta)
            assert listed.is_error is False
            assert _parse_payload(listed) == EXPECTED_WAITING

        _assert_missing_conversation(await session.call_tool("codex_settings", {}))
        _assert_missing_conversation(await session.call_tool("codex_models", {"refresh": False}))
        _assert_missing_conversation(await session.call_tool("codex_result", {"job_id": "missing"}))
        _assert_missing_conversation(await session.call_tool("codex_cancel", {"job_id": "missing"}))
        _assert_missing_conversation(await session.call_tool("codex_steer", {"job_id": "missing", "instruction": "continue"}))
        _assert_missing_conversation(await session.call_tool("codex_history", {"job_id": "missing"}))
        _assert_missing_conversation(await session.call_tool("codex_diff", {"job_id": "missing"}))
        _assert_missing_conversation(await session.call_tool("codex_delete_jobs", {"job_id": "missing"}))
        _assert_missing_conversation(await session.call_tool("codex_cleanup", {"target": "cache"}))
        _assert_missing_conversation(await session.call_tool("codex_run", {"prompt": "hello", "cwd": str(tmp_path)}))
        _assert_missing_conversation(await session.call_tool("codex_review", {"cwd": str(tmp_path)}))

        chat_meta = {"antigravity.google/conversation_id": "chat-1"}
        bound_monitor = await session.call_tool("codex_monitor", {}, meta=chat_meta)
        assert bound_monitor.is_error is False
        assert "concurrency 2" in bound_monitor.content[0].text
        assert _parse_payload(bound_monitor) == {"concurrency": 2, "jobs": []}

        bound_list = await session.call_tool("codex_list", {}, meta=chat_meta)
        assert bound_list.is_error is False
        assert _parse_payload(bound_list) == {"concurrency": 2, "jobs": []}

        error_cases = [
            ("codex_result", {}, "Specify exactly one of job_id or job_ids"),
            ("codex_cancel", {}, "Specify exactly one of job_id or job_ids"),
            ("codex_review", {"cwd": str(tmp_path), "target_type": "base_branch"}, "branch"),
            (
                "codex_run",
                {
                    "prompt": "hello",
                    "cwd": str(tmp_path),
                    "thread_id": "11111111-1111-4111-8111-111111111111",
                    "fork_thread_id": "22222222-2222-4222-8222-222222222222",
                },
                "Cannot specify both thread_id and fork_thread_id",
            ),
            ("codex_steer", {"job_id": "missing", "instruction": "continue"}, "job not found"),
            ("codex_settings", {"settings": {"concurrency": None}}, "concurrency"),
        ]
        for tool_name, args, expected_substring in error_cases:
            res = await session.call_tool(tool_name, args, meta=chat_meta)
            assert res.is_error is True, (tool_name, res)
            assert res.structured_content is None, (tool_name, res)
            assert res.content and expected_substring in res.content[0].text, (tool_name, res.content)


async def test_codex_run_wait_sec_and_codex_result_single_or_batch(isolated_manager, tmp_path):
    _, gates = isolated_manager
    ctx = make_ctx("chat-batch")

    synced = await server.codex_run(ctx, prompt="fast", cwd=str(tmp_path), wait_sec=2)
    assert synced["status"] == "completed"
    assert synced["output"] == "ran:None"

    j1 = await server.codex_run(ctx, prompt="wait", cwd=str(tmp_path))
    j2 = await server.codex_run(ctx, prompt="wait", cwd=str(tmp_path))
    await asyncio.sleep(0)

    with pytest.raises(ToolError, match="exactly one"):
        await server.codex_result(ctx)
    with pytest.raises(ToolError, match="exactly one"):
        await server.codex_result(ctx, job_id=j1["id"], job_ids=[j2["id"]])

    task = asyncio.create_task(server.codex_result(ctx, job_ids=[j1["id"], j2["id"]], wait_sec=5))
    await asyncio.sleep(0.02)
    gates[j2["id"]].set()
    batch = await task
    assert batch["timed_out"] is False
    assert [item["id"] for item in batch["ready"]] == [j2["id"]]
    assert [item["id"] for item in batch["pending"]] == [j1["id"]]

    gates[j1["id"]].set()
    await server.codex_result(ctx, job_id=j1["id"], wait_sec=2)


async def test_stdio_persistence_across_server_restart(tmp_path):
    chat_meta = {"antigravity.google/conversation_id": "chat-persist"}
    params = _stdio_params(tmp_path)
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        updated = await session.call_tool(
            "codex_settings",
            {
                "settings": {
                    "model": "gpt-6.3-astra",
                    "effort": "persistent",
                    "service_tier": "flex",
                    "default_sandbox": "workspace-write",
                    "default_ephemeral": True,
                    "review_ephemeral": False,
                    "concurrency": 3,
                    "default_timeout_sec": 300,
                }
            },
            meta=chat_meta,
        )
        assert not updated.is_error

    # Simulate an ungraceful worker stop leaving an in-flight job row in state.db.
    thread_uuid = "12345678-1234-1234-1234-123456789abc"
    with sqlite3.connect(tmp_path / "state.db") as conn:
        conn.execute(
            """
            INSERT INTO job_index (
                id, chat, title, status, model, effort, cwd, sandbox, timeout_sec,
                thread_id, turn_id, created_at, started_at, ended_at, last_event_at,
                activity, error, token_usage_json, files_json, has_shell_commands,
                command_count, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "inflight-1", "chat-persist", "Interrupted Job", "running", "gpt-6.3-astra", "persistent",
                str(tmp_path), "workspace-write", 300.0, thread_uuid, "turn-9",
                100.0, 101.0, None, 102.0, "正在执行命令", None, None, "[]", 0, 0, 102.0,
            ),
        )

    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        settings = await session.call_tool("codex_settings", {}, meta=chat_meta)
        assert _parse_payload(settings) == {
            "model": "gpt-6.3-astra",
            "effort": "persistent",
            "service_tier": "flex",
            "default_sandbox": "workspace-write",
            "default_ephemeral": True,
            "review_ephemeral": False,
            "concurrency": 3,
            "default_timeout_sec": 300,
            "effective_model": "gpt-6.3-astra",
            "effective_effort": "persistent",
            "effective_service_tier": "flex",
        }
        listed = await session.call_tool("codex_list", {}, meta=chat_meta)
        data = _parse_payload(listed)
        assert data["concurrency"] == 3
        assert len(data["jobs"]) == 1
        job = data["jobs"][0]
        assert job["id"] == "inflight-1"
        assert job["status"] == "interrupted"
        assert job["restored"] is True
        assert job["thread_id"] == thread_uuid


async def test_codex_run_p3_params_and_codex_review_tool(isolated_manager, tmp_path):
    ctx = make_ctx("chat-p3")
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    src_tid = "11111111-1111-4111-8111-111111111111"
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "additionalProperties": False}
    forked = await server.codex_run(
        ctx,
        prompt="check",
        cwd=str(tmp_path),
        fork_thread_id=src_tid,
        ephemeral=True,
        output_schema=schema,
        images=[str(img)],
        wait_sec=2,
    )
    assert forked["status"] == "completed"
    assert forked["ephemeral"] is True
    assert forked["forked_from_thread_id"] == src_tid
    assert forked["image_count"] == 1
    assert forked["job_kind"] == "turn"

    reviewed = await server.codex_review(
        ctx,
        cwd=str(tmp_path),
        target_type="base_branch",
        branch="main",
        wait_sec=2,
    )
    assert reviewed["status"] == "completed"
    assert reviewed["job_kind"] == "review"
    assert reviewed["ephemeral"] is True
    assert reviewed["sandbox"] == "read-only"


async def test_codex_settings_effective_defaults_and_codex_monitor_result(isolated_manager, tmp_path):
    (tmp_path / "config.toml").write_text(
        'model = "gpt-6.1-terra"\nmodel_reasoning_effort = "medium"\nservice_tier = "fast"\n',
        encoding="utf-8",
    )

    ctx = make_ctx("chat-effective")
    current = await server.codex_settings(ctx)
    assert current == {
        "model": None,
        "effort": None,
        "service_tier": None,
        "default_sandbox": "read-only",
        "default_ephemeral": False,
        "review_ephemeral": True,
        "concurrency": 2,
        "default_timeout_sec": MAX_TIMEOUT_SEC,
        "effective_model": "gpt-6.1-terra",
        "effective_effort": "medium",
        "effective_service_tier": "fast",
    }

    overridden = await server.codex_settings(
        ctx,
        server.SettingsInput(
            effort="high",
            service_tier="flex",
            default_sandbox="workspace-write",
            default_ephemeral=True,
            review_ephemeral=False,
        ),
    )
    assert overridden["effective_model"] == "gpt-6.1-terra"
    assert overridden["effective_effort"] == "high"
    assert overridden["effective_service_tier"] == "flex"

    run_job = await server.codex_run(ctx, prompt="fast", cwd=str(tmp_path), wait_sec=2)
    assert run_job["sandbox"] == "workspace-write"
    assert run_job["ephemeral"] is True
    assert run_job["service_tier"] == "flex"

    rev_job = await server.codex_review(ctx, cwd=str(tmp_path), wait_sec=2)
    assert rev_job["sandbox"] == "read-only"
    assert rev_job["ephemeral"] is False
    assert rev_job["service_tier"] == "flex"

    monitor_res = await server.codex_monitor(ctx)
    assert monitor_res.is_error is False
    assert "2 job(s), 0 active, concurrency 2" in monitor_res.content[0].text
    assert monitor_res.structured_content["concurrency"] == 2
    assert len(monitor_res.structured_content["jobs"]) == 2


async def test_list_result_events_and_batch_cancel_tools(isolated_manager, tmp_path):
    mgr, _ = isolated_manager
    ctx = make_ctx("chat-41-43")

    done = await server.codex_run(ctx, prompt="fast", cwd=str(tmp_path), wait_sec=1)
    assert done["status"] == "completed"

    w1 = await server.codex_run(ctx, prompt="wait", cwd=str(tmp_path))
    w2 = await server.codex_run(ctx, prompt="wait", cwd=str(tmp_path))
    await asyncio.sleep(0)

    job1 = mgr.get_job("chat-41-43", w1["id"])
    first_events = await server.codex_result(ctx, job_id=w1["id"], include_events=True)
    cursor = first_events["next_event_index"]
    job1.note("step-a")
    job1.note("step-b")
    inc = await server.codex_result(ctx, job_id=w1["id"], since_event_index=cursor)
    assert [ev["text"] for ev in inc["events"]] == ["step-a", "step-b"]
    assert inc["events_truncated_before_cursor"] is False
    tail = await server.codex_result(ctx, job_id=w1["id"], tail_events=1)
    assert [ev["text"] for ev in tail["events"]] == ["step-b"]

    filtered = await server.codex_list(ctx, statuses=["running"], order="desc", offset=0, limit=1)
    assert [item["id"] for item in filtered["jobs"]] == [w2["id"]]
    assert filtered["total_jobs"] == 3
    assert filtered["matched_jobs"] == 2
    assert filtered["has_more"] is True

    with pytest.raises(ToolError, match="exactly one"):
        await server.codex_cancel(ctx)
    with pytest.raises(ToolError, match="exactly one"):
        await server.codex_cancel(ctx, job_id=w1["id"], job_ids=[w2["id"]])

    single_cancel = await server.codex_cancel(ctx, job_id=w1["id"])
    assert single_cancel["id"] == w1["id"]
    assert single_cancel["status"] == "cancelled"

    batch_cancel = await server.codex_cancel(ctx, job_ids=[done["id"], w2["id"]])
    assert [item["id"] for item in batch_cancel["cancelled"]] == [w2["id"]]
    assert [item["id"] for item in batch_cancel["already_terminal"]] == [done["id"]]


async def test_codex_delete_jobs_and_codex_cleanup_tools(monkeypatch, tmp_path):
    from importlib.metadata import version
    from codex_worker import history
    from codex_worker.store import StateStore

    data_dir = tmp_path / "plugin_data"
    data_dir.mkdir()
    monkeypatch.setenv("PLUGIN_DATA", str(data_dir))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))

    gates = {}

    async def runner(job):
        job.status = "running"
        if job.prompt == "wait":
            gates[job.id] = asyncio.Event()
            await gates[job.id].wait()

    store = StateStore(data_dir / "state.db")
    mgr = Manager(runner, store=store)
    monkeypatch.setattr(server, "manager", mgr)

    ctx_a = make_ctx("chat-A")
    ctx_b = make_ctx("chat-B")
    try:
        # Prepare stale cache artifacts alongside protected entries.
        curr_runtime = f"runtime-{version('openai-codex')}-{sys.platform}"
        for d in ("venv", curr_runtime, "runtime-0.0.1-old", "install-leftover", "check"):
            (data_dir / d).mkdir()
            (data_dir / d / "marker").write_text("x", encoding="utf-8")
        (data_dir / "state.lock").write_text("", encoding="utf-8")
        (data_dir / "state.db.corrupt-123").write_text("bad", encoding="utf-8")

        server.catalog._models = [{"model": "gpt-test"}]
        server.catalog._loaded = True
        history._cursors["k" * 32] = (("chat-A", "j1", None, None), history._Body("abc", 0), 10)
        history._cursor_bytes = 10

        await server.codex_settings(ctx_a, server.SettingsInput(concurrency=3))
        await server.codex_settings(ctx_b, server.SettingsInput(concurrency=4))

        a1 = await server.codex_run(ctx_a, prompt="done1", cwd=str(tmp_path), wait_sec=1)
        a2 = await server.codex_run(ctx_a, prompt="done2", cwd=str(tmp_path), wait_sec=1)
        b1 = await server.codex_run(ctx_b, prompt="done3", cwd=str(tmp_path), wait_sec=1)
        active = await server.codex_run(ctx_a, prompt="wait", cwd=str(tmp_path))
        await asyncio.sleep(0)

        # Validation: mutually exclusive arguments.
        assert (await server.codex_delete_jobs(ctx_a)).is_error is True
        assert (await server.codex_delete_jobs(ctx_a, job_id=a1["id"], clear_finished=True)).is_error is True
        assert (await server.codex_delete_jobs(ctx_a, job_id=active["id"])).is_error is True

        # Single delete + idempotency.
        del_one = await server.codex_delete_jobs(ctx_a, job_id=a1["id"])
        assert del_one.is_error is False
        assert del_one.structured_content["deleted_count"] == 1
        del_again = await server.codex_delete_jobs(ctx_a, job_id=a1["id"])
        assert del_again.is_error is False
        assert del_again.structured_content["already_absent"] is True

        # Cache cleanup preserves protected directories, jobs, and chat settings.
        cache_res = await server.codex_cleanup(ctx_a, target="cache")
        assert cache_res.is_error is False
        assert cache_res.structured_content["removed_files"] == 4
        assert cache_res.structured_content["cleared_cursors"] == 1
        assert cache_res.structured_content["cleared_models"] == 1
        assert (data_dir / "venv" / "marker").is_file()
        assert (data_dir / curr_runtime / "marker").is_file()
        assert (data_dir / "state.lock").is_file()
        assert (data_dir / "state.db").is_file()
        assert not (data_dir / "runtime-0.0.1-old").exists()
        assert not (data_dir / "install-leftover").exists()
        assert not (data_dir / "check").exists()
        assert not (data_dir / "state.db.corrupt-123").exists()
        assert len(mgr.list("chat-A")["jobs"]) == 2
        assert len(mgr.list("chat-B")["jobs"]) == 1

        # Clear finished in chat-A only.
        clear_a = await server.codex_delete_jobs(ctx_a, clear_finished=True)
        assert clear_a.is_error is False
        assert clear_a.structured_content["deleted_ids"] == [a2["id"]]
        assert [j["id"] for j in mgr.list("chat-A")["jobs"]] == [active["id"]]
        assert [j["id"] for j in mgr.list("chat-B")["jobs"]] == [b1["id"]]

        # Cross-chat history cleanup removes chat-B finished job while keeping active & settings.
        hist_res = await server.codex_cleanup(ctx_a, target="history")
        assert hist_res.is_error is False
        assert hist_res.structured_content["deleted_count"] == 1
        assert hist_res.structured_content["remaining_active_jobs"] == 1
        assert [j["id"] for j in mgr.list("chat-A")["jobs"]] == [active["id"]]
        assert mgr.list("chat-B")["jobs"] == []
        assert mgr.settings("chat-A")["concurrency"] == 3
        assert mgr.settings("chat-B")["concurrency"] == 4

        gates[active["id"]].set()
        await server.codex_result(ctx_a, job_id=active["id"], wait_sec=1)
    finally:
        server.catalog.clear_cache()
        history.clear_cursors()
        await mgr.shutdown()
