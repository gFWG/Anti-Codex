import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


def local_candidates():
    candidate = shutil.which("codex")
    if candidate:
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
            if bundled.is_file() and Path(candidate or ".") != bundled:
                yield str(bundled)


def probe_compatible_cli(python, env):
    for candidate in local_candidates():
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


def find_compatible_cli(python, env):
    return probe_compatible_cli(python, env)[0]


def main():
    root = Path(os.environ["PLUGIN_ROOT"]).resolve()
    data = Path(os.environ["PLUGIN_DATA"]).resolve()
    data.mkdir(parents=True, exist_ok=True)
    project = root / "worker"
    env = dict(os.environ, PLUGIN_DATA=str(data), PYTHONUTF8="1")
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("Install uv and expose it on the application PATH")
    venv = data / "venv"
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    env["UV_PROJECT_ENVIRONMENT"] = str(venv)
    subprocess.run([uv, "sync", "--locked", "--project", str(project), "--python", sys.executable,
                    "--no-dev", "--no-editable", "--no-install-package", "openai-codex-cli-bin"],
                   env=env, check=True, stdin=subprocess.DEVNULL, stdout=sys.stderr)
    candidate, session_source = probe_compatible_cli(python, env)
    env["CODEX_WORKER_CLI"] = candidate or ""
    env["CODEX_WORKER_SESSION_SOURCE"] = session_source
    return subprocess.call([str(python), "-I", "-m", "codex_worker.server"], env=env)


if __name__ == "__main__":
    sys.exit(main())
