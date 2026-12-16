import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

ROOT = Path(__file__).resolve().parents[1] / "plugin"
sys.path.insert(0, str(ROOT / "worker"))
from codex_worker import jobs, runtime


@pytest.mark.skipif(os.name != "nt", reason="Windows network paths")
@pytest.mark.parametrize("remote", [r"\\host\share", "//host/share", r"\\?\C:\dir", r"\\.\device"])
async def test_network_paths_before_io(remote, tmp_path, monkeypatch):
    manager = jobs.Manager(AsyncMock())
    io = Mock(side_effect=AssertionError("unexpected filesystem access"))
    local = str(tmp_path / "local.png")
    with monkeypatch.context() as patch:
        for method in ("is_file", "is_dir", "resolve", "stat", "open"):
            patch.setattr(Path, method, io)
        with pytest.raises(ValueError, match="cwd must not"):
            manager.submit("a", prompt="test", cwd=remote, images=[local])
        with pytest.raises(ValueError, match="images item must not"):
            manager.submit("a", prompt="test", cwd=str(tmp_path), images=[local, remote])
    io.assert_not_called()


async def test_workspace_boundaries(tmp_path):
    manager = jobs.Manager(AsyncMock())
    root = tmp_path.anchor
    try:
        with pytest.raises(ValueError, match="filesystem root for workspace-write"):
            manager.submit("a", prompt="test", cwd=root, sandbox="workspace-write")
        manager.submit("a", prompt="test", cwd=str(tmp_path), sandbox="workspace-write")
        manager.submit("a", prompt="test", cwd=root, sandbox="read-only")
    finally:
        await manager.shutdown()


@pytest.mark.parametrize("wrapped", [False, True])
async def test_approval_before_entry(tmp_path, monkeypatch, wrapped):
    config = runtime.config(tmp_path)
    client = runtime.AsyncCodex(config) if wrapped else runtime.AsyncCodexClient(config)
    sync = (client._client if wrapped else client)._sync
    old = sync._approval_handler

    async def enter(self):
        assert sync._approval_handler != old
        for item in ("commandExecution", "fileChange"):
            assert sync._approval_handler(f"item/{item}/requestApproval", {}) == {"decision": "decline"}
        assert sync._approval_handler("other", {}) == {}
        return self

    monkeypatch.setattr(type(client), "__aenter__", enter)
    monkeypatch.setattr(type(client), "__aexit__", AsyncMock(return_value=False))
    async with runtime.owned_client(client):
        pass
