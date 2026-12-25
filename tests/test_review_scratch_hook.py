import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "claude/hooks/review-scratch-only.sh"
AGENT = ROOT / "claude/agents/reviewer.md"


@unittest.skipIf(os.name == "nt" or not shutil.which("jq"), "needs sh and jq")
class ReviewScratchHookTests(unittest.TestCase):
    def setUp(self):
        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base)
        self.real_tmp = Path(base, "tmp")
        self.real_tmp.mkdir()
        # TMPDIR is a symlink with a trailing slash, like macOS /var -> /private/var.
        Path(base, "link").symlink_to(self.real_tmp)
        self.tmpdir = f"{base}/link/"
        self.repo = Path(base, "repo")
        self.repo.mkdir()
        self.scratch = Path(
            tempfile.mkdtemp(prefix="claude-review-", dir=self.real_tmp)
        )
        self.linked_scratch = f"{self.tmpdir}{self.scratch.name}"
        self.home = Path(base, "home")
        self.findings = self.home / ".cache/review-findings"

    def run_hook(self, payload, path_env=None, home_env=None):
        env = {**os.environ, "TMPDIR": self.tmpdir, "HOME": home_env or str(self.home)}
        if path_env is not None:
            env["PATH"] = path_env
        return subprocess.run(
            [str(HOOK)],
            input=json.dumps(payload),
            env=env,
            capture_output=True,
            check=False,
            text=True,
        )

    def write(self, path):
        return self.run_hook(
            {"tool_name": "Write", "tool_input": {"file_path": str(path)}}
        )

    def assertAllowed(self, path):
        result = self.write(path)
        self.assertEqual(result.returncode, 0, result.stderr)

    def assertBlocked(self, path):
        result = self.write(path)
        self.assertEqual(result.returncode, 2, f"{path} was allowed")
        self.assertIn("Blocked", result.stderr)

    def test_allows_scratch_paths_in_every_spelling(self):
        self.assertAllowed(self.scratch / "test_probe.py")
        self.assertAllowed(f"{self.linked_scratch}/test_probe.py")
        self.assertAllowed(f"{self.tmpdir}/{self.scratch.name}//test_probe.py")
        self.assertAllowed(self.scratch / "probe..py")
        self.assertAllowed(self.scratch / "new/nested/test_probe.py")

    def test_blocks_paths_outside_scratch(self):
        self.assertBlocked(self.repo / "app.py")
        self.assertBlocked(self.real_tmp / "app.py")
        self.assertBlocked("relative/claude-review-x/a.py")
        self.assertBlocked(self.scratch / ".." / "app.py")
        self.assertBlocked(self.scratch)

    def test_blocks_symlinks_into_repo(self):
        (self.scratch / "repo").symlink_to(self.repo)
        self.assertBlocked(self.scratch / "repo/app.py")
        (self.scratch / "file.py").symlink_to(self.repo / "app.py")
        self.assertBlocked(self.scratch / "file.py")
        planted = self.real_tmp / "claude-review-planted"
        planted.symlink_to(self.repo)
        self.assertBlocked(planted / "app.py")

    def test_blocks_scratch_dirs_it_did_not_make(self):
        loose = self.real_tmp / "claude-review-loose"
        loose.mkdir(mode=0o755)
        loose.chmod(0o755)
        self.assertBlocked(loose / "a.py")
        self.assertBlocked(self.real_tmp / "review-old/a.py")

    def make_findings(self, mode=0o700):
        self.findings.mkdir(parents=True)
        self.findings.chmod(mode)

    def test_blocks_hardlinks_in_scratch(self):
        target = self.repo / "app.py"
        target.write_text("x\n")
        os.link(target, self.scratch / "linked.py")
        self.assertBlocked(self.scratch / "linked.py")

    def test_allows_a_findings_file_per_lane(self):
        self.assertBlocked(self.findings / "repo-pr3-abc1234-blind.md")
        self.make_findings()
        self.assertAllowed(self.findings / "repo-pr3-abc1234-blind.md")
        self.assertAllowed(self.findings / "repo-pr3-abc1234-red-team.md")
        (self.findings / "repo-pr3-abc1234-blind.md").write_text("findings\n")
        self.assertAllowed(self.findings / "repo-pr3-abc1234-blind.md")
        self.assertAllowed(f"{self.home}/.cache//review-findings/repo-pr3-abc1234-blind.md")

    def test_blocks_findings_dir_not_mode_700(self):
        self.make_findings(0o777)
        self.assertBlocked(self.findings / "repo-pr3-abc1234-blind.md")

    def test_blocks_hardlinks_in_findings(self):
        self.make_findings()
        target = self.repo / "README.md"
        target.write_text("x\n")
        os.link(target, self.findings / "repo-pr3-abc1234-blind.md")
        self.assertBlocked(self.findings / "repo-pr3-abc1234-blind.md")

    def test_blocks_a_symlinked_cache_parent(self):
        elsewhere = self.repo / "cache"
        (elsewhere / "review-findings").mkdir(parents=True, mode=0o700)
        (elsewhere / "review-findings").chmod(0o700)
        self.home.mkdir()
        (self.home / ".cache").symlink_to(elsewhere)
        self.assertBlocked(self.findings / "repo-pr3-abc1234-blind.md")

    def test_blocks_findings_under_a_relative_home(self):
        self.make_findings()
        result = self.run_hook(
            {"tool_input": {"file_path": str(self.findings / "a-pr1-abc1234-blind.md")}},
            home_env=os.path.relpath(self.home),
        )
        self.assertEqual(result.returncode, 2, "relative HOME was allowed")

    def test_blocks_other_writes_near_findings(self):
        self.make_findings()
        self.assertBlocked(self.findings / "probe.py")
        self.assertBlocked(self.findings / "sub/repo-pr3-abc1234.md")
        self.assertBlocked(self.findings / ".." / "repo-pr3-abc1234.md")
        self.assertBlocked(self.home / ".cache/repo-pr3-abc1234.md")
        (self.findings / "linked.md").symlink_to(self.repo / "README.md")
        self.assertBlocked(self.findings / "linked.md")

    def test_blocks_a_findings_dir_that_links_elsewhere(self):
        self.findings.parent.mkdir(parents=True)
        self.repo.chmod(0o700)
        self.findings.symlink_to(self.repo)
        self.assertBlocked(self.findings / "repo-pr3-abc1234.md")
        self.assertBlocked(self.repo / "repo-pr3-abc1234.md")

    def test_blocks_missing_file_path(self):
        result = self.run_hook({"tool_name": "Write", "tool_input": {}})
        self.assertEqual(result.returncode, 2)

    def test_blocks_without_jq(self):
        bin_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, bin_dir)
        for tool in ("dirname", "find", "id"):
            (bin_dir / tool).symlink_to(shutil.which(tool))
        result = self.run_hook(
            {"tool_input": {"file_path": str(self.scratch / "a.py")}},
            path_env=str(bin_dir),
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("jq not found", result.stderr)

    def test_agent_hook_blocks_when_script_missing(self):
        command = re.search(r"command: '(.*)'", AGENT.read_text()).group(1)
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        result = subprocess.run(
            ["sh", "-c", command],
            input="{}",
            env={**os.environ, "HOME": home},
            capture_output=True,
            check=False,
            text=True,
        )
        self.assertEqual(result.returncode, 2)


@unittest.skipUnless(
    os.name == "nt" and shutil.which("jq") and shutil.which("sh"),
    "needs Windows, Git Bash and jq",
)
class WindowsReviewScratchHookTests(unittest.TestCase):
    def setUp(self):
        # realpath: the hook refuses the short names CI has in TEMP.
        base = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, base)
        self.base = base
        self.tmp = base / "Tmp"
        self.repo = base / "repo"
        self.home = base / "home"
        self.findings = self.home / ".cache/review-findings"
        for path in (self.tmp, self.repo, self.findings):
            path.mkdir(parents=True)
        # As the reviewer makes it, so the folder inherits its parent's access.
        name = subprocess.run(
            ["sh", "-c", 'basename "$(mktemp -d "$TMPDIR/claude-review-XXXXXX")"'],
            env={**os.environ, "TMPDIR": self.tmp.as_posix()},
            capture_output=True, check=True, text=True,
        ).stdout.strip()
        self.scratch = self.tmp / name
        self.assertTrue(self.scratch.is_dir())

    def write(self, path):
        return subprocess.run(
            ["sh", HOOK.as_posix()],
            input=json.dumps({"tool_name": "Write", "tool_input": {"file_path": str(path)}}),
            env={
                **os.environ,
                "TMPDIR": self.tmp.as_posix(),
                "HOME": self.home.as_posix(),
            },
            capture_output=True, check=False, text=True,
        )

    def assertAllowed(self, path):
        result = self.write(path)
        self.assertEqual(result.returncode, 0, f"{path}: {result.stderr}")

    def assertBlocked(self, path, reason):
        result = self.write(path)
        self.assertEqual(result.returncode, 2, f"{path} was allowed")
        self.assertIn(f"({reason}", result.stderr)

    def junction(self, link, target):
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, check=True,
        )

    def test_allows_the_scratch_and_findings_folders(self):
        for path in (
            self.scratch / "probe.py",
            self.scratch / "new/nested/probe.py",
            self.scratch / "probe..py",
            self.scratch / "a name.py",
            self.findings / "repo-pr3-abc1234-blind.md",
        ):
            self.assertAllowed(path)
            self.assertAllowed(path.as_posix())
        existing = self.findings / "repo-pr3-abc1234-red-team.md"
        existing.write_text("findings\n")
        self.assertAllowed(existing)
        drive, rest = os.path.splitdrive(self.scratch / "probe.py")
        self.assertAllowed(drive.lower() + rest)

    def test_blocks_everything_else(self):
        outside = "outside the scratch dir"
        self.assertBlocked(self.repo / "app.py", outside)
        self.assertBlocked(self.repo / "README.md", outside)
        self.assertBlocked(self.tmp / "app.py", outside)
        self.assertBlocked(self.tmp / "claude-review-", outside)
        self.assertBlocked(self.home / ".cache/a.md", outside)
        self.assertBlocked(self.findings / "probe.py", outside)
        self.assertBlocked(self.findings / "sub/a.md", outside)
        self.assertBlocked(self.scratch, "target is a directory")

    def test_blocks_parent_steps(self):
        for part in ("..", ".", "...", ".. ", "sub."):
            for sep in "\\/":
                self.assertBlocked(
                    str(self.scratch).replace("\\", sep) + f"{sep}{part}{sep}app.py",
                    "name ends in a dot or space",
                )
        self.assertBlocked(f"{self.findings}\\..\\a.md", "name ends in a dot or space")

    def test_blocks_mixed_slashes(self):
        self.assertBlocked(f"{self.scratch}/probe.py", "mixed slashes")
        self.assertBlocked(f"{self.scratch}\\../..\\repo/app.py", "mixed slashes")

    def test_blocks_different_letter_case(self):
        reason = "spelled differently"
        self.assertBlocked(self.base / "tMP" / self.scratch.name / "a.py", reason)
        self.assertBlocked(self.tmp / self.scratch.name.upper() / "a.py", "outside")
        planted = self.tmp / "claude-review-AbCdEf"
        planted.mkdir()
        self.assertAllowed(planted / "a.py")
        self.assertBlocked(self.tmp / "claude-review-aBcDeF/a.py", "scratch dir not owned")
        self.assertBlocked(self.home / ".CACHE/review-findings/a.md", "")
        self.assertBlocked(self.home / ".cache/REVIEW-findings/a.md", "")
        self.assertBlocked(self.base / "REPO/app.py", reason)

    def test_blocks_paths_not_on_a_drive(self):
        posix = subprocess.run(
            ["cygpath", "-u", str(self.scratch)], capture_output=True, check=True, text=True
        ).stdout.strip()
        rest = str(self.scratch)[2:]
        for path in (
            f"{posix}/a.py",
            f"\\\\localhost\\{self.scratch.drive[0]}$" + rest + "\\a.py",
            f"\\\\?\\{self.scratch}\\a.py",
            rest + "\\a.py",
            f"{self.scratch.name}\\a.py",
            f"{self.scratch.drive}{self.scratch.name}\\a.py",
            "",
        ):
            self.assertBlocked(path, "not a path like")

    def test_blocks_hidden_streams(self):
        self.assertBlocked(f"{self.scratch}\\a.py:hidden", "colon in a name")

    def test_blocks_links_out_of_the_folder(self):
        self.junction(self.scratch / "out", self.repo)
        self.assertBlocked(self.scratch / "out/app.py", "spelled differently")
        self.junction(self.tmp / "claude-review-planted", self.repo)
        self.assertBlocked(self.tmp / "claude-review-planted/app.py", "spelled differently")
        self.junction(self.scratch / "a.py", self.repo)
        self.assertBlocked(self.scratch / "a.py", "target is a symlink")

    def test_blocks_links_into_the_folder(self):
        self.junction(self.repo / "in", self.scratch)
        self.assertBlocked(self.repo / "in/app.py", "spelled differently")

    def test_blocks_a_file_symlink(self):
        try:
            (self.scratch / "a.py").symlink_to(self.repo / "app.py")
        except OSError:
            self.skipTest("this account may not create symlinks")
        self.assertBlocked(self.scratch / "a.py", "target is a symlink")

    def test_blocks_a_findings_folder_that_links_elsewhere(self):
        self.findings.rmdir()
        self.junction(self.findings, self.repo)
        self.assertBlocked(self.findings / "a.md", "spelled differently")
        self.assertBlocked(self.repo / "a.md", "outside the scratch dir")

    def test_blocks_hardlinks(self):
        target = self.repo / "app.py"
        target.write_text("x\n")
        os.link(target, self.scratch / "linked.py")
        self.assertBlocked(self.scratch / "linked.py", "target has another hard link")
        os.link(target, self.findings / "linked.md")
        self.assertBlocked(self.findings / "linked.md", "target has another hard link")

    def test_blocks_folders_open_to_every_user(self):
        # Everyone, Authenticated Users, Users: by SID, since names are translated.
        for sid in ("S-1-1-0", "S-1-5-11", "S-1-5-32-545"):
            for folder, name in ((self.scratch, "a.py"), (self.findings, "a.md")):
                with self.subTest(sid=sid, folder=folder.name):
                    self.assertAllowed(folder / name)
                    subprocess.run(
                        ["icacls", str(folder), "/grant", f"*{sid}:(OI)(CI)M"],
                        capture_output=True, check=True,
                    )
                    result = self.write(folder / name)
                    self.assertEqual(result.returncode, 2, "shared folder was allowed")
                    subprocess.run(
                        ["icacls", str(folder), "/remove:g", f"*{sid}"],
                        capture_output=True, check=True,
                    )

    def test_blocks_when_access_cannot_be_read(self):
        text = HOOK.read_text(encoding="utf-8")
        self.assertIn("powershell.exe", text)
        broken = self.base / "hook.sh"
        broken.write_text(
            text.replace("powershell.exe", "missing.exe"), encoding="utf-8", newline="\n"
        )
        result = subprocess.run(
            ["sh", broken.as_posix()],
            input=json.dumps({"tool_input": {"file_path": str(self.scratch / "a.py")}}),
            env={**os.environ, "TMPDIR": self.tmp.as_posix(), "HOME": self.home.as_posix()},
            capture_output=True, check=False, text=True,
        )
        self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    unittest.main()
