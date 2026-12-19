import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


def _augmented_path(current_path):
    entries = [entry for entry in (current_path or "").split(os.pathsep) if entry]
    if sys.platform == "darwin":
        extra_dirs = (
            "/opt/homebrew/bin",
            "/usr/local/bin",
            str(Path.home() / ".local" / "bin"),
            str(Path.home() / ".cargo" / "bin"),
        )
        for directory in extra_dirs:
            if directory not in entries:
                entries.append(directory)
    return os.pathsep.join(entries)


def _dedup_key(path):
    try:
        return Path(path).resolve()
    except OSError:
        return Path(path)


def local_candidates(search_path=None):
    seen = set()

    def register(path):
        key = _dedup_key(path)
        if key in seen:
            return False
        seen.add(key)
        return True

    candidate = shutil.which("codex", path=search_path)
    if candidate and register(candidate):
        yield candidate
    if os.name == "nt":
        query = "(Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1).InstallLocation"
        try:
            result = subprocess.run(["powershell.exe", "-NoProfile", "-Command", query],
                                    capture_output=True, text=True, timeout=12)
        except (OSError, subprocess.TimeoutExpired):
            return
        if result.stdout.strip():
            bundled = Path(result.stdout.strip()) / "app/resources/codex.exe"
            if bundled.is_file() and register(bundled):
                yield str(bundled)
    elif sys.platform == "darwin":
        for bundled in (
            Path("/Applications/Codex.app/Contents/Resources/codex"),
            Path.home() / "Applications" / "Codex.app" / "Contents" / "Resources" / "codex",
        ):
            if bundled.is_file() and os.access(bundled, os.X_OK) and register(bundled):
                yield str(bundled)


def probe_compatible_cli(python, env):
    for candidate in local_candidates(search_path=env.get("PATH")):
        try:
            version = subprocess.run([candidate, "--version"], capture_output=True, text=True, timeout=6)
            match = re.search(r"codex-cli (\d+)\.(\d+)\.(\d+)", version.stdout)
            if version.returncode or not match or tuple(map(int, match.groups())) < (0, 151, 0):
                continue
            for session_source in ("exec", ""):
                check = subprocess.run(
                    [str(python), "-I", "-m", "codex_worker.runtime"],
                    env=dict(env, CODEX_WORKER_CLI=candidate, CODEX_WORKER_SESSION_SOURCE=session_source),
                    stdin=subprocess.DEVNULL,
                    stdout=sys.stderr,
                    stderr=subprocess.DEVNULL if session_source else None,
                    timeout=20,
                )
                if check.returncode == 0:
                    return candidate, session_source
        except (OSError, subprocess.TimeoutExpired):
            pass
    return None, ""


def main():
    root = Path(os.environ["PLUGIN_ROOT"]).resolve()
    data = Path(os.environ["PLUGIN_DATA"]).resolve()
    data.mkdir(parents=True, exist_ok=True)
    project = root / "worker"
    env = dict(os.environ, PLUGIN_DATA=str(data), PYTHONUTF8="1")
    env["PATH"] = _augmented_path(env.get("PATH"))
    uv = shutil.which("uv", path=env["PATH"])
    if not uv:
        raise RuntimeError("Install uv and expose it on the application PATH")
    env["CODEX_WORKER_UV"] = uv
    venv = data / "venv"
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    env["UV_PROJECT_ENVIRONMENT"] = str(venv)
    subprocess.run([uv, "sync", "--locked", "--project", str(project), "--python", sys.executable,
                    "--no-dev", "--no-editable", "--no-install-package", "openai-codex-cli-bin"],
                   env=env, check=True, stdin=subprocess.DEVNULL, stdout=sys.stderr)
    candidate, session_source = probe_compatible_cli(python, env)
    env["CODEX_WORKER_CLI"] = candidate or ""
    env["CODEX_WORKER_SESSION_SOURCE"] = session_source
    argv = [str(python), "-I", "-m", "codex_worker.server"]
    if os.name == "nt":
        return subprocess.call(argv, env=env)
    os.execve(str(python), argv, env)


if __name__ == "__main__":
    sys.exit(main())
