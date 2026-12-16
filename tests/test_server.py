"""Stdio MCP tests for conversation_id handling across all server tools."""
import json
import os
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

EXPECTED_MISSING_MESSAGE = "Open Codex Worker in an Antigravity App conversation."
EXPECTED_WAITING = {"limit": 2, "jobs": [], "waiting_for_conversation": True}


def _parse_payload(result):
    data = result.structured_content
    if data is None:
        data = json.loads(result.content[0].text)
    return data.get("result", data)


def _assert_missing_conversation(result):
    assert result.is_error is True
    assert result.structured_content == {"code": "missing_conversation_id"}
    assert result.content and result.content[0].text == EXPECTED_MISSING_MESSAGE


async def test_tools_handle_missing_or_blank_conversation_id_without_masked_errors(tmp_path):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "codex_worker.server"],
        env={**os.environ, "PLUGIN_DATA": str(tmp_path)},
    )
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()

        for meta in (None, {}, {"antigravity.google/conversation_id": "   "}):
            monitor = await session.call_tool("codex_monitor", {}, meta=meta)
            assert monitor.is_error is False
            assert _parse_payload(monitor) == EXPECTED_WAITING

            listed = await session.call_tool("codex_list", {}, meta=meta)
            assert listed.is_error is False
            assert _parse_payload(listed) == EXPECTED_WAITING

        _assert_missing_conversation(await session.call_tool("codex_list", {"concurrency": 4}))
        _assert_missing_conversation(await session.call_tool("codex_settings", {}))
        _assert_missing_conversation(await session.call_tool("codex_models", {"refresh": False}))
        _assert_missing_conversation(await session.call_tool("codex_result", {"job_id": "missing"}))
        _assert_missing_conversation(await session.call_tool("codex_cancel", {"job_id": "missing"}))
        _assert_missing_conversation(await session.call_tool("codex_steer", {"job_id": "missing", "instruction": "continue"}))
        _assert_missing_conversation(await session.call_tool("codex_history", {"job_id": "missing"}))
        _assert_missing_conversation(await session.call_tool("codex_run", {"prompt": "hello", "cwd": str(tmp_path)}))

        chat_meta = {"antigravity.google/conversation_id": "chat-1"}
        bound_monitor = await session.call_tool("codex_monitor", {}, meta=chat_meta)
        assert bound_monitor.is_error is False
        assert _parse_payload(bound_monitor) == {"limit": 2, "jobs": []}

        bound_list = await session.call_tool("codex_list", {}, meta=chat_meta)
        assert bound_list.is_error is False
        assert _parse_payload(bound_list) == {"limit": 2, "jobs": []}
