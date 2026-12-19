"""Select the SDK runtime without installing its platform wheel at MCP startup."""
import asyncio
from concurrent.futures import Future
from contextlib import asynccontextmanager
from contextvars import ContextVar
from importlib.metadata import version
import os
from pathlib import Path
import platform
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading

import openai_codex.client as sdk_client
from openai_codex import ApprovalMode, AsyncCodex, CodexConfig, Sandbox
from openai_codex.async_client import AsyncCodexClient
from openai_codex.errors import TransportClosedError

from . import lifecycle


def _env_with_path_dir(path_dir: Path) -> dict[str, str]:
    env = os.environ.copy()
    if os.name == "nt":
        matching_keys = [key for key in env if key.upper() == "PATH"]
        path_key = "Path" if "Path" in matching_keys else (matching_keys[-1] if matching_keys else "PATH")
        for key in matching_keys:
            if key != path_key:
                env.pop(key)
    else:
        path_key = "PATH"
    value = str(path_dir)
    existing = [entry for entry in env.get(path_key, "").split(os.pathsep) if entry and entry != value]
    env[path_key] = os.pathsep.join([value, *existing])
    return env


def config(cwd):
    cli = os.environ.get("CODEX_WORKER_CLI") or None
    overrides = ("features.prefer_mxc=true",) if os.name == "nt" else ()
    session_source = os.environ.get("CODEX_WORKER_SESSION_SOURCE", "").strip()

    if not session_source:
        return CodexConfig(
            cwd=str(cwd),
            codex_bin=cli,
            config_overrides=overrides,
        )

    if cli is not None:
        codex_bin = cli
        extra_env = None
    else:
        try:
            from codex_cli_bin import bundled_codex_path
        except ImportError:
            return CodexConfig(
                cwd=str(cwd),
                codex_bin=None,
                config_overrides=overrides,
            )
        codex_bin = str(bundled_codex_path())
        try:
            from codex_cli_bin import bundled_path_dir
        except ImportError:
            path_dir = None
        else:
            path_dir = bundled_path_dir()
        extra_env = _env_with_path_dir(path_dir) if path_dir is not None else None

    launch_args = (
        codex_bin,
        *(arg for kv in overrides for arg in ("--config", kv)),
        "app-server",
        "--listen",
        "stdio://",
        "--session-source",
        session_source,
    )
    return CodexConfig(
        cwd=str(cwd),
        launch_args_override=launch_args,
        env=extra_env,
    )


_install_lock = asyncio.Lock()
PREPARE_TIMEOUT = 900


def runtime_dir_name(sdk_version: str | None = None) -> str:
    resolved_version = sdk_version or version("openai-codex")
    arch = (platform.machine() or "unknown").lower()
    return f"runtime-{resolved_version}-{sys.platform}-{arch}"


def _wake_late_waiters(client):
    # SDK 0.175.0 broadcasts a reader failure only once. A concurrent RPC
    # can register after that broadcast and write to a still-open stdin.
    # Once close has disabled further writes, wake these late waiters too.
    if isinstance(client, AsyncCodex):
        client = client._client
    if isinstance(client, AsyncCodexClient):
        client._sync._router.fail_all(TransportClosedError("Codex client closed"))


CLOSE_TIMEOUT = 5
KILL_WAIT_SEC = 5
ENTRY_CLEANUP_TIMEOUT = 30
_launch = ContextVar("codex_launch", default=None)


if os.name == "nt":
    import ctypes as ct
    from ctypes import wintypes as wt

    class _BasicLimits(ct.Structure):
        _fields_ = [
            ("process_time", ct.c_longlong), ("job_time", ct.c_longlong),
            ("flags", wt.DWORD), ("minimum", ct.c_size_t), ("maximum", ct.c_size_t),
            ("active", wt.DWORD), ("affinity", ct.c_size_t),
            ("priority", wt.DWORD), ("scheduling", wt.DWORD),
        ]

    class _ExtendedLimits(ct.Structure):
        _fields_ = [("basic", _BasicLimits), ("io", ct.c_ulonglong * 6),
                    ("memory", ct.c_size_t * 4)]

    _kernel = ct.WinDLL("kernel32", use_last_error=True)
    _kernel.CreateJobObjectW.restype = wt.HANDLE
    _kernel.CreateJobObjectW.argtypes = [wt.LPVOID, wt.LPCWSTR]
    _kernel.SetInformationJobObject.argtypes = [wt.HANDLE, ct.c_int, wt.LPVOID, wt.DWORD]
    _kernel.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
    _kernel.TerminateJobObject.argtypes = [wt.HANDLE, wt.UINT]
    _kernel.CloseHandle.argtypes = [wt.HANDLE]

    def _assign_job(proc):
        job = _kernel.CreateJobObjectW(None, None)
        if not job:
            raise ct.WinError(ct.get_last_error())
        limits = _ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not (_kernel.SetInformationJobObject(job, 9, ct.byref(limits), ct.sizeof(limits))
                and _kernel.AssignProcessToJobObject(job, proc._handle)):
            error = ct.WinError(ct.get_last_error())
            _kernel.CloseHandle(job)
            raise error
        proc._codex_job = job
        proc._codex_tree_failed = False


class _SubprocessShim:
    _codex_managed = True

    def __getattr__(self, name):
        return getattr(subprocess, name)

    def Popen(self, *args, **kwargs):
        if os.name != "nt":
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(*args, **kwargs)
        if os.name == "nt":
            try:
                _assign_job(proc)
            except Exception:
                # No Job Object was attached, so parent exit alone is insufficient.
                launch = _launch.get()
                if launch is not None:
                    launch.unmanaged = True
                proc.kill()
                proc.wait(timeout=KILL_WAIT_SEC)
                raise
        # asyncio.to_thread propagates this context even if SDK entry later
        # fails and clears _proc before the caller can observe it.
        launch = _launch.get()
        if launch is not None:
            launch.proc = proc
            if launch.expired:
                kill_process_tree(proc)
        return proc


if not getattr(sdk_client.subprocess, "_codex_managed", False):
    sdk_client.subprocess = _SubprocessShim()


def _process(client):
    low = getattr(client, "_client", client)
    return getattr(getattr(low, "_sync", low), "_proc", None)


_tree_lock = threading.Lock()


def kill_process_tree(sync_client_or_proc):
    proc = sync_client_or_proc
    if not hasattr(proc, "pid"):
        proc = _process(proc)
    if proc is None:
        return
    # A stalled wait must never serialize cleanup of unrelated processes.
    with _tree_lock:
        lock = vars(proc).setdefault("_codex_tree_lock", threading.Lock())
    with lock:
        if getattr(proc, "_codex_killed", False) is True:
            return
        failure = None
        if os.name == "nt":
            job = getattr(proc, "_codex_job", None)
            if job:
                try:
                    if not _kernel.TerminateJobObject(job, 1):
                        failure = ct.WinError(ct.get_last_error())
                        proc._codex_tree_failed = True
                        proc.kill()
                finally:
                    if _kernel.CloseHandle(job):
                        proc._codex_job = None
                    else:
                        failure = ct.WinError(ct.get_last_error())
            else:
                if getattr(proc, "_codex_tree_failed", False) is True:
                    failure = RuntimeError("Previous Job Object termination failed")
                proc.kill()
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError as exc:
                failure = exc
                proc.kill()
        proc.wait(timeout=KILL_WAIT_SEC)
        if proc.poll() is None:
            raise RuntimeError("Codex process still running after kill")
        # A successful parent-only fallback cannot certify descendant exit.
        if failure is not None:
            raise RuntimeError(f"Codex tree termination failed: {failure}") from failure
        proc._codex_killed = True


def _mark_failure(message):
    flag = lifecycle.cleanup_failed.get()
    if flag is not None:
        flag.set()
    print(f"Warning: {message}", file=sys.stderr)


async def _terminate(proc):
    try:
        async with asyncio.timeout(CLOSE_TIMEOUT + KILL_WAIT_SEC):
            await asyncio.shield(_kill_async(proc))
    except Exception as exc:
        _mark_failure(f"Cannot confirm Codex tree exit: {exc!r}")
        raise RuntimeError("Cannot confirm Codex tree exit") from exc


def _kill_async(proc):
    # Never queue the kill behind blocked SDK writes in the default executor.
    future = Future()

    def run():
        if future.set_running_or_notify_cancel():
            try:
                future.set_result(kill_process_tree(proc))
            except Exception as exc:
                future.set_exception(exc)

    threading.Thread(target=run, daemon=True).start()
    result = asyncio.wrap_future(future)
    result.add_done_callback(_observe)
    return result


class _Launch:
    unmanaged = False
    proc = None
    expired = False


def _observe(task):
    if not task.cancelled() and task.exception() is not None:
        print(f"Warning: Codex cleanup failed: {task.exception()}", file=sys.stderr)


async def _close(client, launch, *, entered):
    proc = launch.proc or _process(client)
    # Both SDK __aexit__ implementations dispatch sync.close via to_thread.
    operation = client.__aexit__(None, None, None) if entered else client.close()
    closing = asyncio.create_task(operation)
    try:
        await asyncio.wait({closing}, timeout=CLOSE_TIMEOUT)
        if proc is not None:
            await _terminate(proc)
        if not closing.done():
            await asyncio.wait({closing}, timeout=CLOSE_TIMEOUT)
        if closing.done():
            closing.result()
        else:
            print("Warning: Codex close timed out after tree cleanup", file=sys.stderr)
    finally:
        if not closing.done():
            closing.add_done_callback(_observe)
        _wake_late_waiters(client)


async def _finish_cleanup(operation):
    cleanup = asyncio.create_task(operation)
    cancelled = False
    loop = asyncio.get_running_loop()
    deadline = loop.time() + ENTRY_CLEANUP_TIMEOUT + 2 * CLOSE_TIMEOUT + KILL_WAIT_SEC
    while not cleanup.done():
        remaining = deadline - loop.time()
        if remaining <= 0:
            cleanup.add_done_callback(_observe)
            cleanup.cancel()
            _mark_failure("Codex cleanup deadline exceeded")
            raise RuntimeError("Codex cleanup deadline exceeded")
        try:
            await asyncio.wait({cleanup}, timeout=remaining)
        except asyncio.CancelledError:
            cancelled = True
    cleanup.result()
    if cancelled:
        raise asyncio.CancelledError


def harden_client(client):
    low = getattr(client, "_client", client)
    sync = getattr(low, "_sync", low)

    def deny(method, params):
        if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            # SDK 0.175.0 omits the approval decision enums. Use the app-server
            # wire decision, distinct from the execution status "declined".
            return {"decision": "decline"}
        return {}

    sync._approval_handler = deny


@asynccontextmanager
async def owned_client(client, *, entry_timeout=None):
    harden_client(client)
    launch = _Launch()
    token = _launch.set(launch)
    try:
        entry = asyncio.create_task(client.__aenter__())
    finally:
        _launch.reset(token)

    async def finish_entry():
        if launch.unmanaged:
            _mark_failure("Codex process could not be assigned to a Job Object")
        entered = not entry.cancelled() and entry.exception() is None
        if entered or launch.proc is not None or _process(client) is not None:
            await _close(client, launch, entered=entered)

    def late_entry(_):
        asyncio.create_task(finish_entry()).add_done_callback(_observe)

    async def close_after_entry():
        try:
            async with asyncio.timeout(ENTRY_CLEANUP_TIMEOUT):
                while not entry.done():
                    await asyncio.wait({entry}, timeout=0.25)
                    if not entry.done() and hasattr(client, "close"):
                        await _close(client, launch, entered=False)
                await finish_entry()
        except TimeoutError:
            launch.expired = True
            entry.add_done_callback(late_entry)
            _mark_failure("Codex entry cleanup timed out")
            proc = launch.proc or _process(client)
            if proc is not None:
                await _terminate(proc)
            _wake_late_waiters(client)

    try:
        async with asyncio.timeout(entry_timeout):
            entered = await asyncio.shield(entry)
    except (asyncio.CancelledError, Exception):
        await _finish_cleanup(close_after_entry())
        raise
    try:
        yield entered
    finally:
        await _finish_cleanup(_close(client, launch, entered=True))


async def prepare_runtime():
    if os.environ.get("CODEX_WORKER_CLI"):
        return
    try:
        async with asyncio.timeout(PREPARE_TIMEOUT), _install_lock:
            await _install_runtime()
    except TimeoutError as exc:
        raise RuntimeError("准备 Codex 运行环境超时。") from exc


async def _install_runtime():
    data = Path(os.environ["PLUGIN_DATA"])
    sdk_version = version("openai-codex")
    target = data / runtime_dir_name(sdk_version)
    if not target.is_dir():
        # Publish the complete wheel at once, including when another host
        # starts concurrently. An interrupted install never becomes visible.
        with TemporaryDirectory(prefix="install-", dir=data, ignore_cleanup_errors=True) as temp:
            staged = Path(temp) / "site"
            uv_bin = os.environ.get("CODEX_WORKER_UV") or shutil.which("uv") or "uv"
            proc = await asyncio.create_subprocess_exec(
                uv_bin, "pip", "install", "--python", sys.executable, "--target", str(staged),
                "--no-deps", "--only-binary", ":all:", f"openai-codex-cli-bin=={sdk_version}",
                stdin=asyncio.subprocess.DEVNULL, stdout=sys.stderr, stderr=sys.stderr,
            )
            try:
                if await proc.wait():
                    raise RuntimeError(f"uv could not install Codex runtime {sdk_version}. Check uv's package index and network access, then retry.")
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await asyncio.wait_for(proc.wait(), timeout=5)
            try:
                staged.rename(target)
            except OSError:
                if not target.is_dir():
                    raise
    if str(target) not in sys.path:
        sys.path.insert(0, str(target))


async def check_cli():
    cwd = Path(os.environ["PLUGIN_DATA"]) / "check"
    cwd.mkdir(exist_ok=True)
    async with owned_client(AsyncCodex(config(cwd))) as client:
        thread = await client.thread_start(cwd=str(cwd), sandbox=Sandbox.read_only,
                                           approval_mode=ApprovalMode.deny_all, ephemeral=True)
        if not thread.id:
            raise RuntimeError("Local CLI did not return a thread ID")


def _entry_size(path: Path) -> int:
    if path.is_symlink():
        return 0
    if path.is_file():
        return path.stat().st_size
    total = 0
    for root, _, filenames in os.walk(path, followlinks=False):
        root_path = Path(root)
        for name in filenames:
            try:
                candidate = root_path / name
                if not candidate.is_symlink():
                    total += candidate.stat().st_size
            except OSError:
                pass
    return total


def clear_local_cache() -> dict[str, int]:
    """Safely remove stale runtime/temp/corrupt cache entries under PLUGIN_DATA."""
    raw = os.environ.get("PLUGIN_DATA")
    if not isinstance(raw, str) or not raw.strip():
        return {"removed_files": 0, "freed_bytes": 0}
    data = Path(raw.strip())
    if not data.is_dir():
        return {"removed_files": 0, "freed_bytes": 0}
    try:
        current_runtime = runtime_dir_name()
    except Exception:
        current_runtime = None

    removed_files = 0
    freed_bytes = 0
    for entry in data.iterdir():
        name = entry.name
        if name in ("venv", "state.lock", "state.db", "state.db-wal", "state.db-shm", "state.db-journal", current_runtime):
            continue
        should_remove = False
        try:
            is_dir = entry.is_dir() and not entry.is_symlink()
            is_file = entry.is_file() and not entry.is_symlink()
        except OSError:
            continue
        if is_dir:
            if name == "check":
                should_remove = True
            elif name.startswith("runtime-") and current_runtime is not None and name != current_runtime:
                should_remove = True
            elif name.startswith("install-") and not _install_lock.locked():
                should_remove = True
        elif is_file and name.startswith("state.db.corrupt-"):
            should_remove = True

        if not should_remove:
            continue
        try:
            size = _entry_size(entry)
            if is_dir:
                shutil.rmtree(entry)
            else:
                entry.unlink()
            removed_files += 1
            freed_bytes += size
        except OSError:
            pass
    return {"removed_files": removed_files, "freed_bytes": freed_bytes}


if __name__ == "__main__":
    asyncio.run(check_cli())
