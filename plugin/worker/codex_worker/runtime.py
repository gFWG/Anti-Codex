"""Select the SDK runtime without installing its platform wheel at MCP startup."""
import asyncio
from contextlib import asynccontextmanager
from importlib.metadata import version
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from openai_codex import ApprovalMode, AsyncCodex, CodexConfig, Sandbox


def config(cwd):
    return CodexConfig(
        cwd=str(cwd),
        codex_bin=os.environ.get("CODEX_WORKER_CLI") or None,
        config_overrides=("features.prefer_mxc=true",) if os.name == "nt" else (),
    )


_install_lock = asyncio.Lock()


@asynccontextmanager
async def owned_client(client):
    # SDK entry spawns the subprocess in a thread. Wait for ownership before
    # propagating cancellation, closing the transport to wake a stuck handshake.
    entry = asyncio.create_task(client.__aenter__())
    try:
        entered = await asyncio.shield(entry)
    except asyncio.CancelledError:
        while not entry.done():
            await asyncio.wait({entry}, timeout=0.25)
            if not entry.done():
                await client.close()
        try:
            await entry
        except Exception:
            # The SDK closes the client itself on initialization errors.
            pass
        else:
            await client.__aexit__(None, None, None)
        raise
    try:
        yield entered
    finally:
        await client.__aexit__(None, None, None)


async def prepare_runtime():
    if os.environ.get("CODEX_WORKER_CLI"):
        return
    data = Path(os.environ["CODEX_WORKER_DATA"])
    sdk_version = version("openai-codex")
    target = data / f"runtime-{sdk_version}-{sys.platform}"
    async with _install_lock:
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
