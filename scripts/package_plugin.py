"""Build an installable Antigravity plugin zip from the checked-in runtime files."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile


def build():
    repo = Path(__file__).resolve().parents[1]
    root = repo / "plugin"
    manifest = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    name = manifest["name"]
    target = repo / "dist" / f"{name}-{manifest['version']}.zip"
    target.parent.mkdir(exist_ok=True)
    paths = ["INSTALL.txt", "plugin.json", "mcp_config.json", "launcher/pyproject.toml", "worker/pyproject.toml",
             "worker/uv.lock", "worker/codex_worker/panel.html", "worker/codex_worker/panel.bundle.js",
             "skills/codex-delegate/SKILL.md"]
    for package in ("launcher/src/codex_worker_launcher", "worker/codex_worker"):
        paths.extend(path.relative_to(root).as_posix() for path in (root / package).glob("*.py"))
    with TemporaryDirectory(dir=target.parent) as tmp:
        staged = Path(tmp) / target.name
        with ZipFile(staged, "w", compression=ZIP_DEFLATED) as archive:
            for rel in sorted(paths):
                archive.write(root / rel, arcname=f"{name}/{rel}")
        staged.replace(target)
    return target


if __name__ == "__main__":
    print(build())
