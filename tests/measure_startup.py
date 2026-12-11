"""Time two MCP handshakes using the plugin's configured command and a private cache."""
import asyncio
import json
from pathlib import Path
import tempfile
from time import perf_counter
from plugin_stdio import worker_process


async def measure(root, scratch):
    params = worker_process(root, scratch / "data")
    params["env"]["UV_CACHE_DIR"] = str(scratch / "cache")
    start = perf_counter()
    proc = await asyncio.create_subprocess_exec(
        params["command"], *params["args"], cwd=params["cwd"], env=params["env"],
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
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
            raise RuntimeError("Worker exited before MCP initialization")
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
