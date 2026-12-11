"""Select the SDK runtime without installing its platform wheel at MCP startup."""
import asyncio
from contextlib import asynccontextmanager
from importlib.metadata import version
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from openai_codex import ApprovalMode, AsyncCodex, CodexConfig, Sandbox
from openai_codex.async_client import AsyncCodexClient
from openai_codex.errors import TransportClosedError


def config(cwd):
    return CodexConfig(
        cwd=str(cwd),
        codex_bin=os.environ.get("CODEX_WORKER_CLI") or None,
        config_overrides=("features.prefer_mxc=true",) if os.name == "nt" else (),
    )


_install_lock = asyncio.Lock()
PREPARE_TIMEOUT = 900


def _wake_late_waiters(client):
    # SDK 0.175.0 broadcasts a reader failure only once. A concurrent RPC
    # can register after that broadcast and write to a still-open stdin.
    # Once close has disabled further writes, wake these late waiters too.
    if isinstance(client, AsyncCodex):
        client = client._client
    if isinstance(client, AsyncCodexClient):
        client._sync._router.fail_all(TransportClosedError("Codex client closed"))


async def _finish_cleanup(client, operation):
    cleanup = asyncio.create_task(operation)
    try:
        await asyncio.shield(cleanup)
    except asyncio.CancelledError:
        await cleanup
        raise
    finally:
        _wake_late_waiters(client)


@asynccontextmanager
async def owned_client(client, *, entry_timeout=None):
    # SDK entry spawns the subprocess in a thread. Wait for ownership before
    # propagating cancellation, closing the transport to wake a stuck handshake.
    entry = asyncio.create_task(client.__aenter__())
    async def close_after_entry():
        while not entry.done():
            await asyncio.wait({entry}, timeout=0.25)
            if not entry.done():
                await client.close()
                _wake_late_waiters(client)
        try:
            await entry
        except Exception:
            # The SDK closes the client itself on initialization errors.
            pass
        else:
            await client.__aexit__(None, None, None)

    try:
        async with asyncio.timeout(entry_timeout):
            entered = await asyncio.shield(entry)
    except (asyncio.CancelledError, TimeoutError):
        await _finish_cleanup(client, close_after_entry())
        raise
    try:
        yield entered
    finally:
        await _finish_cleanup(client, client.__aexit__(None, None, None))


async def prepare_runtime():
    if os.environ.get("CODEX_WORKER_CLI"):
        return
    try:
        async with asyncio.timeout(PREPARE_TIMEOUT), _install_lock:
            await _install_runtime()
    except TimeoutError as exc:
        raise RuntimeError("准备 Codex 运行环境超时。") from exc


async def _install_runtime():
    data = Path(os.environ["CODEX_WORKER_DATA"])
    sdk_version = version("openai-codex")
    target = data / f"runtime-{sdk_version}-{sys.platform}"
    if not target.is_dir():
        # Publish the complete wheel at once, including when another host
        # starts concurrently. An interrupted install never becomes visible.
        with TemporaryDirectory(prefix="install-", dir=data, ignore_cleanup_errors=True) as temp:
            staged = Path(temp) / "site"
            proc = await asyncio.create_subprocess_exec(
                "uv", "pip", "install", "--python", sys.executable, "--target", str(staged),
                "--no-deps", "--only-binary", ":all:", f"openai-codex-cli-bin=={sdk_version}",
                stdin=asyncio.subprocess.DEVNULL, stdout=sys.stderr, stderr=sys.stderr,
            )
            try:
                if await proc.wait():
                    raise RuntimeError(f"uv could not install Codex runtime {sdk_version}. Check uv's package index and network access, then retry.")
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
            try:
                staged.rename(target)
            except OSError:
                if not target.is_dir():
                    raise
    if str(target) not in sys.path:
        sys.path.insert(0, str(target))


async def check_cli():
    cwd = Path(os.environ["CODEX_WORKER_DATA"]) / "check"
    cwd.mkdir(exist_ok=True)
    async with AsyncCodex(config(cwd)) as client:
        thread = await client.thread_start(cwd=str(cwd), sandbox=Sandbox.read_only,
                                           approval_mode=ApprovalMode.deny_all, ephemeral=True)
        if not thread.id:
            raise RuntimeError("Local CLI did not return a thread ID")


if __name__ == "__main__":
    asyncio.run(check_cli())
