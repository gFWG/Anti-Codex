import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from openai_codex.generated.v2_all import ModelListResponse, ReasoningEffort

from codex_worker import catalog
from codex_worker.jobs import Manager


async def test_chat_defaults_apply_only_to_new_tasks_and_keep_explicit_overrides(tmp_path):
    manager = Manager(AsyncMock())
    original = {"model": None, "effort": None, "limit": 2}
    assert manager.settings("A") == original
    assert not manager.queues
    assert manager.configure("A", model="Custom-Model", effort="xhigh", limit=1) == {
        "model": "Custom-Model", "effort": "xhigh", "limit": 1,
    }
    assert manager.settings("B") == original
    assert manager.list("A", limit=2) == {"limit": 2, "jobs": []}
    with pytest.raises(ValueError):
        manager.configure("A", model="another-model", effort="low", limit=0)
    assert manager.settings("A") == {"model": "Custom-Model", "effort": "xhigh", "limit": 2}

    cases = [
        ("A", {}, ("Custom-Model", "xhigh")),
        ("A", {"model": "Custom-Model"}, ("Custom-Model", "xhigh")),
        ("A", {"model": "another-model"}, ("another-model", None)),
        ("A", {"effort": "high"}, ("Custom-Model", "high")),
        ("A", {"thread_id": "12345678-1234-1234-1234-123456789abc"}, (None, None)),
        ("B", {}, (None, None)),
    ]
    try:
        for chat, args, expected in cases:
            job = manager.submit(chat, prompt="Test", cwd=str(tmp_path), **args)
            assert (job["model"], job["effort"]) == expected
        manager.configure("A", model=None, effort=None, limit=2)
        assert manager.settings("A") == original
        assert (manager.list("A")["jobs"][0]["model"], manager.list("A")["jobs"][0]["effort"]) == (
            "Custom-Model", "xhigh",
        )
    finally:
        await manager.shutdown()


async def test_catalog_uses_visible_native_models_and_follows_cursor(monkeypatch, tmp_path):
    prepare = AsyncMock()
    monkeypatch.setattr(catalog.runtime, "prepare_runtime", prepare)
    monkeypatch.setenv("CODEX_WORKER_DATA", str(tmp_path))
    model = SimpleNamespace(
        model="vendor-Model",
        display_name="Vendor Model",
        supported_reasoning_efforts=[
            SimpleNamespace(reasoning_effort=ReasoningEffort("max")),
            SimpleNamespace(reasoning_effort=ReasoningEffort("xhigh")),
        ],
        default_reasoning_effort=ReasoningEffort("max"),
        is_default=True,
    )
    client = SimpleNamespace(
        initialize=AsyncMock(),
        request=AsyncMock(side_effect=[
            SimpleNamespace(data=[model], next_cursor="page2"),
            SimpleNamespace(data=[], next_cursor=None),
        ]),
    )

    @asynccontextmanager
    async def fake_client(config):
        assert Path(config.cwd) == tmp_path
        yield client

    monkeypatch.setattr(catalog, "AsyncCodexClient", fake_client)
    assert await catalog.list_models() == [
        {"model": "vendor-Model", "displayName": "Vendor Model", "isDefault": True,
         "defaultReasoningEffort": "max", "supportedReasoningEfforts": [
             {"reasoningEffort": "max"}, {"reasoningEffort": "xhigh"},
         ]},
    ]
    prepare.assert_awaited_once()
    client.initialize.assert_awaited_once()
    assert [call.args for call in client.request.await_args_list] == [
        ("model/list", {"includeHidden": False}),
        ("model/list", {"includeHidden": False, "cursor": "page2"}),
    ]
    assert all(call.kwargs == {"response_model": ModelListResponse} for call in client.request.await_args_list)


async def test_catalog_shares_concurrent_refresh_and_retains_cache_on_failure(monkeypatch):
    cache = catalog.ModelCatalog()
    started = asyncio.Event()
    ready = asyncio.Event()
    expected = {"models": [{"model": "vendor-Model"}]}

    async def load():
        started.set()
        await ready.wait()
        return expected["models"]

    loader = AsyncMock(side_effect=load)
    monkeypatch.setattr(catalog, "list_models", loader)
    assert await cache.get(refresh=False) == {"models": []}
    loader.assert_not_awaited()
    first = asyncio.create_task(cache.get(refresh=True))
    await started.wait()
    second = asyncio.create_task(cache.get(refresh=True))
    await asyncio.sleep(0)
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    assert await cache.get(refresh=False) == {"models": []}
    ready.set()
    assert await second == expected
    loader.assert_awaited_once()

    loader.side_effect = RuntimeError("catalog unavailable")
    with pytest.raises(RuntimeError, match="catalog unavailable"):
        await cache.get(refresh=True)
    assert await cache.get(refresh=False) == expected
    await cache.shutdown()


async def test_catalog_shutdown_cancels_refresh(monkeypatch):
    cache = catalog.ModelCatalog()
    started = asyncio.Event()
    closed = asyncio.Event()

    async def load():
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(catalog, "list_models", load)
    pending = asyncio.create_task(cache.get(refresh=True))
    await started.wait()
    await cache.shutdown()
    assert closed.is_set()
    with pytest.raises(asyncio.CancelledError):
        await pending
