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
    """Read top-level model and reasoning effort from local Codex config.toml."""
    codex_home = _clean_str(os.environ.get("CODEX_HOME"))
    config_path = (Path(codex_home) if codex_home else Path.home() / ".codex") / "config.toml"
    try:
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError):
        return {"model": None, "effort": None}
    if not isinstance(data, dict):
        return {"model": None, "effort": None}
    return {
        "model": _clean_str(data.get("model")),
        "effort": _clean_str(data.get("model_reasoning_effort")),
    }


async def read_codex_defaults(client=None) -> dict[str, str | None]:
    """Read effective Codex model/effort via config/read when available, else local config.toml."""
    fallback = _read_local_codex_defaults()
    if client is None:
        return fallback
    try:
        response = await client.request("config/read", {"includeLayers": False})
    except Exception:
        return fallback
    config = getattr(response, "config", None)
    if config is None and isinstance(response, dict):
        config = response.get("config")
    if isinstance(config, dict):
        raw_model = config.get("model")
        raw_effort = config.get("model_reasoning_effort") or config.get("modelReasoningEffort")
    elif config is not None:
        raw_model = getattr(config, "model", None)
        raw_effort = getattr(config, "model_reasoning_effort", None) or getattr(config, "modelReasoningEffort", None)
    else:
        return fallback
    model = _clean_str(raw_model)
    effort = _clean_str(raw_effort)
    return {
        "model": model if model is not None else fallback["model"],
        "effort": effort if effort is not None else fallback["effort"],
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
        self._codex_defaults: dict[str, str | None] | None = None
        self._pending: asyncio.Task | None = None

    async def get(self, *, refresh):
        if refresh:
            if self._pending is None:
                self._pending = asyncio.create_task(self._load())
                self._pending.add_done_callback(self._refresh_done)
            await asyncio.shield(self._pending)
        return {"models": self._models, "cached": self._loaded}

    def codex_defaults(self) -> dict[str, str | None]:
        """Return cached Codex config defaults or read local config.toml without spawning a subprocess."""
        if self._codex_defaults is not None:
            return dict(self._codex_defaults)
        return _read_local_codex_defaults()

    async def _load(self):
        self._models = await list_models()
        self._loaded = True
        self._codex_defaults = await read_codex_defaults()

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
