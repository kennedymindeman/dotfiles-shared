import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "claude/statusline-command.sh"


def find_bash():
    if os.name != "nt":
        return "/bin/bash"  # bash 3.2 on macOS
    # Git Bash by path: a plain "bash" on Windows can be the WSL launcher.
    git = shutil.which("git")
    for parent in Path(git).parents if git else ():
        if (parent / "bin/bash.exe").exists() and (parent / "cmd").exists():
            return str(parent / "bin/bash.exe")
    return None


BASH = find_bash()


@unittest.skipUnless(BASH and shutil.which("jq"), "needs bash and jq")
class StatuslineTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home)
        self.now = int(time.time())
        self.five_reset = self.now + 2 * 3600
        self.week_reset = self.now + 3 * 86400
        self.five_at = self.clock(self.five_reset)
        self.week_at = time.strftime("%a", time.gmtime(self.week_reset))

    @staticmethod
    def clock(epoch):
        return time.strftime("%I:%M %p", time.gmtime(epoch)).lstrip("0")

    def payload(self, five=41, week=24, **extra):
        return {
            "session_id": "test-session",
            "model": {"display_name": "Claude Example"},
            "context_window": {
                "context_window_size": 200000,
                "remaining_percentage": 75,
                "current_usage": {
                    "cache_read_input_tokens": 45000,
                    "cache_creation_input_tokens": 4000,
                    "input_tokens": 1000,
                },
            },
            "rate_limits": {
                "five_hour": {"used_percentage": five, "resets_at": self.five_reset},
                "seven_day": {"used_percentage": week, "resets_at": self.week_reset},
            },
            **extra,
        }

    def run_script(self, payload, columns=100):
        env = {**os.environ, "HOME": str(self.home), "TZ": "UTC0"}
        env.pop("COLUMNS", None)
        if columns is not None:
            env["COLUMNS"] = str(columns)
        result = subprocess.run(
            [BASH, str(SCRIPT)],
            input=json.dumps(payload).encode(),
            env=env,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, b"")
        self.raw = result.stdout.decode()
        lines = re.sub(r"\x1b\[[0-9;]*m", "", self.raw).split("\n")
        if os.environ.get("STATUSLINE_SHOW"):
            print(f"\n{self._testMethodName} ({columns} columns)", *lines, sep="\n")
        return lines

    def test_normal(self):
        usage, chrome = self.run_script(self.payload())
        self.assertEqual(
            usage.lstrip(),
            f"5h ▓▓▓▓░░░░░░ 41% resets {self.five_at}"
            f" · week ▓▓░░░░░░░░ 24% resets {self.week_at}",
        )
        self.assertEqual(len(usage), 96)  # right-hand corner of 100 columns
        self.assertNotIn("\x1b[0;3", self.raw)
        self.assertEqual(chrome, "Example · ctx 25% used · cache 90%")
        self.assertEqual(
            (self.home / ".cache/claude-ctx/test-session").read_text(),
            "ctx: 50k used of 200k (75% left)",
        )

    def test_color_thresholds(self):
        for five, color, text in (
            (69.4, "0", "69% resets"),
            (70, "0;33", "70% ! resets"),
            (89.4, "0;33", "89% ! resets"),
            (90, "0;31", "90% !! resets"),
        ):
            with self.subTest(five=five):
                usage = self.run_script(self.payload(five=five))[0]
                self.assertIn(text, usage)
                self.assertIn(f"\x1b[{color}m5h", self.raw)
                self.assertIn("\x1b[0mweek", self.raw)

    def test_missing_data(self):
        payload = self.payload()
        del payload["rate_limits"]
        self.assertEqual(
            self.run_script(payload), ["Example · ctx 25% used · cache 90%"]
        )
        self.assertEqual(self.run_script({}), [""])

    def test_one_window_missing(self):
        payload = self.payload(week=0)
        del payload["rate_limits"]["five_hour"]
        self.assertEqual(
            self.run_script(payload)[0].lstrip(),
            f"week ░░░░░░░░░░ 0% resets {self.week_at}",
        )

    def test_past_reset_hides_old_percent(self):
        self.five_reset = self.now - 600
        usage = self.run_script(self.payload(five=93))[0]
        self.assertIn(f"5h already reset ({self.clock(self.five_reset)}) · week", usage)
        self.assertNotIn("93%", usage)

    def test_far_reset_shows_date(self):
        self.week_reset = self.now + 6 * 86400 + 3600
        day = time.strftime("%b %d", time.gmtime(self.week_reset)).replace(" 0", " ")
        self.assertTrue(self.run_script(self.payload())[0].endswith(f"resets {day}"))

    def test_narrow_terminal(self):
        usage = self.run_script(self.payload(), columns=60)[0]
        self.assertEqual(
            usage.lstrip(),
            f"5h 41% resets {self.five_at} · week 24% resets {self.week_at}",
        )
        self.assertEqual(len(usage), 56)
        usage = self.run_script(self.payload(), columns=30)[0]
        self.assertEqual(usage.lstrip(), "5h 41% · week 24%")
        self.assertEqual(len(usage), 26)

    def test_unknown_width_starts_at_left(self):
        self.assertTrue(
            self.run_script(self.payload(), columns=None)[0].startswith("5h ▓▓▓▓░")
        )

    def test_waiting_message(self):
        waits = self.home / ".cache/claude-wait/test-session"
        waits.mkdir(parents=True)
        (waits / "ask").write_text("approve the preview\n")
        (waits / "build").write_text("the build")  # no final newline
        usage, chrome = self.run_script(self.payload())
        self.assertIn("5h ▓▓▓▓░░░░░░ 41%", usage)
        self.assertEqual(
            chrome,
            "waiting on you: approve the preview · waiting: the build"
            " · Example · ctx 25% used · cache 90%",
        )

    def test_cache_warnings(self):
        transcript = self.home / "transcript.jsonl"
        transcript.touch()
        payload = self.payload(transcript_path=str(transcript))
        for idle, warning in ((0, "90%"), (3300, "90% cold in "), (4000, "90% COLD")):
            with self.subTest(idle=idle):
                os.utime(transcript, (self.now - idle, self.now - idle))
                self.assertRegex(
                    self.run_script(payload)[1], rf"cache {warning}(\dm)?$"
                )
        payload["context_window"]["current_usage"]["cache_creation_input_tokens"] = 60000
        self.assertIn("MISS 60k", self.run_script(payload)[1])


if __name__ == "__main__":
    unittest.main()
