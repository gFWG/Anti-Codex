"""Antigravity's stdio MCP tools and conversation-scoped monitor resource."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from importlib.resources import files
from typing import Annotated, Any, Literal

import anyio
from mcp.server import MCPServer
from mcp.server.apps import Apps
from mcp.server.mcpserver.context import Context
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field
from pydantic.json_schema import SkipJsonSchema

from .backend import run_job
from .catalog import ModelCatalog
from .history import HistoryCursorExpired, read_history
from .jobs import (
    DEFAULT_SETTINGS,
    MAX_CHAT_JOBS,
    MAX_CONCURRENCY,
    MAX_IMAGES,
    MAX_JOBS,
    MAX_TIMEOUT_SEC,
    MAX_WAIT_SEC,
    Manager,
)
from .store import StateStore


manager = Manager(run_job)
catalog = ModelCatalog()
EffortStr = Annotated[str, Field(min_length=1, max_length=100)]

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
REVIEW_READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=False, openWorldHint=False)
IDEMPOTENT_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)
NON_IDEMPOTENT_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
EXEC_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)


def _drop_default(schema: dict) -> None:
    schema.pop("default", None)


class SettingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: Annotated[str, Field(min_length=1, max_length=200)] | None = Field(
        default=None,
        description="Default model ID for new threads. Omit to keep current; pass null to follow Codex config.",
        json_schema_extra=_drop_default,
    )
    effort: EffortStr | None = Field(
        default=None,
        description="Default reasoning effort for new threads (for example from codex_models). Omit to keep current; pass null to follow Codex config.",
        json_schema_extra=_drop_default,
    )
    concurrency: Annotated[int, Field(ge=1, le=MAX_CONCURRENCY, strict=True)] | SkipJsonSchema[None] = Field(
        default=None,
        description="Max concurrent jobs in this chat (1-8). Omit to keep current.",
        json_schema_extra=_drop_default,
    )
    default_timeout_sec: Annotated[int, Field(ge=1, le=MAX_TIMEOUT_SEC, strict=True)] | SkipJsonSchema[None] = Field(
        default=None,
        description="Default hard timeout in seconds for new jobs (1-86400). Omit to keep current.",
        json_schema_extra=_drop_default,
    )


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
    return {"concurrency": DEFAULT_SETTINGS.concurrency, "jobs": [], "waiting_for_conversation": True}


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
    store = StateStore.open_default()
    if store is not None:
        manager.attach_store(store)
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


@apps.tool(
    resource_uri=uri,
    meta={"com.google.antigravity/ui": {"entrypoints": [{"type": "aux_pane", "title": "Codex Worker"}]}},
    annotations=READ_ONLY,
)
async def codex_monitor(ctx: Context) -> dict:
    """Open the task monitor for this Antigravity conversation."""
    chat = optional_chat_id(ctx)
    if chat is None:
        return waiting_queue_state()
    return manager.list(chat)


@apps.tool(resource_uri=uri, visibility=["app"], annotations=READ_ONLY)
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


@apps.tool(resource_uri=uri, visibility=["app"], annotations=READ_ONLY)
async def codex_diff(
    ctx: Context,
    job_id: str,
    path: Annotated[str, Field(min_length=1, max_length=1024)] | None = None,
    offset: Annotated[int, Field(ge=0)] = 0,
    limit: Annotated[int, Field(ge=1, le=262144)] = 65536,
) -> CallToolResult:
    """Read a chunk of a job's recorded unified diff for the monitor panel."""
    try:
        job = manager.get_job(chat_id(ctx).strip(), job_id)
    except MissingConversationIdError:
        return missing_conversation_result()
    except ValueError as exc:
        return CallToolResult(content=[TextContent(type="text", text=str(exc))], is_error=True)
    full_diff, source_truncated, _ = job.get_diff(path=path)
    chunk = full_diff[offset : offset + limit]
    end = offset + len(chunk)
    next_offset = end if end < len(full_diff) else None
    summary = f"Loaded diff chunk ({len(chunk)} chars)." if full_diff else "No recorded diff for this job."
    return CallToolResult(
        content=[TextContent(type="text", text=summary)],
        structured_content={
            "diff": chunk,
            "offset": offset,
            "next_offset": next_offset,
            "total_chars": len(full_diff),
            "source_truncated": source_truncated,
            "path": path,
        },
    )


mcp = MCPServer("Codex Worker", lifespan=lifespan, extensions=[apps])


@mcp.tool(annotations=EXEC_WRITE)
async def codex_run(
    ctx: Context,
    prompt: Annotated[str, Field(min_length=1, max_length=100000)],
    cwd: Annotated[str, Field(description="Existing absolute working directory on this computer.")],
    title: str | None = None,
    model: str | None = None,
    effort: EffortStr | None = None,
    sandbox: Literal["read-only", "workspace-write"] = "read-only",
    timeout_sec: Annotated[int, Field(ge=1, le=MAX_TIMEOUT_SEC)] | None = None,
    thread_id: str | None = None,
    fork_thread_id: str | None = None,
    ephemeral: bool = False,
    output_schema: Annotated[
        dict[str, Any] | None,
        Field(description="Optional JSON Schema object constraining the final assistant output for this turn."),
    ] = None,
    images: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=4096)]],
        Field(min_length=1, max_length=MAX_IMAGES, description="Optional absolute local image file paths (up to 8)."),
    ] | None = None,
    wait_sec: Annotated[float, Field(ge=0, le=MAX_WAIT_SEC)] = 0,
) -> dict:
    """Queue a Codex task and return its Job ID immediately when wait_sec is 0.
    Opt into workspace-write for edits. New tasks use this chat's model and effort defaults
    when applicable. Pass thread_id to continue a session, or fork_thread_id to branch from
    an existing session. Set ephemeral=true for throwaway tasks that should not persist.
    Optionally pass output_schema (JSON Schema) and local image paths. Pass wait_sec
    (up to 120s) to wait synchronously without cancelling on timeout.
    """
    chat = optional_chat_id(ctx)
    if chat is None:
        return missing_conversation_result()
    return await manager.submit_and_wait(
        chat, prompt=prompt, cwd=cwd, title=title, model=model,
        effort=effort, sandbox=sandbox, timeout_sec=timeout_sec,
        thread_id=thread_id, fork_thread_id=fork_thread_id,
        ephemeral=ephemeral, output_schema=output_schema,
        images=images, wait_sec=wait_sec,
    )


@mcp.tool(annotations=REVIEW_READ_ONLY)
async def codex_review(
    ctx: Context,
    cwd: Annotated[str, Field(description="Existing absolute working directory on this computer.")],
    target_type: Literal["uncommitted_changes", "base_branch", "commit", "custom"] = "uncommitted_changes",
    branch: Annotated[str, Field(min_length=1, max_length=256)] | None = None,
    sha: Annotated[str, Field(min_length=1, max_length=128)] | None = None,
    commit_title: Annotated[str, Field(min_length=1, max_length=200)] | None = None,
    instructions: Annotated[str, Field(min_length=1, max_length=100000)] | None = None,
    title: str | None = None,
    model: str | None = None,
    effort: EffortStr | None = None,
    thread_id: str | None = None,
    ephemeral: bool | None = None,
    timeout_sec: Annotated[int, Field(ge=1, le=MAX_TIMEOUT_SEC)] | None = None,
    wait_sec: Annotated[float, Field(ge=0, le=MAX_WAIT_SEC)] = 0,
) -> dict:
    """Queue a native read-only Codex code review (review/start) for uncommitted changes,
    a base branch diff, a specific commit, or custom review instructions.
    Defaults to an ephemeral thread when thread_id is omitted so throwaway reviews do not
    persist; pass ephemeral=false to keep the review thread for follow-up or forking.
    """
    chat = optional_chat_id(ctx)
    if chat is None:
        return missing_conversation_result()
    return await manager.submit_review_and_wait(
        chat,
        cwd=cwd,
        target_type=target_type,
        branch=branch,
        sha=sha,
        commit_title=commit_title,
        instructions=instructions,
        title=title,
        model=model,
        effort=effort,
        thread_id=thread_id,
        ephemeral=ephemeral,
        timeout_sec=timeout_sec,
        wait_sec=wait_sec,
    )


@mcp.tool(annotations=READ_ONLY)
async def codex_list(ctx: Context) -> dict:
    """List compact job summaries and current concurrency for this conversation."""
    chat = optional_chat_id(ctx)
    if chat is None:
        return waiting_queue_state()
    return manager.list(chat)


@mcp.tool(annotations=IDEMPOTENT_WRITE)
async def codex_settings(ctx: Context, settings: SettingsInput | None = None) -> dict:
    """Read or partially update this chat's defaults. Omitted fields keep current values; null model or effort delegates to Codex."""
    chat = optional_chat_id(ctx)
    if chat is None:
        return missing_conversation_result()
    if settings is None:
        return manager.settings(chat)
    updates = {}
    fields = settings.model_fields_set
    if "model" in fields:
        updates["model"] = settings.model
    if "effort" in fields:
        updates["effort"] = settings.effort
    if "concurrency" in fields:
        if settings.concurrency is None:
            raise ValueError(f"concurrency must be an integer from 1 to {MAX_CONCURRENCY}")
        updates["concurrency"] = settings.concurrency
    if "default_timeout_sec" in fields:
        if settings.default_timeout_sec is None:
            raise ValueError(f"default_timeout_sec must be an integer from 1 to {MAX_TIMEOUT_SEC}")
        updates["default_timeout_sec"] = settings.default_timeout_sec
    return manager.configure(chat, **updates)


@mcp.tool(annotations=READ_ONLY)
async def codex_models(ctx: Context, refresh: bool = True) -> dict:
    """Fetch the visible Codex model catalog, or read the cached catalog with refresh=false."""
    if optional_chat_id(ctx) is None:
        return missing_conversation_result()
    return await catalog.get(refresh=refresh)


@mcp.tool(annotations=READ_ONLY)
async def codex_result(
    ctx: Context,
    job_id: Annotated[str, Field(min_length=1, max_length=64)] | None = None,
    job_ids: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=64)]],
        Field(min_length=1, max_length=MAX_CHAT_JOBS),
    ] | None = None,
    wait_sec: Annotated[float, Field(ge=0, le=MAX_WAIT_SEC)] = 0,
    include_events: bool = False,
    include_diff: bool = False,
    include_commands: bool = False,
) -> dict:
    """Wait for and read job output, error, changed files, and live/final token usage.
    Pass exactly one of job_id (single job detail) or job_ids (wait until any watched job
    finishes, returning ready details and pending summaries). wait_sec supports up to 120s.
    include_diff and include_commands apply to single job_id queries only."""
    chat = optional_chat_id(ctx)
    if chat is None:
        return missing_conversation_result()
    if (job_id is None) == (job_ids is None):
        raise ValueError("Specify exactly one of job_id or job_ids")
    if job_ids is not None:
        return await manager.result_many(
            chat,
            job_ids,
            wait_sec,
            include_events=include_events,
            include_diff=include_diff,
            include_commands=include_commands,
        )
    return await manager.result(
        chat,
        job_id,
        wait_sec,
        include_events=include_events,
        include_diff=include_diff,
        include_commands=include_commands,
    )


@mcp.tool(annotations=IDEMPOTENT_WRITE)
async def codex_cancel(ctx: Context, job_id: str) -> dict:
    """Remove a queued job or interrupt a running job in this conversation."""
    chat = optional_chat_id(ctx)
    if chat is None:
        return missing_conversation_result()
    return await manager.cancel(chat, job_id)


@mcp.tool(annotations=NON_IDEMPOTENT_WRITE)
async def codex_steer(ctx: Context, job_id: str, instruction: str) -> dict:
    """Send an additional instruction to a running Codex turn."""
    chat = optional_chat_id(ctx)
    if chat is None:
        return missing_conversation_result()
    return await manager.steer(chat, job_id, instruction)


if __name__ == "__main__":
    mcp.run(transport="stdio")
