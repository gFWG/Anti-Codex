import sys
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin" / "scripts"))
import launch as launcher


class Launcher(unittest.TestCase):
    def test_main_uses_plugin_data_and_locked_worker_environment(self):
        from types import SimpleNamespace

        root = Path("test-plugin").resolve()
        data = Path("test-data").resolve()
        real_os = launcher.os
        for fake_os_name in ("nt", "posix"):
            with self.subTest(os_name=fake_os_name):
                proxy_os = SimpleNamespace(
                    name=fake_os_name,
                    environ={"PLUGIN_ROOT": str(root), "PLUGIN_DATA": str(data)},
                    pathsep=real_os.pathsep,
                    access=real_os.access,
                    execve=lambda *a, **kw: None,
                )
                with patch.object(launcher, "os", proxy_os), \
                     patch.object(Path, "mkdir"), \
                     patch.object(launcher.shutil, "which", return_value="/opt/homebrew/bin/uv"), \
                     patch.object(launcher.subprocess, "run") as sync, \
                     patch.object(launcher.subprocess, "call", return_value=0) as server_call, \
                     patch.object(proxy_os, "execve") as server_exec, \
                     patch.object(launcher, "probe_compatible_cli", return_value=(None, "")):
                    if fake_os_name == "nt":
                        self.assertEqual(launcher.main(), 0)
                        launch_argv = server_call.call_args.args[0]
                        launch_env = server_call.call_args.kwargs["env"]
                        server_exec.assert_not_called()
                        expected_python = data / "venv" / "Scripts/python.exe"
                    else:
                        self.assertIsNone(launcher.main())
                        launch_argv = server_exec.call_args.args[1]
                        launch_env = server_exec.call_args.args[2]
                        server_call.assert_not_called()
                        expected_python = data / "venv" / "bin/python"
                args = sync.call_args.args[0]
                self.assertEqual(args[:4], ["/opt/homebrew/bin/uv", "sync", "--locked", "--project"])
                self.assertIn("--no-install-package", args)
                self.assertEqual(sync.call_args.kwargs["env"]["PLUGIN_DATA"], str(data))
                self.assertEqual(sync.call_args.kwargs["env"]["UV_PROJECT_ENVIRONMENT"], str(data / "venv"))
                self.assertEqual(sync.call_args.kwargs["env"]["CODEX_WORKER_UV"], "/opt/homebrew/bin/uv")
                self.assertEqual(launch_argv, [str(expected_python), "-I", "-m", "codex_worker.server"])
                self.assertEqual(launch_env["CODEX_WORKER_CLI"], "")
                self.assertEqual(launch_env["CODEX_WORKER_SESSION_SOURCE"], "")
                self.assertEqual(launch_env["CODEX_WORKER_UV"], "/opt/homebrew/bin/uv")

    def test_augmented_path_on_darwin_appends_without_overriding(self):
        fake_home = Path("/Users/tester")
        existing = "/custom/bin:/opt/homebrew/bin:/usr/bin"
        with patch.object(launcher.sys, "platform", "darwin"), \
             patch.object(launcher.os, "pathsep", ":"), \
             patch.object(Path, "home", return_value=fake_home):
            parts = launcher._augmented_path(existing).split(":")
        self.assertEqual(parts[:3], ["/custom/bin", "/opt/homebrew/bin", "/usr/bin"])
        self.assertEqual(parts.count("/opt/homebrew/bin"), 1)
        for expected in ("/usr/local/bin", str(fake_home / ".local/bin"), str(fake_home / ".cargo/bin")):
            self.assertIn(expected, parts)

    def test_local_candidates_darwin_discovers_codex_app_and_deduplicates_symlinks(self):
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            app_bin = base / "Codex.app/Contents/Resources/codex"
            app_bin.parent.mkdir(parents=True)
            app_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            app_bin.chmod(0o755)
            link_bin = base / "codex-link"
            link_bin.symlink_to(app_bin)

            user_app = base / "home/Applications/Codex.app/Contents/Resources/codex"
            user_app.parent.mkdir(parents=True)
            user_app.write_text("#!/bin/sh\n", encoding="utf-8")
            user_app.chmod(0o755)

            real_is_file = Path.is_file
            real_access = launcher.os.access

            def fake_is_file(self):
                if self == Path("/Applications/Codex.app/Contents/Resources/codex"):
                    return real_is_file(app_bin)
                return real_is_file(self)

            def fake_access(path, mode):
                if Path(path) == Path("/Applications/Codex.app/Contents/Resources/codex"):
                    return real_access(app_bin, mode)
                return real_access(path, mode)

            def fake_dedup(path):
                if Path(path) == Path("/Applications/Codex.app/Contents/Resources/codex"):
                    return app_bin.resolve()
                return Path(path).resolve()

            with patch.object(launcher.os, "name", "posix"), \
                 patch.object(launcher.sys, "platform", "darwin"), \
                 patch.object(launcher.shutil, "which", return_value=str(link_bin)), \
                 patch.object(Path, "home", return_value=base / "home"), \
                 patch.object(Path, "is_file", fake_is_file), \
                 patch.object(launcher.os, "access", side_effect=fake_access), \
                 patch.object(launcher, "_dedup_key", side_effect=fake_dedup):
                found = list(launcher.local_candidates(search_path="/custom/bin"))
            self.assertEqual(found, [str(link_bin), str(user_app)])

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
                    self.assertEqual(launcher.probe_compatible_cli("python", {}), ("desktop-cli", "exec"))

    def test_no_local_candidate(self):
        with patch.object(launcher, "local_candidates", return_value=[]):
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
