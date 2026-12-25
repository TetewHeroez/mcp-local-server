import asyncio
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from tools.system import node_cmd


class NodeCmdTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name).resolve()
        self.rw_dir = self.root / "rw_project"
        self.ro_dir = self.root / "ro_project"
        self.outside_dir = self.root.parent / f"outside_{self.root.name}"
        self.rw_dir.mkdir()
        self.ro_dir.mkdir()

        self.patches = [
            patch("tools.system.node_cmd.get_allowed_dirs", return_value=[self.root]),
            patch("security.get_allowed_dirs", return_value=[self.root]),
            patch("security.is_path_read_only", side_effect=self._is_read_only),
        ]
        for context in self.patches:
            context.start()
            self.addCleanup(context.stop)

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def _is_read_only(self, path: Path) -> bool:
        resolved = path.expanduser().resolve()
        return resolved.is_relative_to(self.ro_dir)

    def _fake_node_resolution(self, tool: str, args: list[str]) -> list[str]:
        return ["C:\\Program Files\\nodejs\\node.exe", f"C:\\fake\\{tool}-cli.js", *args]

    def test_rejects_cwd_outside_allowed_dirs(self) -> None:
        with self.assertRaises(PermissionError):
            node_cmd._run_node_cmd_sync(
                str(self.outside_dir),
                "npm",
                ["install"],
                False,
                None,
            )

    def test_rejects_cwd_in_read_only_dir(self) -> None:
        with self.assertRaises(PermissionError):
            node_cmd._run_node_cmd_sync(
                str(self.ro_dir),
                "npm",
                ["install"],
                False,
                None,
            )

    def test_rejects_sensitive_and_git_metadata_cwd(self) -> None:
        secrets_dir = self.rw_dir / "secrets"
        secrets_dir.mkdir()
        git_dir = self.rw_dir / ".git"
        git_dir.mkdir()

        with self.assertRaises(PermissionError):
            node_cmd._validate_cwd(str(secrets_dir))

        with self.assertRaises(PermissionError):
            node_cmd._validate_cwd(str(git_dir))

    def test_rejects_symlink_escape_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as external_tmp:
            external = Path(external_tmp).resolve()
            link = self.rw_dir / "escape_link"
            try:
                os.symlink(external, link, target_is_directory=True)
            except OSError:
                self.skipTest("OS does not permit creating symlinks without elevation.")
            with self.assertRaises(PermissionError):
                node_cmd._validate_cwd(str(link))

    def test_rejects_all_shell_metacharacters(self) -> None:
        forbidden = ("&", "|", ";", "<", ">", "^", "%", "!", "`", "$", "\r", "\n", "\x00", '"', "'")
        for char in forbidden:
            with self.subTest(char=repr(char)):
                with self.assertRaises(ValueError):
                    node_cmd._validate_args("npm", ["install", f"pkg{char}evil"], self.rw_dir)

    def test_rejects_path_traversal_and_escaping_absolute_paths(self) -> None:
        outside_abs = str(self.ro_dir / "other")
        bad_args = [
            "..",
            "../secret",
            "..\\secret",
            "packages/../other",
            "--prefix=../other",
            "file:../local",
            "/etc/passwd",
            "\\Windows\\System32",
            "C:\\Windows\\System32",
            "C:relative",
            "~/.ssh/id_rsa",
            outside_abs,
            f"--prefix={outside_abs}",
        ]
        for bad in bad_args:
            with self.subTest(arg=bad):
                with self.assertRaises((ValueError, PermissionError)):
                    node_cmd._validate_args("npm", ["install", bad], self.rw_dir)

    def test_allows_safe_args_and_in_cwd_paths(self) -> None:
        subpkg = self.rw_dir / "packages" / "web"
        args = ["install", "@types/node", "--save-dev", "file:./local-pkg", f"--prefix={subpkg}"]
        validated = node_cmd._validate_args("npm", args, self.rw_dir)
        self.assertEqual(validated, args)

    def test_npm_and_pnpm_subcommand_allowlist_and_blocklist(self) -> None:
        allowed = (
            "install",
            "i",
            "add",
            "remove",
            "uninstall",
            "ci",
            "run",
            "list",
            "ls",
            "outdated",
            "audit",
            "init",
        )
        forbidden = (
            "exec",
            "eval",
            "publish",
            "login",
            "token",
            "config",
            "set",
            "org",
            "owner",
            "access",
        )
        for tool in ("npm", "pnpm"):
            for sub in allowed:
                with self.subTest(tool=tool, allowed=sub):
                    self.assertEqual(node_cmd._validate_args(tool, [sub], self.rw_dir), [sub])
            for sub in forbidden:
                with self.subTest(tool=tool, forbidden=sub):
                    with self.assertRaises(PermissionError):
                        node_cmd._validate_args(tool, [sub], self.rw_dir)
            for other in ("link", "unpublish", "--prefix=sub"):
                with self.subTest(tool=tool, other=other):
                    with self.assertRaises(PermissionError):
                        node_cmd._validate_args(tool, [other], self.rw_dir)

    def test_npx_rejects_arbitrary_code_flags(self) -> None:
        bad_flags = (
            "-c",
            "--call",
            "--call=echo",
            "-e",
            "--eval",
            "--eval=1",
            "--shell",
            "--shell=bash",
            "--node-arg",
            "--node-arg=--inspect",
        )
        for flag in bad_flags:
            with self.subTest(flag=flag):
                with self.assertRaises(PermissionError):
                    node_cmd._validate_args("npx", ["some-tool", flag], self.rw_dir)

        self.assertEqual(
            node_cmd._validate_args("npx", ["tsc", "--noEmit"], self.rw_dir),
            ["tsc", "--noEmit"],
        )

    def test_empty_args_and_invalid_tool_and_timeout_rejected(self) -> None:
        with self.assertRaises(ValueError):
            node_cmd._run_node_cmd_sync(str(self.rw_dir), "node", ["index.js"], False, None)
        with self.assertRaises(ValueError):
            node_cmd._run_node_cmd_sync(str(self.rw_dir), "npm", [], False, None)
        for bad_timeout in (0, -5, 301, True, "10"):
            with self.subTest(timeout=bad_timeout):
                with self.assertRaises(ValueError):
                    node_cmd._run_node_cmd_sync(
                        str(self.rw_dir),
                        "npm",
                        ["list"],
                        False,
                        bad_timeout,  # type: ignore[arg-type]
                    )

    def test_resolves_js_entrypoint_via_node_when_available(self) -> None:
        fake_root = self.root / "nodejs"
        npm_bin = fake_root / "node_modules" / "npm" / "bin"
        npm_bin.mkdir(parents=True)
        node_exe = fake_root / "node.exe"
        npm_cli = npm_bin / "npm-cli.js"
        npx_cli = npm_bin / "npx-cli.js"
        node_exe.write_text("", encoding="utf-8")
        npm_cli.write_text("", encoding="utf-8")
        npx_cli.write_text("", encoding="utf-8")

        def fake_which(name: str) -> str | None:
            if name == "node":
                return str(node_exe)
            if name == "npm":
                return str(fake_root / "npm.cmd")
            if name == "npx":
                return str(fake_root / "npx.cmd")
            return None

        with patch("tools.system.node_cmd.shutil.which", side_effect=fake_which):
            npm_cmd = node_cmd._resolve_node_command("npm", ["install", "zod"])
            npx_cmd = node_cmd._resolve_node_command("npx", ["tsc", "--noEmit"])

        self.assertEqual(npm_cmd, [str(node_exe.resolve()), str(npm_cli.resolve()), "install", "zod"])
        self.assertEqual(npx_cmd, [str(node_exe.resolve()), str(npx_cli.resolve()), "tsc", "--noEmit"])

    def test_resolves_pnpm_mjs_via_node_when_available(self) -> None:
        fake_node_dir = self.root / "node_dir"
        fake_node_dir.mkdir()
        node_exe = fake_node_dir / "node.exe"
        node_exe.write_text("", encoding="utf-8")

        fake_global = self.root / "global_npm"
        pnpm_bin = fake_global / "node_modules" / "pnpm" / "bin"
        pnpm_bin.mkdir(parents=True)
        pnpm_mjs = pnpm_bin / "pnpm.mjs"
        pnpm_mjs.write_text("", encoding="utf-8")

        def fake_which(name: str) -> str | None:
            if name == "node":
                return str(node_exe)
            if name == "pnpm":
                return str(fake_global / "pnpm.cmd")
            return None

        with patch("tools.system.node_cmd.shutil.which", side_effect=fake_which):
            cmd = node_cmd._resolve_node_command("pnpm", ["add", "zod"])

        self.assertEqual(cmd, [str(node_exe.resolve()), str(pnpm_mjs.resolve()), "add", "zod"])

    def test_confirm_false_returns_preview_without_spawning(self) -> None:
        with (
            patch("tools.system.node_cmd._resolve_node_command", side_effect=self._fake_node_resolution),
            patch("tools.system.node_cmd.subprocess.Popen") as popen_mock,
        ):
            result = node_cmd._run_node_cmd_sync(
                str(self.rw_dir),
                "npm",
                ["install", "zod"],
                False,
                None,
            )

        popen_mock.assert_not_called()
        self.assertFalse(result["confirmed"])
        self.assertFalse(result["executed"])
        self.assertEqual(result["cwd"], str(self.rw_dir))
        self.assertEqual(result["timeout_seconds"], 120)
        self.assertEqual(
            result["resolved_command"],
            ["C:\\Program Files\\nodejs\\node.exe", "C:\\fake\\npm-cli.js", "install", "zod"],
        )

    def test_confirm_true_runs_mocked_subprocess_with_bounded_output_and_sanitized_env(self) -> None:
        fake_process = MagicMock()
        fake_process.pid = 43210
        fake_process.returncode = 0
        fake_process.communicate.return_value = ("x" * 16000, "warn")

        secret_env = {
            "PATH": "C:\\Windows\\System32",
            "SYSTEMROOT": "C:\\Windows",
            "COMSPEC": "C:\\Windows\\System32\\cmd.exe",
            "TEMP": "C:\\Temp",
            "TMP": "C:\\Temp",
            "USERPROFILE": "C:\\Users\\test",
            "APPDATA": "C:\\Users\\test\\AppData\\Roaming",
            "LOCALAPPDATA": "C:\\Users\\test\\AppData\\Local",
            "HOMEDRIVE": "C:",
            "HOMEPATH": "\\Users\\test",
            "MCP_PATH": "/secret-mcp",
            "ALLOWED_DIRS": "D:\\secret",
            "READ_ONLY_DIRS": "D:\\ro",
            "API_SECRET_KEY": "super-secret-value",
        }

        with (
            patch.dict(os.environ, secret_env, clear=True),
            patch("tools.system.node_cmd._resolve_node_command", side_effect=self._fake_node_resolution),
            patch("tools.system.node_cmd.subprocess.Popen", return_value=fake_process) as popen_mock,
        ):
            result = asyncio.run(
                node_cmd.run_node_cmd(
                    str(self.rw_dir),
                    "npm",
                    ["list"],
                    confirm=True,
                    timeout_seconds=30,
                )
            )

        popen_mock.assert_called_once()
        _, kwargs = popen_mock.call_args
        self.assertFalse(kwargs["shell"])
        self.assertEqual(kwargs["cwd"], self.rw_dir)
        passed_env = kwargs["env"]
        self.assertEqual(passed_env["CI"], "true")
        self.assertEqual(passed_env["npm_config_yes"], "true")
        self.assertEqual(passed_env["NO_COLOR"], "1")
        for leaked in ("MCP_PATH", "ALLOWED_DIRS", "READ_ONLY_DIRS", "API_SECRET_KEY"):
            self.assertNotIn(leaked, passed_env)
        for kept in node_cmd._ALLOWED_ENV_VARS:
            self.assertIn(kept, passed_env)

        self.assertTrue(result["confirmed"])
        self.assertTrue(result["executed"])
        self.assertFalse(result["timed_out"])
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(len(result["stdout"]), 15000)
        self.assertEqual(result["stderr"], "warn")
        self.assertTrue(result["truncated"])
        self.assertIsInstance(result["duration_seconds"], float)

    def test_timeout_terminates_process_tree(self) -> None:
        fake_process = MagicMock()
        fake_process.pid = 54321
        fake_process.returncode = -1
        fake_process.communicate.side_effect = [
            subprocess.TimeoutExpired(cmd="node", timeout=1),
            ("partial stdout", "partial stderr"),
        ]

        with (
            patch("tools.system.node_cmd._resolve_node_command", side_effect=self._fake_node_resolution),
            patch("tools.system.node_cmd.subprocess.Popen", return_value=fake_process),
            patch("tools.system.node_cmd.terminate_process_tree_by_pid") as terminate_mock,
        ):
            result = node_cmd._run_node_cmd_sync(
                str(self.rw_dir),
                "npm",
                ["install"],
                True,
                1,
            )

        terminate_mock.assert_called_once_with(54321)
        self.assertTrue(result["timed_out"])
        self.assertTrue(result["executed"])
        self.assertEqual(result["stdout"], "partial stdout")
        self.assertEqual(result["stderr"], "partial stderr")

    def test_sanitized_environment_excludes_server_secrets(self) -> None:
        with patch.dict(
            os.environ,
            {
                "PATH": "C:\\bin",
                "MCP_PATH": "/internal",
                "MCP_ALLOWED_HOSTS": "example.com",
                "CUSTOM_SECRET": "do-not-leak",
            },
            clear=True,
        ):
            env = node_cmd._sanitized_node_environment()

        self.assertEqual(env["PATH"], "C:\\bin")
        self.assertEqual(env["CI"], "true")
        self.assertEqual(env["npm_config_yes"], "true")
        self.assertEqual(env["NO_COLOR"], "1")
        self.assertNotIn("MCP_PATH", env)
        self.assertNotIn("MCP_ALLOWED_HOSTS", env)
        self.assertNotIn("CUSTOM_SECRET", env)


if __name__ == "__main__":
    unittest.main()
