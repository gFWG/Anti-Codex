"""Antigravity's stdio MCP tools and conversation-scoped monitor resource."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from functools import wraps
from importlib.resources import files
from typing import Annotated, Any, Literal

import anyio
from mcp.server import MCPServer
from mcp.server.apps import Apps
from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from openai_codex.errors import CodexError
from pydantic import BaseModel, ConfigDict, Field
from pydantic.json_schema import SkipJsonSchema

from . import runtime
from .backend import run_job
from .catalog import ModelCatalog
from .history import HistoryCursorExpired, clear_cursors, read_history
from .jobs import (
    DEFAULT_SETTINGS,
    MAX_CHAT_JOBS,
    MAX_CONCURRENCY,
    MAX_EVENTS,
    MAX_IMAGES,
    MAX_JOBS,
    MAX_TIMEOUT_SEC,
    MAX_WAIT_SEC,
    VALID_STATUSES,
    Manager,
)
from .store import StateStore


manager = Manager(run_job)
catalog = ModelCatalog()
EffortStr = Annotated[str, Field(min_length=1, max_length=100)]
JobStatus = Literal[
    "queued",
    "starting",
    "running",
    "completed",
    "failed",
    "cancelled",
    "timed_out",
    "interrupted",
]

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
REVIEW_READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=False, openWorldHint=False)
IDEMPOTENT_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)
NON_IDEMPOTENT_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
EXEC_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)
DESTRUCTIVE_IDEMPOTENT_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)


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
    service_tier: Literal["fast", "flex"] | None = Field(
        default=None,
        description="Default service tier for new threads ('fast' or 'flex'). Omit to keep current; pass null to follow Codex config.",
        json_schema_extra=_drop_default,
    )
    default_sandbox: Literal["read-only", "workspace-write"] | SkipJsonSchema[None] = Field(
        default=None,
        description="Default sandbox mode for codex_run when sandbox is omitted ('read-only' or 'workspace-write'). Omit to keep current.",
        json_schema_extra=_drop_default,
    )
    default_ephemeral: Annotated[bool, Field(strict=True)] | SkipJsonSchema[None] = Field(
        default=None,
        description="Default ephemeral flag for new codex_run threads when ephemeral is omitted. Omit to keep current.",
        json_schema_extra=_drop_default,
    )
    review_ephemeral: Annotated[bool, Field(strict=True)] | SkipJsonSchema[None] = Field(
        default=None,
        description="Default ephemeral flag for new codex_review threads when thread_id and ephemeral are omitted. Omit to keep current.",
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


def optional_chat_id(ctx: Context) -> str | None:
    meta = ctx.request_context.meta
    if hasattr(meta, "model_dump"):
        meta = meta.model_dump(by_alias=True, exclude_none=True)
    value = (meta or {}).get("antigravity.google/conversation_id")
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def waiting_queue_state() -> dict:
    return {"concurrency": DEFAULT_SETTINGS.concurrency, "jobs": [], "waiting_for_conversation": True}


def missing_conversation_result() -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=MISSING_CONVERSATION_MESSAGE)],
        is_error=True,
        structured_content={"code": MISSING_CONVERSATION_CODE},
    )


def _surface_tool_errors(fn):
    """Map expected validation and backend errors to MCP ToolError so the model can read them."""
    @wraps(fn)
    async def wrapped(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except ToolError:
            raise
        except (ValueError, CodexError, TimeoutError, RuntimeError) as exc:
            raise ToolError(str(exc) or type(exc).__name__) from exc
    return wrapped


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


def _with_effective_settings(settings_dict: dict) -> dict:
    defaults = catalog.codex_defaults()
    effective_model = settings_dict["model"] if settings_dict["model"] is not None else defaults["model"]
    effective_effort = settings_dict["effort"] if settings_dict["effort"] is not None else defaults["effort"]
    effective_service_tier = (
        settings_dict["service_tier"] if settings_dict["service_tier"] is not None else defaults["service_tier"]
    )
    return settings_dict | {
        "effective_model": effective_model,
        "effective_effort": effective_effort,
        "effective_service_tier": effective_service_tier,
    }


@apps.tool(
    resource_uri=uri,
    meta={"com.google.antigravity/ui": {"entrypoints": [{"type": "aux_pane", "title": "Codex Worker"}]}},
    annotations=READ_ONLY,
)
async def codex_monitor(ctx: Context) -> CallToolResult:
    """Open or refresh the Codex Worker monitor side panel (aux_pane) for this Antigravity conversation.

    Returns a concise status summary in content and the read-only queue snapshot in structuredContent.
    """
    chat = optional_chat_id(ctx)
    if chat is None:
        return CallToolResult(
            content=[TextContent(type="text", text="Codex Worker monitor panel opened; waiting for an active Antigravity conversation.")],
            structured_content=waiting_queue_state(),
        )
    snapshot = manager.list(chat)
    jobs = snapshot["jobs"]
    active = sum(1 for job in jobs if job.get("status") in {"queued", "starting", "running"})
    summary = (
        f"Codex Worker monitor panel opened for this conversation "
        f"({len(jobs)} job(s), {active} active, concurrency {snapshot['concurrency']})."
    )
    return CallToolResult(
        content=[TextContent(type="text", text=summary)],
        structured_content=snapshot,
    )


@apps.tool(resource_uri=uri, visibility=["app"], annotations=READ_ONLY)
async def codex_history(ctx: Context, job_id: str, cursor: Annotated[str, Field(max_length=4096)] | None = None) -> CallToolResult:
    """Read a page of this job's conversation up to its turn, or continue a long message."""
    chat = optional_chat_id(ctx)
    if chat is None:
        return missing_conversation_result()
    try:
        data = await read_history(chat, manager.get_job(chat, job_id), cursor)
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
    chat = optional_chat_id(ctx)
    if chat is None:
        return missing_conversation_result()
    try:
        job = manager.get_job(chat, job_id)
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


@apps.tool(resource_uri=uri, visibility=["app"], annotations=DESTRUCTIVE_IDEMPOTENT_WRITE)
async def codex_delete_jobs(
    ctx: Context,
    job_id: Annotated[str, Field(min_length=1, max_length=64)] | None = None,
    clear_finished: bool = False,
) -> CallToolResult:
    """Delete one finished job record or clear all finished jobs in this conversation."""
    chat = optional_chat_id(ctx)
    if chat is None:
        return missing_conversation_result()
    if (job_id is not None) == clear_finished:
        return CallToolResult(
            content=[TextContent(type="text", text="Specify either job_id or clear_finished=true.")],
            is_error=True,
        )
    try:
        if clear_finished:
            data = manager.clear_finished(chat)
            summary = f"Cleared {data['deleted_count']} finished job(s) in this conversation."
        else:
            data = manager.delete_job(chat, job_id)
            summary = (
                f"Deleted job {data['deleted_id']}."
                if data["deleted_count"]
                else f"Job {data['deleted_id']} was already absent."
            )
    except ValueError as exc:
        return CallToolResult(content=[TextContent(type="text", text=str(exc))], is_error=True)
    return CallToolResult(content=[TextContent(type="text", text=summary)], structured_content=data)


@apps.tool(resource_uri=uri, visibility=["app"], annotations=DESTRUCTIVE_IDEMPOTENT_WRITE)
async def codex_cleanup(
    ctx: Context,
    target: Literal["cache", "history"],
) -> CallToolResult:
    """Clean plugin local cache/stale runtimes or clear all finished job history across chats."""
    if optional_chat_id(ctx) is None:
        return missing_conversation_result()
    if target == "cache":
        cleared_cursors = clear_cursors()
        cleared_models = catalog.clear_cache()
        disk = runtime.clear_local_cache()
        manager.compact_store()
        data = {
            "target": "cache",
            "cleared_cursors": cleared_cursors,
            "cleared_models": cleared_models,
            "removed_files": disk["removed_files"],
            "freed_bytes": disk["freed_bytes"],
        }
        summary = f"Cleaned local cache ({disk['removed_files']} file(s), {disk['freed_bytes']} bytes freed)."
        return CallToolResult(content=[TextContent(type="text", text=summary)], structured_content=data)
    res = manager.clear_all_finished()
    data = {"target": "history", **res}
    summary = f"Cleared {res['deleted_count']} finished job record(s) across chats."
    return CallToolResult(content=[TextContent(type="text", text=summary)], structured_content=data)


mcp = MCPServer("Codex Worker", lifespan=lifespan, extensions=[apps])


@mcp.tool(annotations=EXEC_WRITE)
@_surface_tool_errors
async def codex_run(
    ctx: Context,
    prompt: Annotated[
        str,
        Field(
            min_length=1,
            max_length=100000,
            description="Task prompt for Codex covering deliverable, constraints, and verification.",
        ),
    ],
    cwd: Annotated[str, Field(description="Existing absolute working directory on this computer.")],
    title: Annotated[
        str | None,
        Field(description="Optional short display title (defaults to the first line of prompt)."),
    ] = None,
    model: Annotated[
        str | None,
        Field(description="Optional model ID (for example from codex_models). Omit to use chat defaults on new threads or preserve the existing thread model."),
    ] = None,
    effort: Annotated[
        EffortStr | None,
        Field(description="Optional reasoning effort string supported by the model (for example from codex_models, including 'persistent'). Omit to follow defaults or thread config."),
    ] = None,
    sandbox: Annotated[
        Literal["read-only", "workspace-write"] | None,
        Field(description="Execution sandbox mode: 'read-only' or 'workspace-write' for authorized edits. Omit to use chat default_sandbox."),
    ] = None,
    timeout_sec: Annotated[
        int | None,
        Field(ge=1, le=MAX_TIMEOUT_SEC, description="Optional hard execution timeout in seconds (1-86400). Overrides chat default_timeout_sec; distinct from wait_sec."),
    ] = None,
    thread_id: Annotated[
        str | None,
        Field(description="Optional existing Codex thread UUID to resume. Mutually exclusive with fork_thread_id and ephemeral=true."),
    ] = None,
    fork_thread_id: Annotated[
        str | None,
        Field(description="Optional existing Codex thread UUID to branch into an independent thread. Mutually exclusive with thread_id."),
    ] = None,
    ephemeral: Annotated[
        bool | None,
        Field(description="Whether the new thread is ephemeral (not persisted and cannot be resumed or forked later). Omit to use chat default_ephemeral on new/forked threads."),
    ] = None,
    output_schema: Annotated[
        dict[str, Any] | None,
        Field(description="Optional JSON Schema object constraining the final assistant output for this turn."),
    ] = None,
    images: Annotated[
        Annotated[
            list[Annotated[str, Field(min_length=1, max_length=4096)]],
            Field(min_length=1, max_length=MAX_IMAGES),
        ] | None,
        Field(description="Optional absolute local image file paths (1-8 items; .png, .jpg, .jpeg, .webp, .gif; max 20 MiB each)."),
    ] = None,
    wait_sec: Annotated[
        float,
        Field(ge=0, le=MAX_WAIT_SEC, description="Seconds to wait synchronously for completion (0-120, default 0). Timing out returns current running details without cancelling the job."),
    ] = 0,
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
@_surface_tool_errors
async def codex_review(
    ctx: Context,
    cwd: Annotated[str, Field(description="Existing absolute working directory on this computer.")],
    target_type: Annotated[
        Literal["uncommitted_changes", "base_branch", "commit", "custom"],
        Field(description="Review scope: 'uncommitted_changes' (no target args), 'base_branch' (requires branch), 'commit' (requires sha, optional commit_title), or 'custom' (requires instructions)."),
    ] = "uncommitted_changes",
    branch: Annotated[
        str | None,
        Field(min_length=1, max_length=256, description="Base branch name to diff against. Required when target_type='base_branch'; rejected for other target_type values."),
    ] = None,
    sha: Annotated[
        str | None,
        Field(min_length=1, max_length=128, description="Commit SHA to review. Required when target_type='commit'; rejected for other target_type values."),
    ] = None,
    commit_title: Annotated[
        str | None,
        Field(min_length=1, max_length=200, description="Optional commit title hint when target_type='commit'; rejected for other target_type values."),
    ] = None,
    instructions: Annotated[
        str | None,
        Field(min_length=1, max_length=100000, description="Custom review instructions. Required when target_type='custom'; rejected for other target_type values."),
    ] = None,
    title: Annotated[
        str | None,
        Field(description="Optional short display title (defaults to a summary derived from target_type)."),
    ] = None,
    model: Annotated[
        str | None,
        Field(description="Optional model ID (for example from codex_models). Omit to use chat defaults on new threads or preserve the existing thread model."),
    ] = None,
    effort: Annotated[
        EffortStr | None,
        Field(description="Optional reasoning effort string supported by the model. Omit to follow defaults or thread config."),
    ] = None,
    thread_id: Annotated[
        str | None,
        Field(description="Optional existing Codex thread UUID to run an inline review on. Mutually exclusive with ephemeral=true."),
    ] = None,
    ephemeral: Annotated[
        bool | None,
        Field(description="Whether the review thread is ephemeral (not persisted). Defaults to chat review_ephemeral when thread_id is omitted, or false when thread_id is provided; pass false to keep a new review thread for follow-up or forking."),
    ] = None,
    timeout_sec: Annotated[
        int | None,
        Field(ge=1, le=MAX_TIMEOUT_SEC, description="Optional hard execution timeout in seconds (1-86400). Overrides chat default_timeout_sec; distinct from wait_sec."),
    ] = None,
    wait_sec: Annotated[
        float,
        Field(ge=0, le=MAX_WAIT_SEC, description="Seconds to wait synchronously for completion (0-120, default 0). Timing out returns current running details without cancelling the job."),
    ] = 0,
) -> dict:
    """Queue a native read-only Codex code review (review/start).
    Select target_type='uncommitted_changes' (no extra target fields), 'base_branch' (requires branch),
    'commit' (requires sha, optional commit_title), or 'custom' (requires instructions).
    Defaults to ephemeral=true when thread_id is omitted so throwaway reviews do not persist; pass
    ephemeral=false to keep the thread for follow-up or forking. Native review jobs do not support
    codex_steer and may report token_usage as null.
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
@_surface_tool_errors
async def codex_list(
    ctx: Context,
    statuses: Annotated[
        Annotated[list[JobStatus], Field(min_length=1, max_length=len(VALID_STATUSES))] | None,
        Field(description="Optional list of job statuses to include."),
    ] = None,
    job_kind: Annotated[
        Literal["turn", "review"] | None,
        Field(description="Optional job kind filter: 'turn' or 'review'."),
    ] = None,
    order: Annotated[
        Literal["asc", "desc"],
        Field(description="Sort order by creation time: 'asc' (oldest first, default) or 'desc' (newest first)."),
    ] = "asc",
    offset: Annotated[
        int,
        Field(ge=0, description="Number of matched jobs to skip."),
    ] = 0,
    limit: Annotated[
        Annotated[int, Field(ge=1, le=MAX_CHAT_JOBS)] | None,
        Field(description="Maximum number of jobs to return (1-32)."),
    ] = None,
) -> dict:
    """Read-only list of compact job summaries and current concurrency for this conversation (up to 32 recent jobs) without opening or updating the monitor side panel.
    Each summary includes resumable and, while active, last_activity_age_sec.
    Supports optional filtering by statuses and job_kind, ordering (asc/desc), and offset/limit slicing."""
    chat = optional_chat_id(ctx)
    if chat is None:
        return waiting_queue_state()
    return manager.list(
        chat,
        statuses=statuses,
        job_kind=job_kind,
        order=order,
        offset=offset,
        limit=limit,
    )


@mcp.tool(annotations=IDEMPOTENT_WRITE)
@_surface_tool_errors
async def codex_settings(
    ctx: Context,
    settings: Annotated[
        SettingsInput | None,
        Field(description="Partial chat default overrides. Omit or pass null to read current settings and effective Codex defaults without modifying them."),
    ] = None,
) -> dict:
    """Read or partially update this chat's defaults (model, effort, service_tier, default_sandbox, default_ephemeral, review_ephemeral, concurrency, default_timeout_sec).
    Omitted fields keep current values; passing null for model, effort, or service_tier delegates to Codex's configured defaults.
    Always returns effective_model, effective_effort, and effective_service_tier showing the defaults resolved for new threads.
    """
    chat = optional_chat_id(ctx)
    if chat is None:
        return missing_conversation_result()
    if settings is None:
        return _with_effective_settings(manager.settings(chat))
    updates = {}
    fields = settings.model_fields_set
    if "model" in fields:
        updates["model"] = settings.model
    if "effort" in fields:
        updates["effort"] = settings.effort
    if "service_tier" in fields:
        updates["service_tier"] = settings.service_tier
    if "default_sandbox" in fields:
        if settings.default_sandbox is None:
            raise ValueError("default_sandbox must be 'read-only' or 'workspace-write'")
        updates["default_sandbox"] = settings.default_sandbox
    if "default_ephemeral" in fields:
        if settings.default_ephemeral is None:
            raise ValueError("default_ephemeral must be a boolean")
        updates["default_ephemeral"] = settings.default_ephemeral
    if "review_ephemeral" in fields:
        if settings.review_ephemeral is None:
            raise ValueError("review_ephemeral must be a boolean")
        updates["review_ephemeral"] = settings.review_ephemeral
    if "concurrency" in fields:
        if settings.concurrency is None:
            raise ValueError(f"concurrency must be an integer from 1 to {MAX_CONCURRENCY}")
        updates["concurrency"] = settings.concurrency
    if "default_timeout_sec" in fields:
        if settings.default_timeout_sec is None:
            raise ValueError(f"default_timeout_sec must be an integer from 1 to {MAX_TIMEOUT_SEC}")
        updates["default_timeout_sec"] = settings.default_timeout_sec
    return _with_effective_settings(manager.configure(chat, **updates))


@mcp.tool(annotations=READ_ONLY)
@_surface_tool_errors
async def codex_models(
    ctx: Context,
    refresh: Annotated[
        bool,
        Field(description="When true (default), query the live Codex model catalog; when false, return the in-memory cache immediately."),
    ] = True,
) -> dict:
    """Fetch visible Codex models and supported reasoning efforts (model/list). Returns {models, cached}, where cached=false indicates the catalog has not been fetched yet in this worker process."""
    if optional_chat_id(ctx) is None:
        return missing_conversation_result()
    return await catalog.get(refresh=refresh)


@mcp.tool(annotations=READ_ONLY)
@_surface_tool_errors
async def codex_result(
    ctx: Context,
    job_id: Annotated[
        str | None,
        Field(min_length=1, max_length=64, description="Single Job ID to wait for and inspect. Mutually exclusive with job_ids (specify exactly one)."),
    ] = None,
    job_ids: Annotated[
        Annotated[
            list[Annotated[str, Field(min_length=1, max_length=64)]],
            Field(min_length=1, max_length=MAX_CHAT_JOBS),
        ] | None,
        Field(description="List of 1-32 Job IDs to watch in parallel (returns when any watched job terminates or wait_sec elapses). Mutually exclusive with job_id."),
    ] = None,
    wait_sec: Annotated[
        float,
        Field(ge=0, le=MAX_WAIT_SEC, description="Seconds to wait for completion (0-120, default 0). Timing out does not cancel any job."),
    ] = 0,
    include_events: Annotated[
        bool,
        Field(description="When true, include recent bounded activity events (up to 100), next_event_index, and events_omitted count."),
    ] = False,
    since_event_index: Annotated[
        Annotated[int, Field(ge=0)] | None,
        Field(description="Single job_id only. Return only events at or after this 0-based event index (from next_event_index). Mutually exclusive with tail_events; implies include_events=true."),
    ] = None,
    tail_events: Annotated[
        Annotated[int, Field(ge=1, le=MAX_EVENTS)] | None,
        Field(description="Single job_id only. Return only the latest N events (1-100). Mutually exclusive with since_event_index; implies include_events=true."),
    ] = None,
    include_diff: Annotated[
        bool,
        Field(description="When true on a single job_id query, include the bounded native unified diff (up to 128 KiB) and diff_truncated flag. Rejected when job_ids is used."),
    ] = False,
    include_commands: Annotated[
        bool,
        Field(description="When true on a single job_id query, include executed commands (up to 50) with exit codes and actions. Rejected when job_ids is used."),
    ] = False,
) -> dict:
    """Wait for and read job output, error, changed files, and live/final token usage.
    Pass exactly one of job_id (single job detail) or job_ids (wait until any watched job finishes,
    returning ready details and pending summaries). wait_sec supports up to 120s. On single job_id
    queries, use include_events=true, since_event_index (with returned next_event_index), or
    tail_events for activity logs, and include_diff/include_commands for diff and shell commands.
    status, health (normal, retrying, quiet, checking), and job_kind are stable English enums;
    activity and events[].text are localized UI strings.
    """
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
            since_event_index=since_event_index,
            tail_events=tail_events,
        )
    return await manager.result(
        chat,
        job_id,
        wait_sec,
        include_events=include_events,
        include_diff=include_diff,
        include_commands=include_commands,
        since_event_index=since_event_index,
        tail_events=tail_events,
    )


@mcp.tool(annotations=IDEMPOTENT_WRITE)
@_surface_tool_errors
async def codex_cancel(
    ctx: Context,
    job_id: Annotated[
        Annotated[str, Field(min_length=1, max_length=64)] | None,
        Field(description="Single Job ID in this conversation to cancel (queued) or interrupt (running). Mutually exclusive with job_ids."),
    ] = None,
    job_ids: Annotated[
        Annotated[list[Annotated[str, Field(min_length=1, max_length=64)]], Field(min_length=1, max_length=MAX_CHAT_JOBS)] | None,
        Field(description="Multiple Job IDs to cancel concurrently (1-32). Mutually exclusive with job_id."),
    ] = None,
) -> dict:
    """Remove queued job(s) or interrupt running job(s) in this conversation.
    Specify exactly one of job_id or job_ids. Wait up to 45 seconds for cleanup.
    job_id returns a summary with cancelled and already_terminal booleans. If cleanup
    is still running, cancelled is false and cancel_pending is true.
    job_ids returns cancelled, already_terminal and pending lists of job summaries.
    Pending jobs retain their workspace locks until cleanup finishes."""
    chat = optional_chat_id(ctx)
    if chat is None:
        return missing_conversation_result()
    if (job_id is None) == (job_ids is None):
        raise ValueError("Specify exactly one of job_id or job_ids")
    if job_ids is not None:
        return await manager.cancel_many(chat, job_ids)
    return await manager.cancel(chat, job_id)


@mcp.tool(annotations=NON_IDEMPOTENT_WRITE)
@_surface_tool_errors
async def codex_steer(
    ctx: Context,
    job_id: Annotated[
        str,
        Field(min_length=1, max_length=64, description="ID of a currently running turn job in this conversation (native review jobs do not support steering)."),
    ],
    instruction: Annotated[
        str,
        Field(min_length=1, max_length=100000, description="Additional instruction to append to the active Codex turn (one pending steer at a time; 30s acknowledgement timeout)."),
    ],
) -> dict:
    """Send an additional instruction to a currently running Codex turn job (turn/steer). Fails if the job is not running, is a native review job, or already has an unacknowledged steer."""
    chat = optional_chat_id(ctx)
    if chat is None:
        return missing_conversation_result()
    return await manager.steer(chat, job_id, instruction)


if __name__ == "__main__":
    mcp.run(transport="stdio")
