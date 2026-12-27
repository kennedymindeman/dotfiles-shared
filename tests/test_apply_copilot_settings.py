"""Tests for the hardened Copilot settings installer."""

import contextlib
import importlib.util
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "apply_copilot_settings",
    Path(__file__).resolve().parents[1] / "bin/apply-copilot-settings.py",
)
settings_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(settings_module)


class CopilotSettingsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.settings = self.root / ".copilot/settings.json"
        self.subagents = self.root / "subagents.json"
        self.subagents.write_text(
            json.dumps(
                {
                    "code-review": {"model": "gpt-5.6-sol"},
                    "researcher": {"effortLevel": "xhigh"},
                }
            ),
            encoding="utf-8",
        )

    def apply(self, platform, home, sandbox_enabled=False, copilot_home=None):
        options = {"copilot_home": copilot_home} if copilot_home else {}
        settings_module.apply_settings(
            self.settings,
            self.subagents,
            home,
            platform,
            sandbox_enabled=sandbox_enabled,
            **options,
        )
        return json.loads(self.settings.read_text(encoding="utf-8"))

    def test_applies_strict_defaults_and_preserves_unrelated_settings(self):
        self.settings.parent.mkdir()
        self.settings.write_text(
            json.dumps(
                {
                    "model": "gpt-5.6-sol",
                    "allowedUrls": ["https://docs.github.com"],
                    "disabledMcpServers": ["custom-write-server"],
                    "sandbox": {
                        "userPolicy": {
                            "network": {"proxy": {"url": "http://proxy.example"}},
                            "filesystem": {"deniedPaths": ["/existing/secret"]},
                        }
                    },
                    "subagents": {
                        "agents": {"existing": {"effortLevel": "low"}}
                    },
                }
            ),
            encoding="utf-8",
        )

        result = self.apply("unix", "/Users/tester")

        self.assertEqual(result["model"], "gpt-5.6-sol")
        self.assertEqual(result["allowedUrls"], ["https://docs.github.com"])
        self.assertEqual(
            result["disabledMcpServers"],
            ["custom-write-server", "github-mcp-server"],
        )
        self.assertEqual(result["defaultPermissionMode"], "assisted")
        self.assertTrue(result["experimental"])
        self.assertFalse(result["sandbox"]["enabled"])
        self.assertFalse(result["sandbox"]["sandboxMcpServers"])
        self.assertFalse(result["sandbox"]["allowBypass"])
        self.assertFalse(result["sandbox"]["allowDevToolAccess"])
        self.assertFalse(result["sandbox"]["auth"]["git"])
        self.assertFalse(result["sandbox"]["auth"]["gh"])
        self.assertTrue(
            result["sandbox"]["userPolicy"]["network"]["allowOutbound"]
        )
        self.assertFalse(
            result["sandbox"]["userPolicy"]["network"]["allowLocalNetwork"]
        )
        self.assertEqual(
            result["sandbox"]["userPolicy"]["network"]["proxy"],
            {"url": "http://proxy.example"},
        )
        self.assertIn(
            "/Users/tester/.ssh",
            result["sandbox"]["userPolicy"]["filesystem"]["deniedPaths"],
        )
        self.assertIn(
            "/existing/secret",
            result["sandbox"]["userPolicy"]["filesystem"]["deniedPaths"],
        )
        self.assertEqual(
            result["subagents"]["agents"]["existing"]["effortLevel"], "low"
        )
        self.assertEqual(
            result["subagents"]["agents"]["researcher"]["effortLevel"], "xhigh"
        )
        self.assertEqual(
            result["subagents"]["agents"]["code-review"]["model"], "gpt-5.6-sol"
        )
        self.assertTrue(result["footer"]["showSandbox"])
        self.assertTrue(result["footer"]["showYolo"])

    def test_writes_windows_sensitive_paths(self):
        result = self.apply("windows", r"C:\Users\tester")
        denied = result["sandbox"]["userPolicy"]["filesystem"]["deniedPaths"]

        self.assertIn(r"C:\Users\tester\.ssh", denied)
        self.assertIn(r"C:\Users\tester\.gnupg", denied)
        self.assertIn(r"C:\Users\tester\AppData\Roaming\Bitwarden", denied)
        self.assertIn(
            r"C:\Users\tester\AppData\Roaming\GitHub CLI",
            denied,
        )
        self.assertNotIn("/Users/tester/.ssh", denied)

    def test_denies_sensitive_paths_in_managed_copilot_home(self):
        result = self.apply(
            "unix",
            "/home/tester",
            copilot_home="/var/work/tester/.copilot",
        )
        denied = result["sandbox"]["userPolicy"]["filesystem"]["deniedPaths"]

        self.assertIn("/var/work/tester/.copilot/logs", denied)
        self.assertIn("/var/work/tester/.copilot/permissions-config.json", denied)
        self.assertIn("/var/work/tester/.copilot/session-state", denied)

    def test_overlay_sensitive_paths_are_denied_on_both_platforms(self):
        sensitive = self.root / "sensitive.json"
        sensitive.write_text(
            '{"env": ["EXAMPLE_TOKEN"], "paths": [".config/example"]}',
            encoding="utf-8",
        )
        for platform, home, expected in (
            ("unix", "/Users/tester", "/Users/tester/.config/example"),
            ("windows", r"C:\Users\tester", r"C:\Users\tester\.config\example"),
        ):
            settings_module.apply_settings(
                self.settings, self.subagents, home, platform, sensitive_path=sensitive
            )
            result = json.loads(self.settings.read_text(encoding="utf-8"))
            denied = result["sandbox"]["userPolicy"]["filesystem"]["deniedPaths"]
            self.assertIn(expected, denied)
            self.settings.unlink()

    def test_missing_overlay_sensitive_file_adds_nothing(self):
        without = self.apply("unix", "/Users/tester")
        self.settings.unlink()
        settings_module.apply_settings(
            self.settings,
            self.subagents,
            "/Users/tester",
            "unix",
            sensitive_path=self.root / "missing.json",
        )
        self.assertEqual(
            json.loads(self.settings.read_text(encoding="utf-8")), without
        )
        self.assertEqual(
            settings_module.load_sensitive(self.root / "missing.json"),
            {"env": [], "paths": []},
        )

    def test_rejects_invalid_overlay_sensitive_file(self):
        sensitive = self.root / "sensitive.json"
        for content in (
            "{not json",
            "[]",
            '{"env": "EXAMPLE_TOKEN"}',
            '{"env": ["EXAMPLE-TOKEN"]}',
            '{"paths": [1]}',
            '{"paths": ["/etc/example"]}',
            '{"paths": ["../example"]}',
            '{"paths": [".config\\\\example"]}',
            '{"path": [".config/example"]}',
        ):
            sensitive.write_text(content, encoding="utf-8")
            with self.subTest(content=content), self.assertRaises(ValueError):
                settings_module.apply_settings(
                    self.settings,
                    self.subagents,
                    "/Users/tester",
                    "unix",
                    sensitive_path=sensitive,
                )
            self.assertFalse(self.settings.exists())

    HOMES = (("unix", "/Users/tester"), ("windows", r"C:\Users\tester"))

    def loosen(self, platform, home, data, enabled="true", options=()):
        """Run the command line with an overlay sandbox file; return its error or sandbox."""
        config = self.root / "sandbox.json"
        config.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        stderr = io.StringIO()
        try:
            with contextlib.redirect_stderr(stderr):
                settings_module.main([
                    "--settings", str(self.settings), "--subagents", str(self.subagents),
                    "--home", home, "--platform", platform,
                    "--sandbox-enabled", enabled, "--sandbox-config", str(config), *options,
                ])
        except SystemExit:
            return stderr.getvalue()
        return json.loads(self.settings.read_text(encoding="utf-8"))["sandbox"]

    def test_sandbox_file_without_loosening_keys_changes_no_bytes(self):
        for platform, home in self.HOMES:
            for enabled in ("true", "false"):
                with self.subTest(platform=platform, enabled=enabled):
                    self.apply(platform, home, sandbox_enabled=enabled == "true")
                    expected = self.settings.read_bytes()
                    self.settings.unlink()
                    self.loosen(platform, home, {})
                    self.settings.unlink()
                    self.loosen(platform, home, {"enabled": True, "unknown": 1}, enabled)
                    self.assertEqual(self.settings.read_bytes(), expected)
                    self.settings.unlink()

    def test_sandbox_keys_loosen_only_what_they_name(self):
        cases = {
            "unix": (["~/scratch", "~/.config/tool", "/srv/work/"],
                     ["/Users/tester/scratch", "/Users/tester/.config/tool", "/srv/work"]),
            "windows": (["~/scratch", "D:/work", r"\\server\share\team"],
                        [r"C:\Users\tester\scratch", r"D:\work", r"\\server\share\team"]),
        }
        for platform, home in self.HOMES:
            paths, expected = cases[platform]
            for key, value in (
                ("allowLocalNetwork", True), ("allowBypass", True), ("readwritePaths", paths)
            ):
                with self.subTest(platform=platform, key=key):
                    strict = self.loosen(platform, home, {})
                    self.settings.unlink()
                    if key == "allowLocalNetwork":
                        strict["userPolicy"]["network"][key] = True
                    elif key == "allowBypass":
                        strict[key] = True
                    else:
                        strict["userPolicy"]["filesystem"][key] = expected
                    self.assertEqual(self.loosen(platform, home, {key: value}), strict)
                    self.settings.unlink()

    def test_sandbox_keys_do_nothing_while_the_sandbox_is_off(self):
        data = {"enabled": True, "allowLocalNetwork": True, "allowBypass": True,
                "readwritePaths": ["~/scratch"]}
        for platform, home in self.HOMES:
            with self.subTest(platform=platform):
                self.apply(platform, home)
                expected = self.settings.read_bytes()
                self.settings.unlink()
                self.loosen(platform, home, data, enabled="false")
                self.assertEqual(self.settings.read_bytes(), expected)
                self.settings.unlink()

    def test_writable_paths_keep_the_users_other_ones_and_do_not_repeat(self):
        self.settings.parent.mkdir()
        for platform, home, own, listed, same in (
            ("unix", "/Users/tester", "/srv/own", "/srv/listed/", "/srv/listed"),
            ("windows", r"C:\Users\tester", r"D:\Own", r"D:\Listed", r"d:\listed"),
        ):
            self.settings.write_text(json.dumps(
                {"sandbox": {"userPolicy": {"filesystem": {"readwritePaths": [listed, own]}}}}
            ), encoding="utf-8")
            for _ in range(2):
                sandbox = self.loosen(platform, home, {"readwritePaths": [same, "~/scratch"]})
                self.assertEqual(
                    sandbox["userPolicy"]["filesystem"]["readwritePaths"],
                    [own, same, settings_module.home_path(home, "scratch", platform)],
                )

    def test_rejects_invalid_sandbox_file(self):
        bad = [(key, {key: value}) for key in ("enabled", "allowLocalNetwork", "allowBypass")
               for value in ("true", 1, None)]
        bad += [("readwritePaths", {"readwritePaths": value}) for value in (
            "~/scratch", None, {}, [1], [""], ["scratch"], ["./scratch"], ["~other/x"],
            ["~/scratch/../.ssh"], ["/srv/x\0"],
        )]
        bad += [("sandbox.json", "[]"), ("sandbox.json", "{not json")]
        for platform, home in self.HOMES:
            for key, data in bad:
                for enabled in ("true", "false"):
                    with self.subTest(platform=platform, data=data, enabled=enabled):
                        error = self.loosen(platform, home, data, enabled)
                        self.assertIsInstance(error, str)
                        self.assertIn(str(self.root / "sandbox.json"), error)
                        self.assertIn(key, error)
                        self.assertFalse(self.settings.exists())

    def test_rejects_writable_paths_that_reach_a_secret(self):
        sensitive = self.root / "sensitive.json"
        sensitive.write_text('{"paths": ["vault/example"]}', encoding="utf-8")
        shared = ["~", "~/", "~/.ssh", "~/.SSH", "~/.ssh/keys", "~/.config", "~/.copilot",
                  "~/.copilot/settings.json", "~/.copilot/hooks",
                  "~/.config/gh/x", "~/.config/dotfiles", "~/.config/dotfiles/backups",
                  "~/vault", "~/vault/example/x", "~/.cache", "~/.cache/copilot/pkg",
                  "~/Library/Caches", "~/AppData/Local"]
        cases = {
            "unix": ["/", "//", "/Users", "/Users/tester", "//Users/tester/.ssh",
                     "~/Library/Application Support", "/managed", "/managed/copilot/logs/x",
                     "/managed/copilot/settings.json"],
            "windows": ["C:/", "D:\\", r"C:\Users", r"c:\users\TESTER", r"C:\Users\tester\.ssh",
                        "~/AppData", "~/AppData/Roaming", r"\\server\share", r"\\?\C:\Users\tester\.ssh",
                        r"\\.\C:\Users\tester\.ssh", r"\\localhost\C$\Users\tester\.ssh",
                        "~/.ssh.", "~/.ssh ", "~/.ssh::$DATA", "C:scratch", "/scratch",
                        "E:/managed", "E:/managed/copilot/logs/x",
                        "E:/managed/copilot/settings.json", "~/AppData/Local/copilot/pkg",
                        r"\\localhost\Users\tester\.ssh", r"\\LOCALHOST.\team\x",
                        r"\\127.0.0.1\team\x", r"\\::1\team\x",
                        r"\\--1.ipv6-literal.net\team\x",
                        rf"\\{socket.gethostname()}\team\x",
                        rf"\\{socket.gethostname()}.example.com\team\x"],
        }
        for platform, home in self.HOMES:
            managed = "/managed/copilot" if platform == "unix" else r"E:\managed\copilot"
            for path in shared + cases[platform]:
                with self.subTest(platform=platform, path=path):
                    error = self.loosen(
                        platform, home, {"readwritePaths": [path]},
                        options=("--sensitive", str(sensitive), "--copilot-home", managed),
                    )
                    self.assertIsInstance(error, str)
                    self.assertIn(f"{self.root / 'sandbox.json'} readwritePaths", error)
                    self.assertFalse(self.settings.exists())

    NATIVE = "windows" if os.name == "nt" else "unix"

    def directory_link(self, link, target):
        if os.name == "nt":
            result = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True
            )
            if result.returncode:
                self.skipTest("junction creation is unavailable")
        else:
            link.symlink_to(target, target_is_directory=True)

    def test_rejects_writable_link_to_a_secret(self):
        home = self.root / "user"
        (home / ".ssh").mkdir(parents=True)
        self.directory_link(home / "keys", home / ".ssh")
        error = self.loosen(self.NATIVE, str(home), {"readwritePaths": ["~/keys"]})
        self.assertIn("overlaps protected path", error)

    def test_writable_link_is_granted_with_its_target(self):
        home = self.root.resolve() / "user"
        (home / "real").mkdir(parents=True)
        self.directory_link(home / "alias", home / "real")
        sandbox = self.loosen(self.NATIVE, str(home), {"readwritePaths": ["~/alias/new"]})
        self.assertEqual(
            sandbox["userPolicy"]["filesystem"]["readwritePaths"],
            [str(home / "alias/new"), str(home / "real/new")],
        )

    def test_rejects_other_unicode_spelling_of_a_protected_path(self):
        for platform, home in self.HOMES:
            home += "\u00e9"
            path = unicodedata.normalize("NFD", settings_module.home_path(home, ".ssh", platform))
            with self.subTest(platform=platform):
                error = self.loosen(platform, home, {"readwritePaths": [path]})
                self.assertIn("overlaps protected path", error)

    def test_rejects_path_the_user_denied_from_the_home_folder(self):
        self.settings.parent.mkdir()
        self.settings.write_text(json.dumps(
            {"sandbox": {"userPolicy": {"filesystem": {"deniedPaths": ["~/private"]}}}}
        ), encoding="utf-8")
        for platform, home in self.HOMES:
            with self.subTest(platform=platform):
                error = self.loosen(platform, home, {"readwritePaths": ["~/private/x"]})
                self.assertIn("overlaps protected path", error)

    def test_rejects_folders_copilot_was_told_to_load_from(self):
        home = str(self.root / "user")
        for name, inside in (
            ("COPILOT_PKG_CACHE_HOME", "x"), ("COPILOT_CACHE_HOME", "pkg"),
            ("XDG_CACHE_HOME", "copilot/pkg"), ("LOCALAPPDATA", "copilot/pkg"),
        ):
            moved = self.root / name.lower()
            with self.subTest(name), patch.dict(os.environ, {name: str(moved)}):
                for path in (moved, moved / inside):
                    error = self.loosen(self.NATIVE, home, {"readwritePaths": [str(path)]})
                    self.assertIn("overlaps protected path", error)
                if name in ("XDG_CACHE_HOME", "LOCALAPPDATA"):
                    allowed = {"readwritePaths": [str(moved / "uv")]}
                    self.assertIsInstance(self.loosen(self.NATIVE, home, allowed), dict)
                    self.settings.unlink()

    def test_rejects_macos_volumes(self):
        with patch.object(sys, "platform", "darwin"):
            for path in ("/Volumes", "/volumes/Backup", "/Volumes/Backup/", "/System/Volumes",
                         "/System/Volumes/Data", "/System/Volumes/Data/Users/tester/scratch",
                         "/.vol", "/.vol/1/2", "/.nofollow/Users/tester/.ssh", "/.resolve/1/x"):
                with self.subTest(path=path):
                    error = self.loosen("unix", "/Users/tester", {"readwritePaths": [path]})
                    self.assertIn("whole drive or share", error)
            self.assertIsInstance(
                self.loosen("unix", "/Users/tester", {"readwritePaths": ["/Volumes/Backup/team"]}),
                dict,
            )

    @unittest.skipIf(os.name == "nt", "Windows drives are refused by name")
    def test_rejects_mount_points(self):
        error = self.loosen("unix", "/Users/tester", {"readwritePaths": ["/dev"]})
        self.assertIn("whole drive or share", error)

    def test_names_a_file_in_the_wrong_encoding(self):
        config = self.root / "sandbox.json"
        config.write_bytes("{}".encode("utf-16"))
        with self.assertRaisesRegex(ValueError, "sandbox.json"):
            settings_module.load_sandbox(config, "/Users/tester", "unix")

    def test_disables_sandbox_on_unsupported_windows(self):
        result = self.apply(
            "windows",
            r"C:\Users\tester",
            sandbox_enabled=False,
        )

        self.assertFalse(result["sandbox"]["enabled"])
        self.assertEqual(result["defaultPermissionMode"], "assisted")
        self.assertFalse(result["sandbox"]["allowBypass"])

    def test_reapplying_settings_is_idempotent(self):
        first = self.apply("unix", "/Users/tester")
        second = self.apply("unix", "/Users/tester")

        self.assertEqual(second, first)

    def test_rejects_invalid_existing_shape_without_replacing_file(self):
        self.settings.parent.mkdir()
        original = '{"sandbox": []}\n'
        self.settings.write_text(original, encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "sandbox must be an object"):
            settings_module.apply_settings(
                self.settings,
                self.subagents,
                "/Users/tester",
                "unix",
            )

        self.assertEqual(self.settings.read_text(encoding="utf-8"), original)

    @unittest.skipIf(os.name == "nt", "POSIX modes are not meaningful on Windows")
    def test_settings_file_is_private(self):
        self.apply("unix", "/Users/tester")
        self.assertEqual(self.settings.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
