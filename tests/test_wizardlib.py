import contextlib
import importlib.util
import io
import os
import re
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import click
from click.testing import CliRunner
from rich.console import Console
from rich.status import Status

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import wizardlib as w


class EnvTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "sub", ".env")

    def tearDown(self):
        self.dir.cleanup()

    def test_upsert_is_idempotent_private_and_round_trips(self):
        w.write_env(self.path, "A", "one")
        w.write_env(self.path, "B", "a b#$c")
        w.write_env(self.path, "A", "two")
        with open(self.path) as f:
            self.assertEqual(f.read(), "B='a b#$c'\nA='two'\n")
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(w.read_env(self.path, "A"), "two")
        self.assertEqual(w.read_env(self.path, "B"), "a b#$c")
        self.assertIsNone(w.read_env(self.path, "C"))

    @unittest.skipIf(os.name == "nt", "symlink creation requires Windows privileges")
    def test_writes_through_symlink(self):
        real = os.path.join(self.dir.name, "real.env")
        link = os.path.join(self.dir.name, "link.env")
        os.symlink(real, link)
        w.write_env(link, "A", "x")
        self.assertTrue(os.path.islink(link))
        self.assertEqual(w.read_env(real, "A"), "x")

    def test_rejects_newlines_and_bad_keys(self):
        with self.assertRaises(ValueError):
            w.write_env(self.path, "A", "x\nB=y")
        with self.assertRaises(ValueError):
            w.write_env(self.path, "A-B", "x")
        with self.assertRaises(ValueError):
            w.write_env(self.path, "A", "it's")

    def test_secret_file_is_private(self):
        p = os.path.join(self.dir.name, "d", "k")
        w.write_secret_file(p, "s")
        with open(p) as f:
            self.assertEqual(f.read(), "s")
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
            mode = stat.S_IMODE(os.stat(os.path.dirname(p)).st_mode)
            self.assertEqual(mode, 0o700)


class PromptTests(unittest.TestCase):
    """Drives the click prompts with CliRunner's input stream; the terminal
    check is patched out because that stream is not a TTY."""

    def setUp(self):
        patcher = mock.patch.object(w, "_require_terminal")
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_with(self, text, fn, *args, **kwargs):
        """Call fn with `text` as stdin; return (result, stdout, stderr)."""
        with CliRunner().isolation(input=text) as (out, err, _):
            result = fn(*args, **kwargs)
        return result, out.getvalue().decode(), err.getvalue().decode()

    def assert_stops(self, text, fn, *args):
        with (
            CliRunner().isolation(input=text) as (_, err, _),
            self.assertRaises(SystemExit) as cm,
        ):
            fn(*args)
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("Stopped. Re-run any time.", err.getvalue().decode())

    def test_ask_keeps_current_on_enter(self):
        value, out, _ = self.run_with("\n", w.ask, "Name", current="old")
        self.assertEqual(value, "old")
        self.assertIn("[Enter keeps current]", out)

    def test_ask_requires_a_value(self):
        value, out, _ = self.run_with("\n  \nnew\n", w.ask, "Name")
        self.assertEqual(value, "new")
        self.assertEqual(out.count("a value is required"), 2)

    def test_ask_optional_accepts_empty(self):
        value, _, _ = self.run_with("\n", w.ask, "Name", required=False)
        self.assertEqual(value, "")

    def test_ask_secret_is_hidden_and_retries(self):
        value, out, _ = self.run_with("\ns3cret\n", w.ask_secret, "Key")
        self.assertEqual(value, "s3cret")
        self.assertNotIn("s3cret", out)
        self.assertIn("a value is required", out)

    def test_ask_secret_keeps_current_without_showing_it(self):
        value, out, _ = self.run_with("\n", w.ask_secret, "Key", current="old-key")
        self.assertEqual(value, "old-key")
        self.assertIn("Key [Enter keeps current]", out)
        self.assertNotIn("old-key", out)

    def test_pause_and_confirm(self):
        self.assertIsNone(self.run_with("\n", w.pause)[0])
        self.assertTrue(self.run_with("y\n", w.confirm, "Go?")[0])
        self.assertFalse(self.run_with("\n", w.confirm, "Go?")[0])

    def test_closed_input_stops_every_prompt(self):
        for fn, args in (
            (w.ask, ("x",)),
            (w.ask_secret, ("x",)),
            (w.pause, ()),
            (w.confirm, ("x",)),
        ):
            with self.subTest(fn=fn.__name__):
                self.assert_stops("", fn, *args)

    def test_ctrl_c_stops_every_prompt(self):
        for fn, args, reader in (
            (w.ask, ("x",), "visible_prompt_func"),
            (w.ask_secret, ("x",), "hidden_prompt_func"),
            (w.pause, (), "visible_prompt_func"),
            (w.confirm, ("x",), "visible_prompt_func"),
        ):
            # Patched inside the isolation, which installs its own readers;
            # the input is not empty, so only the interrupt can stop it.
            with (
                self.subTest(fn=fn.__name__),
                CliRunner().isolation(input="y\n") as (_, err, _),
                mock.patch.object(
                    click.termui, reader, side_effect=KeyboardInterrupt
                ) as read,
                self.assertRaises(SystemExit) as cm,
            ):
                fn(*args)
            read.assert_called_once()
            self.assertEqual(cm.exception.code, 1)
            self.assertIn("Stopped. Re-run any time.", err.getvalue().decode())

    def test_stage_header_counts_stages(self):
        wiz = w.Wizard("T", 3)
        self.run_with("", wiz.stage, "First")
        _, out, _ = self.run_with("", wiz.stage, "Second")
        self.assertIn("Stage 2 of 3", out)
        self.assertIn("Second", out)

    def test_select_returns_choice(self):
        with mock.patch("questionary.select") as select:
            select.return_value.ask.return_value = "work"
            self.assertEqual(w.select("Account?", ["personal", "work"]), "work")
        select.assert_called_once_with("Account?", choices=["personal", "work"])

    def test_cancelled_select_stops(self):
        with mock.patch("questionary.select") as select:
            select.return_value.ask.return_value = None
            self.assert_stops("", w.select, "Account?", ["a", "b"])


class TerminalTests(unittest.TestCase):
    def test_no_terminal_exits_before_first_prompt(self):
        prompts = [
            mock.patch("click.prompt"),
            mock.patch("click.confirm"),
            mock.patch("questionary.select"),
        ]
        for name, call in (
            ("banner", lambda: w.Wizard("T", 1).banner()),
            ("ask", lambda: w.ask("x")),
            ("ask_secret", lambda: w.ask_secret("x")),
            ("pause", w.pause),
            ("confirm", lambda: w.confirm("x")),
            ("select", lambda: w.select("x", ["a"])),
        ):
            out, err = io.StringIO(), io.StringIO()
            with (
                self.subTest(name),
                mock.patch.object(sys, "stdin", io.StringIO("typed\n")),
                mock.patch.object(sys, "stdout", out),
                mock.patch.object(sys, "stderr", err),
                prompts[0] as prompt,
                prompts[1] as confirm,
                prompts[2] as select,
                self.assertRaises(SystemExit) as cm,
            ):
                call()
            self.assertEqual(cm.exception.code, 1)
            self.assertEqual(err.getvalue().count("\n"), 1)
            self.assertIn("needs an interactive terminal", err.getvalue())
            self.assertEqual(out.getvalue(), "")
            for m in (prompt, confirm, select):
                m.assert_not_called()


class TTYBuffer(io.StringIO):
    def isatty(self):
        return True


class LiteralLineTests(unittest.TestCase):
    """Text a user copies prints exactly as given, on one physical line."""

    CMD = (
        "ssh host 'cd ~/app && make' && curl -s \"https://e.com/api?a=1&b=2&c=3\" "
        "&& scp -p ~/" + "a" * 111 + " host:"
    )
    MESSAGES = (
        CMD,
        "brew install foo \\",
        "brew install foo \\\\",
        "brew install foo \\\\\\",
        "[bold]not markup[/] and [/] :key: [b]",
    )

    def load(self, width, out=None):
        """A fresh library on a `width`-column terminal, as a wizard sees it."""
        out = out or TTYBuffer()
        spec = importlib.util.spec_from_file_location("wizardlib_lines", w.__file__)
        lib = importlib.util.module_from_spec(spec)
        env = {"COLUMNS": str(width), "TERM": "xterm-256color"}
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(sys, "stdout", out),
            mock.patch.object(sys, "stderr", out),
        ):
            os.environ.pop("NO_COLOR", None)
            spec.loader.exec_module(lib)
        return lib, out

    def capture(self, lib, out, fn):
        out.seek(0)
        out.truncate()
        with (
            mock.patch.object(sys, "stdout", out),
            mock.patch.object(sys, "stderr", out),
            contextlib.suppress(SystemExit),
        ):
            fn()
        return out.getvalue()

    def plain(self, text):
        return re.sub(r"\x1b\[[0-9;]*m", "", text)

    def helpers(self, lib):
        """Each output path with the exact text it should print before msg."""
        return {
            "say": (lib.say, "  "),
            "step": (lib.step, f"  {lib.BULLET} "),
            "note": (lib.note, "  "),
            "warn": (lib.warn, f"  {lib.WARN} "),
            "ok": (lib.ok, f"  {lib.CHECK} "),
            "die": (lib.die, f"  {lib.CROSS} "),
            "show_url": (lib.show_url, f"  {lib.OPEN} open "),
        }

    def test_every_helper_prints_the_exact_text_on_one_line(self):
        self.assertEqual(len(self.CMD), 200)
        for width in (80, 40):
            lib, out = self.load(width)
            for name, (fn, prefix) in self.helpers(lib).items():
                for msg in self.MESSAGES:
                    with self.subTest(width=width, helper=name, msg=msg[:30]):
                        got = self.capture(lib, out, lambda: fn(msg))
                        self.assertEqual(self.plain(got), f"{prefix}{msg}\n")

    def test_summary_lines_print_the_exact_text_on_one_line(self):
        for width in (80, 40):
            lib, out = self.load(width)
            for msg in self.MESSAGES:
                with self.subTest(width=width, msg=msg[:30]):
                    wiz = lib.Wizard("T", 1)
                    wiz.written.append(("KEY", msg))
                    wiz.todo.append(msg)
                    lines = self.plain(
                        self.capture(lib, out, lambda: wiz.finish(ok=False))
                    ).splitlines()
                    self.assertIn(f"  wrote KEY {lib.ARROW} {msg}", lines)
                    self.assertIn(f"    - {msg}", lines)
                    self.assertFalse([x for x in lines if "│" in x or "|" in x])

    def test_ansi_constants_in_a_message_still_render(self):
        lib, out = self.load(80)
        self.assertEqual(lib.BOLD, "\x1b[1m")
        msg = f"Project ID: {lib.BOLD}abc-123{lib.RESET} port 8080 /tmp/x"
        self.assertEqual(self.capture(lib, out, lambda: lib.say(msg)), f"  {msg}\n")
        for name, (fn, prefix) in self.helpers(lib).items():
            with self.subTest(helper=name):
                got = self.capture(lib, out, lambda: fn(msg))
                self.assertIn(f"{lib.BOLD}abc-123{lib.RESET}", got)
                self.assertEqual(self.plain(got), self.plain(f"{prefix}{msg}\n"))

    def test_narrow_consoles_keep_long_headings_whole(self):
        name = "A stage name that is much longer than the thirty columns"
        for encoding in ("ascii", "cp1252"):
            for width in (30, 10):
                with self.subTest(encoding=encoding, width=width):
                    stream = io.TextIOWrapper(io.BytesIO(), encoding=encoding)
                    lib, out = self.load(width, stream)
                    with (
                        mock.patch.object(sys, "stdout", out),
                        mock.patch.object(sys, "stderr", out),
                        mock.patch.object(lib, "_require_terminal"),
                        mock.patch.object(lib, "pause"),
                    ):
                        wiz = lib.Wizard(name, 3, intro=[name])
                        wiz.banner()
                        wiz.stage(name)
                        wiz.finish(ok=False)
                        wiz.finish(ok=True)
                    out.flush()
                    lines = self.plain(out.buffer.getvalue().decode(encoding))
                    lines = lines.splitlines()
                    self.assertIn(name, lines)  # banner title
                    self.assertIn(f"> Stage 1 of 3 - {name}", lines)
                    self.assertIn("! Finished with steps left", lines)
                    self.assertIn("ok Done", lines)
                    # rich keeps the last column free on a legacy Windows
                    # console (any non-VT stream there, as on CI).
                    rule = width - lib.console.legacy_windows
                    self.assertIn("-" * rule, lines)


class StatusTests(unittest.TestCase):
    def test_status_wraps_the_block(self):
        out = io.StringIO()
        console = Console(file=out, force_terminal=True)
        with mock.patch.object(w, "console", console), w.status("Working") as s:
            ran = True
        self.assertTrue(ran)
        self.assertIsInstance(s, Status)
        self.assertIn("Working", out.getvalue())


class EncodingTests(unittest.TestCase):
    def load(self, encoding):
        """Import a fresh copy of the library with console streams in `encoding`."""
        out = io.TextIOWrapper(io.BytesIO(), encoding=encoding)
        err = io.TextIOWrapper(io.BytesIO(), encoding=encoding)
        spec = importlib.util.spec_from_file_location("wizardlib_enc", w.__file__)
        lib = importlib.util.module_from_spec(spec)
        with (
            mock.patch.object(sys, "stdout", out),
            mock.patch.object(sys, "stderr", err),
        ):
            spec.loader.exec_module(lib)
        return lib, out, err

    def test_narrow_consoles_get_ascii_output(self):
        for encoding in ("cp1252", "ascii"):
            with self.subTest(encoding=encoding), tempfile.TemporaryDirectory() as d:
                lib, out, err = self.load(encoding)
                with (
                    mock.patch.object(sys, "stdout", out),
                    mock.patch.object(sys, "stderr", err),
                    mock.patch.object(
                        click.termui, "visible_prompt_func", return_value=""
                    ),
                    mock.patch.object(lib, "_require_terminal"),
                ):
                    for helper in (lib.say, lib.step, lib.note, lib.warn, lib.ok):
                        helper("msg")
                    lib.show_url("https://example.com")
                    with self.assertRaises(SystemExit):
                        lib.die("msg")
                    # A terminal console draws the spinner frames.
                    term = Console(file=out, force_terminal=True)
                    with mock.patch.object(lib, "console", term), lib.status("msg"):
                        time.sleep(0.2)
                    wiz = lib.Wizard("Title", 1, intro=["intro"])
                    wiz.banner()
                    wiz.stage("Stage")
                    wiz.write_env(os.path.join(d, ".env"), "KEY", "value")
                    wiz.todo.append("item")
                    wiz.finish(ok=True)
                    wiz.finish(ok=False)
                    out.flush()
                    err.flush()

    def test_utf8_consoles_keep_glyphs(self):
        lib, _, _ = self.load("utf-8")
        self.assertEqual((lib.STAGE, lib.CHECK, lib.ARROW), ("▸", "✓", "→"))


if __name__ == "__main__":
    unittest.main()
