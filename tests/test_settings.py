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
    original = {
        "model": None,
        "effort": None,
        "service_tier": None,
        "default_sandbox": "read-only",
        "default_ephemeral": False,
        "review_ephemeral": True,
        "concurrency": 2,
        "default_timeout_sec": 86400,
    }
    assert manager.settings("A") == original
    assert not manager.queues
    assert manager.configure("A", model="Custom-Model", effort="xhigh", concurrency=1, default_timeout_sec=120) == {
        **original, "model": "Custom-Model", "effort": "xhigh", "concurrency": 1, "default_timeout_sec": 120,
    }
    assert manager.settings("B") == original
    assert manager.configure("A", concurrency=2) == {
        **original, "model": "Custom-Model", "effort": "xhigh", "concurrency": 2, "default_timeout_sec": 120,
    }
    assert manager.list("A") == {"concurrency": 2, "jobs": []}
    with pytest.raises(ValueError):
        manager.configure("A", model="another-model", effort="low", concurrency=0)
    assert manager.settings("A") == {
        **original, "model": "Custom-Model", "effort": "xhigh", "concurrency": 2, "default_timeout_sec": 120,
    }

    cases = [
        ("A", {}, ("Custom-Model", "xhigh", 120)),
        ("A", {"model": "Custom-Model", "timeout_sec": 1}, ("Custom-Model", "xhigh", 1)),
        ("A", {"model": "another-model"}, ("another-model", None, 120)),
        ("A", {"effort": "high"}, ("Custom-Model", "high", 120)),
        ("A", {"thread_id": "12345678-1234-1234-1234-123456789abc"}, (None, None, 120)),
        ("B", {}, (None, None, 86400)),
    ]
    try:
        for chat, args, expected in cases:
            job = manager.submit(chat, prompt="Test", cwd=str(tmp_path), **args)
            assert (job["model"], job["effort"], manager.get_job(chat, job["id"]).timeout_sec) == expected
        assert any(job.status == "queued" for job in manager.queues["A"])
        assert manager.configure("A", model=None, effort=None, concurrency=2)["default_timeout_sec"] == 120
        for invalid in (0, 86401, True, 10.5, None):
            with pytest.raises(ValueError, match="default_timeout_sec"):
                manager.configure("A", model=None, effort=None, concurrency=2, default_timeout_sec=invalid)
        manager.configure("A", model=None, effort=None, concurrency=2, default_timeout_sec=86400)
        assert manager.settings("A") == original
        assert [job.timeout_sec for job in manager.queues["A"]] == [120, 1, 120, 120, 120]
        new = manager.submit("A", prompt="After saving", cwd=str(tmp_path))
        assert manager.get_job("A", new["id"]).timeout_sec == 86400
        assert (manager.list("A")["jobs"][0]["model"], manager.list("A")["jobs"][0]["effort"]) == (
            "Custom-Model", "xhigh",
        )
        # Partial configure keeps untouched settings intact.
        assert manager.configure("A", effort="persistent") == {
            **original, "effort": "persistent", "concurrency": 2, "default_timeout_sec": 86400,
        }
        assert manager.configure("A", concurrency=5) == {
            **original, "effort": "persistent", "concurrency": 5, "default_timeout_sec": 86400,
        }
    finally:
        await manager.shutdown()


async def test_new_chat_defaults_for_service_tier_sandbox_and_ephemeral(tmp_path):
    manager = Manager(AsyncMock())
    try:
        with pytest.raises(ValueError, match="service_tier"):
            manager.configure("A", service_tier="priority")
        with pytest.raises(ValueError, match="default_sandbox"):
            manager.configure("A", default_sandbox="danger-full-access")
        with pytest.raises(ValueError, match="default_ephemeral"):
            manager.configure("A", default_ephemeral="yes")
        with pytest.raises(ValueError, match="review_ephemeral"):
            manager.configure("A", review_ephemeral=0)

        configured = manager.configure(
            "A",
            service_tier="fast",
            default_sandbox="workspace-write",
            default_ephemeral=True,
            review_ephemeral=False,
        )
        assert configured["service_tier"] == "fast"
        assert configured["default_sandbox"] == "workspace-write"
        assert configured["default_ephemeral"] is True
        assert configured["review_ephemeral"] is False

        default_run = manager.submit("A", prompt="auto", cwd=str(tmp_path))
        assert (default_run["service_tier"], default_run["sandbox"], default_run["ephemeral"]) == (
            "fast", "workspace-write", True,
        )

        explicit_run = manager.submit(
            "A", prompt="explicit", cwd=str(tmp_path), sandbox="read-only", ephemeral=False, service_tier="flex",
        )
        assert (explicit_run["service_tier"], explicit_run["sandbox"], explicit_run["ephemeral"]) == (
            "flex", "read-only", False,
        )

        resumed_run = manager.submit(
            "A", prompt="resume", cwd=str(tmp_path), thread_id="12345678-1234-1234-1234-123456789abc",
        )
        assert resumed_run["ephemeral"] is False
        assert "service_tier" not in resumed_run

        default_rev = manager.submit_review("A", cwd=str(tmp_path))
        assert (default_rev["sandbox"], default_rev["ephemeral"], default_rev["service_tier"]) == (
            "read-only", False, "fast",
        )

        explicit_rev = manager.submit_review("A", cwd=str(tmp_path), ephemeral=True)
        assert explicit_rev["ephemeral"] is True
    finally:
        await manager.shutdown()


async def test_catalog_uses_visible_native_models_and_follows_cursor(monkeypatch, tmp_path):
    prepare = AsyncMock()
    monkeypatch.setattr(catalog.runtime, "prepare_runtime", prepare)
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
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
    assert await cache.get(refresh=False) == {"models": [], "cached": False}
    loader.assert_not_awaited()
    first = asyncio.create_task(cache.get(refresh=True))
    await started.wait()
    second = asyncio.create_task(cache.get(refresh=True))
    await asyncio.sleep(0)
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    assert await cache.get(refresh=False) == {"models": [], "cached": False}
    ready.set()
    assert await second == {"models": expected["models"], "cached": True}
    loader.assert_awaited_once()

    loader.side_effect = RuntimeError("catalog unavailable")
    with pytest.raises(RuntimeError, match="catalog unavailable"):
        await cache.get(refresh=True)
    assert await cache.get(refresh=False) == {"models": expected["models"], "cached": True}
    await cache.shutdown()


async def test_codex_defaults_reads_codex_home_toml_and_handles_missing_or_invalid(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    cache = catalog.ModelCatalog()
    assert cache.codex_defaults() == {"model": None, "effort": None, "service_tier": None}

    config_file = tmp_path / "config.toml"
    config_file.write_text(
        'model = "gpt-6.1-terra"\nmodel_reasoning_effort = "high"\nservice_tier = "fast"\n',
        encoding="utf-8",
    )
    assert cache.codex_defaults() == {"model": "gpt-6.1-terra", "effort": "high", "service_tier": "fast"}

    config_file.write_text("not = [valid toml", encoding="utf-8")
    assert cache.codex_defaults() == {"model": None, "effort": None, "service_tier": None}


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
