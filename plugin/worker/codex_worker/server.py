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
from openai_codex.generated.v2_all import ReasoningEffort
from pydantic import BaseModel, ConfigDict, Field

from .backend import run_job
from .catalog import ModelCatalog
from .jobs import MAX_JOBS, MAX_TIMEOUT_SEC, Manager


manager = Manager(run_job)
catalog = ModelCatalog()


class SettingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: Annotated[str, Field(min_length=1, max_length=200)] | None
    effort: ReasoningEffort | None
    concurrency: Annotated[int, Field(ge=1, le=4, strict=True)]


def chat_id(ctx: Context) -> str:
    meta = ctx.request_context.meta
    if hasattr(meta, "model_dump"):
        meta = meta.model_dump(by_alias=True, exclude_none=True)
    value = (meta or {}).get("antigravity.google/conversation_id")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Open Codex Worker in an Antigravity App conversation.")
    return value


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
    return manager.list(chat_id(ctx))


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
    timeout_sec: Annotated[int, Field(ge=1, le=MAX_TIMEOUT_SEC)] = MAX_TIMEOUT_SEC,
    thread_id: str | None = None,
) -> dict:
    """Queue a Codex task and return its Job ID immediately. Opt into workspace-write for edits.
    New tasks use this chat's model and effort defaults when applicable. Pass a native
    thread_id to continue a previous session. Timeout is a hard limit from dispatch (default 24 hours).
    """
    return manager.submit(
        chat_id(ctx), prompt=prompt, cwd=cwd, title=title, model=model,
        effort=effort.value if effort else None, sandbox=sandbox, timeout_sec=timeout_sec,
        thread_id=thread_id,
    )


@mcp.tool()
async def codex_list(ctx: Context, concurrency: Annotated[int, Field(ge=1, le=4)] | None = None) -> dict:
    """List compact job summaries. Optionally set this chat's concurrency (default 2)."""
    return manager.list(chat_id(ctx), limit=concurrency)


@mcp.tool()
async def codex_settings(ctx: Context, settings: SettingsInput | None = None) -> dict:
    """Read or replace this chat's defaults. Null model and effort delegate to Codex."""
    chat = chat_id(ctx)
    if settings is None:
        return manager.settings(chat)
    return manager.configure(chat, model=settings.model, effort=settings.effort.value if settings.effort else None,
                             limit=settings.concurrency)


@mcp.tool()
async def codex_models(ctx: Context, refresh: bool = True) -> dict:
    """Fetch the visible Codex model catalog, or read the cached catalog with refresh=false."""
    chat_id(ctx)
    return await catalog.get(refresh=refresh)


@mcp.tool()
async def codex_result(ctx: Context, job_id: str,
                       wait_sec: Annotated[float, Field(ge=0, le=60)] = 0,
                       include_events: bool = False) -> dict:
    """Read a job's output, error and changed files. Optionally wait for completion or include recent events."""
    result = await manager.result(chat_id(ctx), job_id, wait_sec)
    if not include_events:
        result.pop("events", None)
    return result


@mcp.tool()
async def codex_cancel(ctx: Context, job_id: str) -> dict:
    """Remove a queued job or interrupt a running job in this conversation."""
    return await manager.cancel(chat_id(ctx), job_id)


@mcp.tool()
async def codex_steer(ctx: Context, job_id: str, instruction: str) -> dict:
    """Send an additional instruction to a running Codex turn."""
    return await manager.steer(chat_id(ctx), job_id, instruction)


if __name__ == "__main__":
    mcp.run(transport="stdio")
