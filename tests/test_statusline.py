import json
import os
import re
import shutil
import subprocess
import sys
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

    def idle_payload(self, idle, **kwargs):
        """A payload whose transcript was last written idle seconds ago."""
        transcript = self.home / "transcript.jsonl"
        transcript.touch()
        os.utime(transcript, (self.now - idle, self.now - idle))
        return self.payload(transcript_path=str(transcript), **kwargs)

    def write_waits(self, **files):
        waits = self.home / ".cache/claude-wait/test-session"
        waits.mkdir(parents=True, exist_ok=True)
        for name, content in files.items():
            (waits / name).write_bytes(content)
        return waits

    def run_script(self, payload, columns=100, **extra_env):
        env = {**os.environ, "HOME": str(self.home), "TZ": "UTC0", **extra_env}
        env.pop("COLUMNS", None)
        if columns is not None:
            env["COLUMNS"] = str(columns)
        result = subprocess.run(
            [BASH, str(SCRIPT)],
            input=payload
            if isinstance(payload, bytes)
            else json.dumps(payload).encode(),
            env=env,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, b"")
        self.raw = result.stdout.decode()
        return re.sub(r"\x1b\[[0-9;]*m", "", self.raw).split("\n")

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
        payload["context_window"]["current_usage"]["cache_creation_input_tokens"] = (
            60000
        )
        self.assertIn("MISS 60k", self.run_script(payload)[1])

    def test_idle_session_marks_old_numbers(self):
        for idle, prefix in (
            (0, ""),
            (540, ""),
            (660, f"as of {self.clock(self.now - 660)}: "),
            (3 * 3600, f"as of {self.clock(self.now - 3 * 3600)}: "),
        ):
            with self.subTest(idle=idle):
                usage = self.run_script(self.idle_payload(idle))[0]
                self.assertTrue(usage.lstrip().startswith(f"{prefix}5h ▓"), usage)
                self.assertEqual(len(usage), 96)
        # A narrow terminal drops detail, never the mark.
        usage = self.run_script(self.idle_payload(10800), columns=30)[0]
        self.assertEqual(usage.strip(), "old: 5h 41% · week 24%")

    def test_limits_wait_for_a_reply_after_clear(self):
        # What Claude Code sends after /clear: old limits, a new transcript.
        payload = self.idle_payload(0)
        payload["context_window"] = {
            "context_window_size": 200000,
            "remaining_percentage": None,
            "current_usage": None,
        }
        for cache in ({}, {"prompt_cache": None}):
            with self.subTest(cache=cache):
                output = "\n".join(self.run_script({**payload, **cache}))
                self.assertNotIn("%", output)
                self.assertIn("Example", output)

    def test_old_mark_shortens_in_a_very_narrow_terminal(self):
        payload = self.idle_payload(3 * 3600, five=95, week=72)
        usage = self.run_script(payload, columns=40)[0]
        self.assertEqual(usage.strip(), "old: 5h 95% !! · week 72% !")
        self.assertLessEqual(len(usage), 36)

    def test_last_reply_comes_from_prompt_cache(self):
        # The transcript was just written, but not by a reply.
        for ttl, seconds in (("5m", 300), ("1h", 3600)):
            for idle in (60, 7200):
                with self.subTest(ttl=ttl, idle=idle):
                    payload = self.idle_payload(0)
                    payload["prompt_cache"] = {
                        "ttl": ttl,
                        "expires_at": self.now - idle + seconds,
                    }
                    mark = f"as of {self.clock(self.now - idle)}: "
                    check = self.assertIn if idle > 600 else self.assertNotIn
                    check(mark, self.run_script(payload)[0])

    def test_finished_window_never_shows_percent(self):
        for reset in (self.now - 9000, None, self.now + 3600):
            with self.subTest(reset=reset):
                self.five_reset = reset
                usage = self.run_script(self.idle_payload(6 * 3600))[0]
                self.assertNotIn("41%", usage)
                self.assertIn("24%", usage)
        # With no percent left on the line, there is nothing to mark.
        self.five_reset = self.week_reset = self.now - 600
        usage = self.run_script(self.idle_payload(3600))[0]
        self.assertTrue(usage.lstrip().startswith("5h already reset"), usage)

    def test_model_name_is_printed_as_text(self):
        payload = self.payload()
        payload["model"]["display_name"] = (
            "A\x1b]0;x\x07\x9b2J\x7f\n\x1fB C:\\code\\new %s é"
        )
        chrome = self.run_script(payload)[1]
        self.assertEqual(
            chrome, "A]0;x2JB C:\\code\\new %s é · ctx 25% used · cache 90%"
        )

    def test_waiting_message_is_printed_as_text(self):
        self.write_waits(
            ask=rb"open D:\apps\x \033[2J" + b"\r\n",
            build=b"C:\\code\\new \x1b]0;x\x07\x1b[2J \xc2\x9b1m\xc2\xc2\x9b\x9b %s "
            + "é ▓\n".encode(),
        )
        chrome = self.run_script(self.payload())[1]
        self.assertEqual(
            chrome,
            "waiting on you: open D:\\apps\\x \\033[2J"
            " · waiting: C:\\code\\new ]0;x[2J 1m %s é ▓"
            " · Example · ctx 25% used · cache 90%",
        )
        # The script's own colors still work.
        self.assertIn("\x1b[0;33mwaiting on you: ", self.raw)

    @unittest.skipIf(
        os.name == "nt" or getattr(os, "geteuid", int)() == 0,
        "needs a file its owner can't read",
    )
    def test_unreadable_waiting_file_is_skipped(self):
        waits = self.write_waits(a=b"the build\n", b=b"secret\n")
        (waits / "b").chmod(0)
        chrome = self.run_script(self.payload())[1]
        self.assertTrue(chrome.startswith("waiting: the build · Example"), chrome)

    def test_wrong_type_drops_only_that_field(self):
        five, week = "5h ▓▓▓▓░░░░░░ 41%", "week ▓▓░░░░░░░░ 24%"
        ctx, cache = "ctx 25% used", "cache 90%"
        every = {five, week, "Example", ctx, cache}
        for path, lost in (
            ("model", {"Example"}),
            ("model.display_name", {"Example"}),
            ("context_window", {ctx, cache}),
            ("context_window.remaining_percentage", {ctx}),
            ("context_window.current_usage", {cache}),
            ("rate_limits", {five, week}),
            ("rate_limits.five_hour", {five}),
            ("rate_limits.five_hour.used_percentage", {five}),
            ("rate_limits.seven_day", {week}),
            ("prompt_cache", set()),
            ("session_id", set()),
            ("transcript_path", set()),
        ):
            for bad in ([1], {"x": 1}, True, None, 5 if "percent" not in path else "5"):
                with self.subTest(path=path, bad=bad):
                    payload = self.payload()
                    *parents, last = path.split(".")
                    target = payload
                    for key in parents:
                        target = target[key]
                    target[last] = bad
                    output = "\n".join(self.run_script(payload))
                    for text in every - lost:
                        self.assertIn(text, output)
                    for text in lost:
                        self.assertNotIn(text, output)
        for payload in (b"", b"{bad", b"[]", b'"text"'):
            with self.subTest(payload=payload):
                self.assertEqual(self.run_script(payload), [""])

    def test_impossible_percent_is_left_out(self):
        for five in (150, 100.4, -5, 1e30):
            with self.subTest(five=five):
                usage = self.run_script(self.payload(five=five))[0]
                self.assertTrue(usage.lstrip().startswith("week "), usage)
        for five in (0, 100):
            with self.subTest(five=five):
                self.assertIn(f" {five}%", self.run_script(self.payload(five=five))[0])

    def test_impossible_reset_is_left_out(self):
        for reset in (0, -1, 1e30, (self.now + 7200) * 1000, self.now + 86400, "x"):
            with self.subTest(reset=reset):
                self.five_reset = reset
                usage = self.run_script(self.payload())[0]
                self.assertTrue(usage.lstrip().startswith("5h ▓▓▓▓░░░░░░ 41% · week"))

    def test_token_count_is_never_run(self):
        marker = self.home / "ran"
        for key in ("input_tokens", "cache_read_input_tokens"):
            for bad in (f"a[$(touch '{marker.as_posix()}')]", 1e300, -1):
                with self.subTest(key=key, bad=bad):
                    payload = self.payload()
                    payload["context_window"]["current_usage"][key] = bad
                    self.assertIn("ctx 25% used", self.run_script(payload)[1])
                    self.assertFalse(marker.exists())

    @unittest.skipUnless(sys.platform == "darwin", "bash 4.2 and later don't call date")
    def test_gnu_date_on_mac(self):
        fake = self.home / "bin/date"
        fake.parent.mkdir()
        fake.write_text(
            "#!/bin/sh\n"
            "case $1 in\n"
            '-d) exec /bin/date -r "${2#@}" "$3" ;;\n'
            '+*) exec /bin/date "$1" ;;\n'
            '*) echo "date: $2: No such file or directory" >&2; exit 1 ;;\n'
            "esac\n"
        )
        fake.chmod(0o755)
        usage = self.run_script(
            self.payload(), PATH=f"{fake.parent}{os.pathsep}{os.environ['PATH']}"
        )[0]
        self.assertIn(f"41% resets {self.five_at} · week", usage)
        self.assertTrue(usage.endswith(f"resets {self.week_at}"))


if __name__ == "__main__":
    unittest.main()
