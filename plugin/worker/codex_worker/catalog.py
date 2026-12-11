"""Discover the visible models for the Worker's configured Codex account and provider."""
import asyncio
import os
from pathlib import Path

from openai_codex.async_client import AsyncCodexClient
from openai_codex.generated.v2_all import ModelListResponse

from . import runtime


async def list_models():
    await runtime.prepare_runtime()
    cwd = Path(os.environ["CODEX_WORKER_DATA"])
    models = []
    async with asyncio.timeout(30), runtime.owned_client(AsyncCodexClient(runtime.config(cwd))) as client:
        await client.initialize()
        params = {"includeHidden": False}
        seen_cursors = set()
        while True:
            page = await client.request("model/list", params, response_model=ModelListResponse)
            for model in page.data:
                models.append({
                    "model": model.model,
                    "displayName": model.display_name,
                    "supportedReasoningEfforts": [
                        {"reasoningEffort": option.reasoning_effort.value}
                        for option in model.supported_reasoning_efforts
                    ],
                    "defaultReasoningEffort": model.default_reasoning_effort.value,
                    "isDefault": model.is_default,
                })
            cursor = page.next_cursor
            if cursor is None:
                return models
            if cursor in seen_cursors:
                raise RuntimeError("Codex returned a repeated model-list cursor")
            seen_cursors.add(cursor)
            params = {"includeHidden": False, "cursor": cursor}


class ModelCatalog:
    def __init__(self):
        self._models = []
        self._pending: asyncio.Task | None = None

    async def get(self, *, refresh):
        if refresh:
            if self._pending is None:
                self._pending = asyncio.create_task(self._load())
                self._pending.add_done_callback(self._refresh_done)
            await asyncio.shield(self._pending)
        return {"models": self._models}

    async def _load(self):
        self._models = await list_models()

    def _refresh_done(self, task):
        self._pending = None
        # The refresh may finish after all callers have disconnected.
        if not task.cancelled():
            task.exception()

    async def shutdown(self):
        pending = self._pending
        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
