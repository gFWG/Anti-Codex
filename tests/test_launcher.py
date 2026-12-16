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
             patch.object(launcher, "probe_compatible_cli", return_value=(None, "")):
            self.assertEqual(launcher.main(), 0)
        args = sync.call_args.args[0]
        self.assertEqual(args[:4], ["uv", "sync", "--locked", "--project"])
        self.assertIn("--no-install-package", args)
        self.assertEqual(sync.call_args.kwargs["env"]["PLUGIN_DATA"], str(data))
        self.assertEqual(sync.call_args.kwargs["env"]["UV_PROJECT_ENVIRONMENT"], str(data / "venv"))
        self.assertEqual(server.call_args.args[0][-2:], ["-m", "codex_worker.server"])
        self.assertEqual(server.call_args.kwargs["env"]["CODEX_WORKER_CLI"], "")
        self.assertEqual(server.call_args.kwargs["env"]["CODEX_WORKER_SESSION_SOURCE"], "")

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
            self.assertEqual(launcher.probe_compatible_cli("python", {}), (None, ""))

    def test_probe_compatible_cli_prefers_exec_and_falls_back(self):
        seen_sources = []

        def run(argv, **kw):
            if argv[-1] == "--version":
                return CompletedProcess(argv, 0, "codex-cli 0.160.0")
            src = kw["env"]["CODEX_WORKER_SESSION_SOURCE"]
            seen_sources.append(src)
            return CompletedProcess(argv, 0 if src == "" else 2)

        with patch.object(launcher, "local_candidates", return_value=["legacy-cli"]), \
             patch.object(launcher.subprocess, "run", side_effect=run):
            self.assertEqual(launcher.probe_compatible_cli("python", {}), ("legacy-cli", ""))
        self.assertEqual(seen_sources, ["exec", ""])

    def test_runtime_config_session_source_and_bundled_path(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin" / "worker"))
        from types import SimpleNamespace
        from codex_worker import runtime

        # 1. Local CLI with CODEX_WORKER_SESSION_SOURCE=exec uses launch_args_override.
        with patch.dict(runtime.os.environ, {"CODEX_WORKER_CLI": "/usr/bin/codex", "CODEX_WORKER_SESSION_SOURCE": "exec"}, clear=False):
            cfg = runtime.config(Path("/tmp/work"))
        self.assertIsNone(cfg.env)
        self.assertIn("--session-source", cfg.launch_args_override)
        self.assertEqual(cfg.launch_args_override[-2:], ("--session-source", "exec"))

        # 2. Local CLI with empty CODEX_WORKER_SESSION_SOURCE falls back to normal CodexConfig.
        with patch.dict(runtime.os.environ, {"CODEX_WORKER_CLI": "/usr/bin/codex", "CODEX_WORKER_SESSION_SOURCE": ""}, clear=False):
            cfg = runtime.config(Path("/tmp/work"))
        self.assertIsNone(cfg.launch_args_override)
        self.assertEqual(cfg.codex_bin, "/usr/bin/codex")

        # 3. Explicit CODEX_WORKER_SESSION_SOURCE=exec with bundled wheel preserves bundled_path_dir in PATH.
        fake_bin = SimpleNamespace(
            bundled_codex_path=lambda: Path("/opt/wheel/codex"),
            bundled_path_dir=lambda: Path("/opt/wheel/bin"),
        )
        with patch.dict(runtime.os.environ, {"PATH": "/usr/bin", "CODEX_WORKER_SESSION_SOURCE": "exec"}, clear=True), \
             patch.dict(sys.modules, {"codex_cli_bin": fake_bin}):
            cfg = runtime.config(Path("/tmp/work"))
        self.assertEqual(cfg.launch_args_override[0], str(fake_bin.bundled_codex_path()))
        self.assertEqual(cfg.launch_args_override[-2:], ("--session-source", "exec"))
        self.assertEqual(cfg.env["PATH"].split(runtime.os.pathsep)[0], str(fake_bin.bundled_path_dir()))

        # 4. Bundled wheel without CODEX_WORKER_SESSION_SOURCE stays on standard CodexConfig.
        with patch.dict(runtime.os.environ, {"PATH": "/usr/bin"}, clear=True):
            cfg_default = runtime.config(Path("/tmp/work"))
        self.assertIsNone(cfg_default.launch_args_override)
        self.assertIsNone(cfg_default.codex_bin)


if __name__ == "__main__":
    unittest.main()
