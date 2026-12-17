"""Discover the visible models for the Worker's configured Codex account and provider."""
import asyncio
import os
from pathlib import Path
import tomllib

from openai_codex.async_client import AsyncCodexClient
from openai_codex.generated.v2_all import ModelListResponse

from . import runtime


def _clean_str(value) -> str | None:
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned:
            return cleaned
    return None


def _read_local_codex_defaults() -> dict[str, str | None]:
    """Read top-level model, reasoning effort, and service tier from local Codex config.toml."""
    codex_home = _clean_str(os.environ.get("CODEX_HOME"))
    config_path = (Path(codex_home) if codex_home else Path.home() / ".codex") / "config.toml"
    try:
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError):
        return {"model": None, "effort": None, "service_tier": None}
    if not isinstance(data, dict):
        return {"model": None, "effort": None, "service_tier": None}
    return {
        "model": _clean_str(data.get("model")),
        "effort": _clean_str(data.get("model_reasoning_effort")),
        "service_tier": _clean_str(data.get("service_tier")),
    }


async def list_models():
    await runtime.prepare_runtime()
    cwd = Path(os.environ["PLUGIN_DATA"])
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
        self._loaded = False
        self._pending: asyncio.Task | None = None

    async def get(self, *, refresh):
        if refresh:
            if self._pending is None:
                self._pending = asyncio.create_task(self._load())
                self._pending.add_done_callback(self._refresh_done)
            await asyncio.shield(self._pending)
        return {"models": self._models, "cached": self._loaded}

    def codex_defaults(self) -> dict[str, str | None]:
        """Read local Codex config.toml defaults without spawning a subprocess."""
        return _read_local_codex_defaults()

    async def _load(self):
        self._models = await list_models()
        self._loaded = True

    def _refresh_done(self, task):
        self._pending = None
        # The refresh may finish after all callers have disconnected.
        if not task.cancelled():
            task.exception()

    def clear_cache(self) -> int:
        """Clear the in-memory model list cache without cancelling an in-flight refresh."""
        count = len(self._models)
        self._models = []
        self._loaded = False
        return count

    async def shutdown(self):
        pending = self._pending
        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
