"""The coverage hook runs a checkout's tests only when its remotes are owned."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parents[1] / "claude/hooks/diff_coverage.py"
OWNED = "https://github.com/example-dev/app.git"

# Stands in for the checkout's .venv Python: it records that it ran, then
# answers `coverage json` with one covered line.
FAKE_PYTHON = """#!/bin/sh
echo ran >> "$RAN_LOG"
[ "$3" = json ] || exit 0
printf '{"files": {"app.py": {"executed_lines": [1], "missing_lines": []}}}'
"""


@unittest.skipIf(os.name == "nt", "the hook runs .venv/bin/python")
class DiffCoverageTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.base)
        self.log = self.base / "ran.log"
        self.repo = self.base / "repo"
        self.repo.mkdir()
        # The value sits in an included file, as it does in an overlay.
        overlay = self.base / "gitconfig.overlay"
        overlay.write_text("[diffCoverage]\n\townedRemote = github.com/example-dev\n")
        self.gitconfig = self.base / "gitconfig"
        self.gitconfig.write_text(
            "[user]\n\tname = Example Developer\n\temail = developer@example.invalid\n"
            f"[include]\n\tpath = {overlay}\n"
        )
        self.env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
            "HOME": str(self.base),
            "GIT_CONFIG_GLOBAL": str(self.gitconfig),
            "GIT_CONFIG_NOSYSTEM": "1",
            "RAN_LOG": str(self.log),
        }
        self.git("init", "-q", "-b", "main")
        python = self.repo / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.write_text(FAKE_PYTHON)
        python.chmod(0o755)
        (self.repo / "app.py").write_text("x = 1\n")
        self.git("add", "app.py")
        self.git("commit", "-q", "-m", "Add app")

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True)

    def run_hook(self):
        self.log.unlink(missing_ok=True)
        payload = {
            "tool_input": {"command": "git commit -m x"},
            "cwd": str(self.repo),
        }
        result = subprocess.run(
            [sys.executable, str(HOOK)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=self.env,
            check=True,
        )
        return result.stdout

    def assert_runs(self):
        self.assertIn("1/1 added", self.run_hook())
        self.assertTrue(self.log.exists())

    def assert_skips(self):
        self.assertEqual("", self.run_hook())
        self.assertFalse(self.log.exists(), "the checkout's Python ran")

    def test_runs_for_each_form_of_an_owned_remote(self):
        self.git("remote", "add", "origin", OWNED)
        for url in (
            OWNED,
            "https://github.com/example-dev/app",
            "https://user@GitHub.com/Example-Dev/app.git",
            "git@github.com:example-dev/app.git",
            "ssh://git@github.com/example-dev/app.git",
        ):
            with self.subTest(url=url):
                self.git("remote", "set-url", "origin", url)
                self.assert_runs()

    def test_skips_remotes_that_are_not_owned(self):
        self.git("remote", "add", "origin", OWNED)
        for url in (
            "https://github.com/someone-else/app.git",
            "https://github.com/example-dev-evil/app.git",
            "https://example.invalid/github.com/example-dev/app.git",
            "https://github.com.example.invalid/example-dev/app.git",
            "https://github.com@example.invalid/example-dev/app.git",
            "https://github.com/example-dev/../someone-else/app.git",
            "https://github.com/example-dev/%2e%2e/someone-else/app.git",
            "http://github.com/example-dev/app.git",
            "git@example.invalid:example-dev/app.git",
            "ext::sh -c github.com/example-dev/app",
            str(self.base / "github.com/example-dev/app"),
        ):
            with self.subTest(url=url):
                self.git("remote", "set-url", "origin", url)
                self.assert_skips()

    def test_skips_when_any_remote_is_not_owned(self):
        self.git("remote", "add", "origin", OWNED)
        self.git("remote", "add", "fork", "https://github.com/someone-else/app.git")
        self.assert_skips()

    def test_skips_without_a_remote(self):
        self.assert_skips()

    def test_skips_a_pull_request_branch_from_a_fork(self):
        # `gh pr checkout` records the fork's URL, or the pull ref, on the branch.
        self.git("remote", "add", "origin", OWNED)
        self.git("config", "branch.main.merge", "refs/heads/main")
        for remote, merge in (
            ("https://github.com/someone-else/app.git", "refs/heads/main"),
            ("origin", "refs/pull/7/head"),
        ):
            with self.subTest(remote=remote):
                self.git("config", "branch.main.remote", remote)
                self.git("config", "branch.main.merge", merge)
                self.assert_skips()
        self.git("config", "branch.main.merge", "refs/heads/main")
        self.assert_runs()

    def add_fork_branch(self, name):
        self.git("remote", "add", "origin", OWNED)
        # update-ref, because `git branch` refuses the name FETCH_HEAD.
        self.git("update-ref", f"refs/heads/{name}", "HEAD")
        self.git("symbolic-ref", "HEAD", f"refs/heads/{name}")
        fork = "https://github.com/someone-else/app.git"
        self.git("config", f"branch.{name}.remote", fork)
        self.git("config", f"branch.{name}.merge", f"refs/heads/{name}")

    def test_skips_a_fork_branch_whatever_its_name(self):
        self.git("tag", "v1")
        for name in ("v1", "FETCH_HEAD", "fix.remote", "\u00a0fix\u00a0"):
            with self.subTest(name=name):
                self.add_fork_branch(name)
                self.assert_skips()
                self.git("config", "--remove-section", f"branch.{name}")
                self.assert_runs()
                self.git("remote", "remove", "origin")

    def test_skips_while_a_fork_branch_is_detached_or_branched_from(self):
        self.add_fork_branch("fix")
        self.git("checkout", "-q", "--detach")
        self.assert_skips()
        self.git("checkout", "-q", "-b", "mine")
        self.assert_skips()

    def test_runs_on_branches_tracking_a_remote_or_a_local_branch(self):
        self.git("remote", "add", "origin", OWNED)
        for remote in ("origin", "."):
            with self.subTest(remote=remote):
                self.git("config", "branch.main.remote", remote)
                self.git("config", "branch.main.merge", "refs/heads/main")
                self.assert_runs()

    def test_skips_a_branch_from_a_local_path(self):
        self.git("remote", "add", "origin", OWNED)
        self.git("config", "branch.main.remote", "../fork")
        self.assert_skips()

    def test_skips_when_no_owner_is_configured(self):
        self.git("remote", "add", "origin", OWNED)
        self.gitconfig.write_text("")
        self.assert_skips()

    def test_ignores_an_owner_set_in_the_checkout(self):
        self.git("remote", "add", "origin", "https://github.com/someone-else/app.git")
        self.git("config", "diffCoverage.ownedRemote", "github.com/someone-else")
        self.assert_skips()


if __name__ == "__main__":
    unittest.main()
