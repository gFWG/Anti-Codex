import sys
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin" / "scripts"))
import launch as launcher


class Launcher(unittest.TestCase):
    def test_main_uses_plugin_data_and_locked_worker_environment(self):
        root = Path("test-plugin").resolve()
        data = Path("test-data").resolve()
        with patch.dict(launcher.os.environ, {"PLUGIN_ROOT": str(root), "PLUGIN_DATA": str(data)}), \
             patch.object(Path, "mkdir"), \
             patch.object(launcher.shutil, "which", return_value="uv"), \
             patch.object(launcher.subprocess, "run") as sync, \
             patch.object(launcher.subprocess, "call", return_value=0) as server, \
             patch.object(launcher, "find_compatible_cli", return_value=None):
            self.assertEqual(launcher.main(), 0)
        args = sync.call_args.args[0]
        self.assertEqual(args[:4], ["uv", "sync", "--locked", "--project"])
        self.assertIn("--no-install-package", args)
        self.assertEqual(sync.call_args.kwargs["env"]["PLUGIN_DATA"], str(data))
        self.assertEqual(sync.call_args.kwargs["env"]["UV_PROJECT_ENVIRONMENT"], str(data / "venv"))
        self.assertEqual(server.call_args.args[0][-2:], ["-m", "codex_worker.server"])
        self.assertEqual(server.call_args.kwargs["env"]["CODEX_WORKER_CLI"], "")

    def test_try_desktop_before_downloading(self):
        for version, handshake in [("0.140.0", 0), ("0.175.0", 1)]:
            with self.subTest(path_version=version, handshake=handshake):
                def run(argv, **kw):
                    if argv[-1] == "--version":
                        v = version if argv[0] == "path-cli" else "0.174.0-alpha.17"
                        return CompletedProcess(argv, 0, "codex-cli " + v)
                    code = handshake if kw["env"]["CODEX_WORKER_CLI"] == "path-cli" else 0
                    return CompletedProcess(argv, code)

                with patch.object(launcher, "local_candidates", return_value=["path-cli", "desktop-cli"]), \
                     patch.object(launcher.subprocess, "run", side_effect=run):
                    self.assertEqual(launcher.find_compatible_cli("python", {}), "desktop-cli")

    def test_no_local_candidate(self):
        with patch.object(launcher, "local_candidates", return_value=[]):
            self.assertIsNone(launcher.find_compatible_cli("python", {}))


if __name__ == "__main__":
    unittest.main()
