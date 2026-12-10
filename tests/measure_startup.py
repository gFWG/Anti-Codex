"""Time two uvx-to-MCP handshakes with a private package cache and data directory."""
import asyncio
import json
import os
from pathlib import Path
import tempfile
from time import perf_counter


async def measure(root, scratch):
    data = scratch / "data"
    env = dict(os.environ, UV_CACHE_DIR=str(scratch / "cache"))
    start = perf_counter()
    proc = await asyncio.create_subprocess_exec(
        "uvx", "--python", "3.12", "--from", str(root / "launcher"), "codex-worker",
        str(root), str(data), env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    try:
        request = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "startup-measurement", "version": "1"}}}
        proc.stdin.write(json.dumps(request).encode() + b"\n")
        await proc.stdin.drain()
        async with asyncio.timeout(180):
            while line := await proc.stdout.readline():
                response = json.loads(line)
                if response.get("id") == 1:
                    if "result" not in response:
                        raise RuntimeError(response)
                    elapsed = perf_counter() - start
                    return round(elapsed, 2)
            raise RuntimeError("uvx exited before MCP initialization")
    finally:
        proc.stdin.close()
        await proc.wait()


async def main():
    root = Path(__file__).resolve().parents[1] / "plugin"
    with tempfile.TemporaryDirectory(prefix="worker-startup-") as tmp:
        for label in ("cold", "warm"):
            seconds = await measure(root, Path(tmp))
            print(f"{label}: {seconds:.2f} s", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
