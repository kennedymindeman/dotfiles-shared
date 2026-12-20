import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class WikiSearchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.wiki = self.base / "wiki"
        self.wiki.mkdir()
        self.script = ROOT / "bin/wiki_search.py"

    def page(self, name, text):
        path = self.wiki / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(text, encoding="utf-8")
        return path

    def cli(self, *args, configured=True, error=False):
        env = os.environ.copy()
        env.pop("WORK_WIKI_DIR", None)
        if configured:
            env["WORK_WIKI_DIR"] = str(self.wiki)
        result = subprocess.run(
            [sys.executable, "-B", self.script, *args],
            cwd=self.wiki,
            env=env,
            capture_output=True,
            encoding="utf-8",
        )
        if error:
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            self.assertNotIn("Traceback", result.stderr)
            return result.stderr
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_read_only_query_and_section(self):
        self.page("docs/guide.md", "# Plans\nCheck the filters")
        before = {p: p.read_bytes() for p in self.wiki.rglob("*") if p.is_file()}
        hit = self.cli("--wiki", self.wiki, "--query", "filter", configured=False)
        self.assertEqual(hit, "docs/guide.md:2:Check the filters [# Plans]")
        self.assertEqual(
            self.cli("--section", "docs/guide.md", "2"), "# Plans\nCheck the filters"
        )
        self.assertEqual(
            before, {p: p.read_bytes() for p in self.wiki.rglob("*") if p.is_file()}
        )

    def test_requires_root_and_one_valid_mode(self):
        self.page("guide.md", "marker")
        for mode in [("--query", "marker"), ("--section", "guide.md", "1")]:
            self.assertIn(
                "WORK_WIKI_DIR", self.cli(*mode, configured=False, error=True)
            )
        self.cli("--wiki", self.base / "missing", "--query", "marker", error=True)
        self.cli("--wiki", ".", "--query", "marker", error=True)
        self.cli("--query", "marker", "--section", "guide.md", "1", error=True)
        self.cli("--query", "!!!", error=True)
        for line in ("0", "-1", "2", "bad", "9" * 50):
            self.cli("--section", "guide.md", line, error=True)

    def test_all_terms_on_one_page_then_partial_sections_and_log_order(self):
        self.page("a.md", "alpha alpha")
        self.page("b.md", "beta")
        self.assertEqual(self.cli("--query", "alpha beta"), "")
        self.page("notes.md", "# One\nalpha\n# Two\nbeta")
        self.page("log.md", "alpha beta")
        self.page("both.md", "alpha beta")
        hits = self.cli("--query", "alpha beta alpha").splitlines()
        self.assertEqual(
            [line.split(":")[0] for line in hits[:4]],
            ["both.md", "log.md", "notes.md", "notes.md"],
        )
        self.assertEqual(len(hits), 6)
        self.page("many.md", "\n".join(f"# alpha beta {i}" for i in range(30)))
        self.assertEqual(len(self.cli("--query", "alpha beta").splitlines()), 20)

    def test_fences_unicode_and_long_excerpts(self):
        text = "Préface\n# Café\n~~~txt\n# Code\n~~~\n" + "!! " * 100 + "日本語"
        self.page("例.md", text + "\n# End\nOther")
        hit = self.cli("--query", "日本語")
        self.assertTrue(hit.startswith("例.md:6:"), hit)
        self.assertIn("日本語 [# Café]", hit)
        self.assertLessEqual(len(hit.split(":", 2)[2].split(" [")[0]), 145)
        self.assertEqual(self.cli("--section", "例.md", "4"), text.split("\n", 1)[1])
        self.assertEqual(self.cli("--section", "例.md", "1"), "Préface")
        self.page("code.md", "# Setup\n````\n```\n# Example\n````\n# Next")
        self.assertIn("# Setup", self.cli("--section", "code.md", "4"))
        self.page("fence.md", "# Setup\n~~~\n~~~\u00a0\n# Example")
        self.assertIn("# Setup", self.cli("--section", "fence.md", "4"))

    def test_split_identifier_and_excerpt_cleanup(self):
        self.page("x.md", "prefix\nsplit\nterm")
        self.assertIn("x.md:2:split", self.cli("--query", "split_term"))
        self.assertIn("x.md:2:split", self.cli("--query", "_split__term_"))
        self.page("y.md", "marker\x1b https://example.org/path " + "a" * 40)
        self.assertEqual(self.cli("--query", "marker"), "y.md:1:marker [link] [id]")

    def test_page_then_section_scores(self):
        self.page("both.md", "alpha beta")
        self.page("one.md", "alpha")
        self.page("two.md", "# alpha\n# extra\n" + "filler " * 500)
        hits = self.cli("--query", "alpha beta").splitlines()
        self.assertTrue(hits[1].startswith("one.md:"), hits)
        self.page("a.md", "# Intro\ngamma " + "filler " * 100 + "\n# end")
        self.page("b.md", "# Intro\ngamma\n# end\n" + "filler " * 100)
        self.assertTrue(self.cli("--query", "gamma").startswith("b.md:"))

    def test_unicode_paths_and_physical_lines(self):
        name = "a\u00a0b.md"
        self.page(name, "text\u2028more\n# Notes\nRésumé")
        self.assertIn(f"{name}:3:", self.cli("--query", "re\u0301sume\u0301"))
        self.assertIn("# Notes", self.cli("--section", name, "2"))

    def test_only_visible_local_markdown(self):
        outside = self.page("../outside/note.md", "marker")
        self.page(".secret.md", "marker")
        self.page(".hidden/a.md", "marker")
        self.page("plain.txt", "marker")
        other = self.page("../outside/other.md", "marker")
        (self.wiki / "hardlink.md").hardlink_to(other)
        alias = self.wiki / "alias"
        if os.name == "nt":
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", alias, outside.parent],
                check=True,
                capture_output=True,
            )
        else:
            alias.symlink_to(outside.parent, target_is_directory=True)
            (self.wiki / "link.md").symlink_to(outside)
        self.assertEqual(self.cli("--query", "marker"), "")
        self.cli("--wiki", alias, "--query", "marker", error=True)
        self.page("../outside/nested/note.md", "marker")
        for mode in [("--query", "marker"), ("--section", "note.md", "1")]:
            self.cli("--wiki", alias / "nested", *mode, error=True)
        for name in (
            outside,
            "../outside/note.md",
            "alias/note.md",
            ".secret.md",
            "plain.txt",
        ):
            self.cli("--section", name, "1", error=True)

    def test_git_subdirectory_only_tracked_and_unconflicted(self):
        def git(*args, data=None):
            return subprocess.run(
                ["git", *args],
                cwd=self.base,
                input=data,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()

        git("init", "-q")
        self.page("tracked.md", "marker")
        self.page("other.md", "marker")
        git("add", "wiki/tracked.md")
        blob = git("rev-parse", ":wiki/tracked.md")
        git("update-index", "--index-info", data=f"100644 {blob} 2\twiki/other.md\n")
        self.page("local.md", "marker")
        self.assertEqual(self.cli("--query", "marker"), "tracked.md:1:marker")
        for name in ("other.md", "local.md"):
            self.cli("--section", name, "1", error=True)

    def test_damaged_git_metadata_cannot_enable_plain_directory_mode(self):
        self.page(".git", "invalid")
        self.page("local.md", "marker")
        self.cli("--query", "marker", error=True)
