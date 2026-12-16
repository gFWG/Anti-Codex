"""Antigravity's stdio MCP tools and conversation-scoped monitor resource."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from importlib.resources import files
from typing import Annotated, Literal

import anyio
from mcp.server import MCPServer
from mcp.server.apps import Apps
from mcp.server.mcpserver.context import Context
from mcp.types import CallToolResult, TextContent
from openai_codex.generated.v2_all import ReasoningEffort
from pydantic import BaseModel, ConfigDict, Field

from .backend import run_job
from .catalog import ModelCatalog
from .history import HistoryCursorExpired, read_history
from .jobs import DEFAULT_SETTINGS, MAX_CONCURRENCY, MAX_JOBS, MAX_TIMEOUT_SEC, Manager


manager = Manager(run_job)
catalog = ModelCatalog()


class SettingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: Annotated[str, Field(min_length=1, max_length=200)] | None
    effort: ReasoningEffort | None
    concurrency: Annotated[int, Field(ge=1, le=MAX_CONCURRENCY, strict=True)]
    default_timeout_sec: Annotated[int, Field(ge=1, le=MAX_TIMEOUT_SEC, strict=True)] | None = None


MISSING_CONVERSATION_CODE = "missing_conversation_id"
MISSING_CONVERSATION_MESSAGE = "Open Codex Worker in an Antigravity App conversation."


class MissingConversationIdError(ValueError):
    """Raised when a tool call lacks antigravity.google/conversation_id."""


def optional_chat_id(ctx: Context) -> str | None:
    meta = ctx.request_context.meta
    if hasattr(meta, "model_dump"):
        meta = meta.model_dump(by_alias=True, exclude_none=True)
    value = (meta or {}).get("antigravity.google/conversation_id")
    if not isinstance(value, str) or not value.strip():
        return None
    return value


def chat_id(ctx: Context) -> str:
    value = optional_chat_id(ctx)
    if value is None:
        raise MissingConversationIdError(MISSING_CONVERSATION_MESSAGE)
    return value


def waiting_queue_state() -> dict:
    return {"limit": DEFAULT_SETTINGS.limit, "jobs": [], "waiting_for_conversation": True}


def missing_conversation_result() -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=MISSING_CONVERSATION_MESSAGE)],
        is_error=True,
        structured_content={"code": MISSING_CONVERSATION_CODE},
    )


@asynccontextmanager
async def lifespan(_server):
    # Stream, probe and steer can each block an SDK executor thread per job.
    # Threads start on demand. Keep spare capacity to interrupt and close.
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=3 * MAX_JOBS + 8))
    try:
        yield {}
    finally:
        with anyio.CancelScope(shield=True):
            await asyncio.gather(catalog.shutdown(), manager.shutdown())


apps = Apps()
uri = "ui://codex-worker/monitor.html"
resources = files("codex_worker")
html = resources.joinpath("panel.html").read_text(encoding="utf-8")
bundle = resources.joinpath("panel.bundle.js").read_text(encoding="utf-8").replace("</script", "<\\/script")
apps.add_html_resource(uri, html.replace("<!--bundle-->", f"<script>{bundle}</script>"))


@apps.tool(resource_uri=uri, meta={"com.google.antigravity/ui": {
    "entrypoints": [{"type": "aux_pane", "title": "Codex Worker"}],
}})
async def codex_monitor(ctx: Context) -> dict:
    """Open the task monitor for this Antigravity conversation."""
    chat = optional_chat_id(ctx)
    if chat is None:
        return waiting_queue_state()
    return manager.list(chat)


@apps.tool(resource_uri=uri, visibility=["app"])
async def codex_history(ctx: Context, job_id: str, cursor: Annotated[str, Field(max_length=4096)] | None = None) -> CallToolResult:
    """Read a page of this job's conversation up to its turn, or continue a long message."""
    try:
        chat = chat_id(ctx).strip()
        data = await read_history(chat, manager.get_job(chat, job_id), cursor)
    except MissingConversationIdError:
        return missing_conversation_result()
    except HistoryCursorExpired as exc:
        return CallToolResult(
            content=[TextContent(type="text", text=str(exc))], is_error=True,
            structured_content={"code": "history_cursor_expired"},
        )
    except ValueError as exc:
        return CallToolResult(content=[TextContent(type="text", text=str(exc))], is_error=True)
    if "turns" in data:
        summary = f"Conversation history: {len(data['turns'])} turn(s) on this page."
    else:
        summary = "Loaded a continuation of the conversation message."
    if data.get("notice"):
        summary += " " + data["notice"]
    return CallToolResult(content=[TextContent(type="text", text=summary)], structured_content=data)


mcp = MCPServer("Codex Worker", lifespan=lifespan, extensions=[apps])


@mcp.tool()
async def codex_run(
    ctx: Context,
    prompt: Annotated[str, Field(min_length=1, max_length=100000)],
    cwd: Annotated[str, Field(description="Existing absolute working directory on this computer.")],
    title: str | None = None,
    model: str | None = None,
    effort: ReasoningEffort | None = None,
    sandbox: Literal["read-only", "workspace-write"] = "read-only",
    timeout_sec: Annotated[int, Field(ge=1, le=MAX_TIMEOUT_SEC)] | None = None,
    thread_id: str | None = None,
) -> dict:
    """Queue a Codex task and return its Job ID immediately. Opt into workspace-write for edits.
    New tasks use this chat's model and effort defaults when applicable. Pass a native
    thread_id to continue a previous session. Timeout is a hard limit from dispatch.
    Omit timeout_sec to use the chat default, initially 24 hours.
    """
    chat = optional_chat_id(ctx)
    if chat is None:
        return missing_conversation_result()
    return manager.submit(
        chat, prompt=prompt, cwd=cwd, title=title, model=model,
        effort=effort.value if effort else None, sandbox=sandbox, timeout_sec=timeout_sec,
        thread_id=thread_id,
    )


@mcp.tool()
async def codex_list(ctx: Context, concurrency: Annotated[int, Field(ge=1, le=MAX_CONCURRENCY, strict=True)] | None = None) -> dict:
    """List compact job summaries. Optionally set this chat's concurrency (default 2)."""
    chat = optional_chat_id(ctx)
    if chat is None:
        if concurrency is None:
            return waiting_queue_state()
        return missing_conversation_result()
    return manager.list(chat, limit=concurrency)


@mcp.tool()
async def codex_settings(ctx: Context, settings: SettingsInput | None = None) -> dict:
    """Read or replace this chat's defaults. Null model and effort delegate to Codex."""
    chat = optional_chat_id(ctx)
    if chat is None:
        return missing_conversation_result()
    if settings is None:
        return manager.settings(chat)
    return manager.configure(chat, model=settings.model, effort=settings.effort.value if settings.effort else None,
                             limit=settings.concurrency, default_timeout_sec=settings.default_timeout_sec)


@mcp.tool()
async def codex_models(ctx: Context, refresh: bool = True) -> dict:
    """Fetch the visible Codex model catalog, or read the cached catalog with refresh=false."""
    if optional_chat_id(ctx) is None:
        return missing_conversation_result()
    return await catalog.get(refresh=refresh)


@mcp.tool()
async def codex_result(ctx: Context, job_id: str,
                       wait_sec: Annotated[float, Field(ge=0, le=60)] = 0,
                       include_events: bool = False) -> dict:
    """Read a job's output, error and changed files. Optionally wait for completion or include recent events."""
    chat = optional_chat_id(ctx)
    if chat is None:
        return missing_conversation_result()
    result = await manager.result(chat, job_id, wait_sec)
    if not include_events:
        result.pop("events", None)
    return result


@mcp.tool()
async def codex_cancel(ctx: Context, job_id: str) -> dict:
    """Remove a queued job or interrupt a running job in this conversation."""
    chat = optional_chat_id(ctx)
    if chat is None:
        return missing_conversation_result()
    return await manager.cancel(chat, job_id)


@mcp.tool()
async def codex_steer(ctx: Context, job_id: str, instruction: str) -> dict:
    """Send an additional instruction to a running Codex turn."""
    chat = optional_chat_id(ctx)
    if chat is None:
        return missing_conversation_result()
    return await manager.steer(chat, job_id, instruction)


if __name__ == "__main__":
    mcp.run(transport="stdio")
