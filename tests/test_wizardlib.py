import contextlib
import importlib.util
import io
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

import click
from click.testing import CliRunner
from prompt_toolkit.application import create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output.vt100 import Vt100_Output
from rich.console import Console
from rich.status import Status

BIN = Path(__file__).resolve().parent.parent / "bin"
sys.path.insert(0, str(BIN))
import wizardlib as w


def setUpModule():
    # Every Wizard() prunes old recordings; keep the tests off the real ones,
    # including fresh library copies that read the home directory on import.
    home = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(home.cleanup)
    env = mock.patch.dict(os.environ, {"HOME": home.name, "USERPROFILE": home.name})
    env.start()
    unittest.addModuleCleanup(env.stop)
    rec = mock.patch.object(w, "RECORDINGS", Path(home.name) / "recordings")
    rec.start()
    unittest.addModuleCleanup(rec.stop)


def drive_select(lib, stream, prompt, choices):
    """Run the real select list on a terminal writing to `stream`, press Down
    then Enter, and return (answer, text shown without escape codes)."""
    output = Vt100_Output(stream, lambda: Size(rows=24, columns=200))
    with (
        create_pipe_input() as keys,
        create_app_session(input=keys, output=output),
        mock.patch.object(lib, "_require_terminal"),
        mock.patch.object(sys, "stdout", stream),
    ):
        keys.send_text("\x1b[B\r")
        answer = lib.select(prompt, choices)
    stream.flush()
    shown = stream.buffer.getvalue().decode(stream.encoding)
    return answer, re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", shown)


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
        self.assertIn("[Enter keeps old]", out)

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


class UTF8TTYBuffer(TTYBuffer):
    encoding = "utf-8"  # a plain StringIO has none, which selects ASCII glyphs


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
        "name\tvalue\t\tend",
        "{key} ${HOME} %s 100% %(x)d",
        "café → 日本 ✓",
        "[link=https://example.com]docs[/link]",
        "port 8080, 3.14, 0x1F, 1,000, None True",
        "https://example.com/a_(b)?q=%20&r=[1]#frag",
        "/opt/my app/x.conf C:\\Program Files\\new\\table.txt",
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
        for width, buffer in ((80, TTYBuffer), (40, TTYBuffer), (80, UTF8TTYBuffer)):
            lib, out = self.load(width, buffer())
            self.assertEqual(lib.CHECK, "✓" if buffer is UTF8TTYBuffer else "ok")
            for name, (fn, prefix) in self.helpers(lib).items():
                for msg in self.MESSAGES:
                    with self.subTest(width=width, helper=name, msg=msg[:30]):
                        got = self.capture(lib, out, lambda: fn(msg))
                        self.assertEqual(self.plain(got), f"{prefix}{msg}\n")

    def test_prompts_show_the_exact_text(self):
        lib, out = self.load(80, UTF8TTYBuffer())
        for name, fn, reader, suffix in (
            ("ask", lib.ask, "visible_prompt_func", " "),
            ("ask_secret", lib.ask_secret, "hidden_prompt_func", " "),
            ("pause", lib.pause, "visible_prompt_func", " "),
            ("confirm", lib.confirm, "visible_prompt_func", " [y/N]: "),
        ):
            for msg in self.MESSAGES:
                with (
                    self.subTest(prompt=name, msg=msg[:30]),
                    mock.patch.object(lib, "_require_terminal"),
                    mock.patch.object(click.termui, reader, return_value="y") as read,
                ):
                    self.capture(lib, out, lambda: fn(msg))
                    read.assert_called_once_with(f"  {msg}{suffix}")
        for msg in self.MESSAGES:
            if "\t" in msg or len(msg) > 190:  # select's docstring rules these out
                continue
            with self.subTest(prompt="select", msg=msg[:30]):
                stream = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
                answer, shown = drive_select(lib, stream, msg, ["one", "two"])
                self.assertEqual(answer, "two")
                self.assertIn(f"? {msg} ", shown)

    def test_control_characters_that_move_the_cursor_are_dropped(self):
        lib, out = self.load(80)
        for name, (fn, prefix) in self.helpers(lib).items():
            with self.subTest(helper=name):
                got = self.capture(lib, out, lambda: fn("a\rb\ac\bd\ve\ff\tg"))
                self.assertEqual(self.plain(got), f"{prefix}abcdef\tg\n")

    def test_write_env_line_prints_the_exact_path(self):
        lib, out = self.load(80)
        with mock.patch.object(lib, "write_env"):
            wiz = lib.Wizard("T", 1)
            got = self.capture(lib, out, lambda: wiz.write_env("/tmp/a\tb", "KEY", "v"))
        self.assertEqual(self.plain(got), f"  {lib.CHECK} wrote KEY {lib.ARROW} /tmp/a\tb\n")

    def banner(self, intro):
        lib, out = self.load(80)
        with mock.patch.object(lib, "_require_terminal"), mock.patch.object(lib, "pause"):
            got = self.capture(lib, out, lib.Wizard("T", 1, intro=intro).banner)
        return self.plain(got).splitlines()

    def test_banner_keeps_long_intro_lines_whole(self):
        for path in ("/opt/" + "a" * 90 + "/x.conf", "/opt/my app/" + "b c/" * 25 + "x.conf"):
            with self.subTest(path=path[:15]):
                lines = self.banner(["Short line", path])
                self.assertIn(path, lines)
                self.assertIn("Short line", lines)
                self.assertIn("Stop any time with Ctrl-C and re-run later.", lines)

    def test_banner_boxes_an_intro_that_fits(self):
        # 80 columns less two borders, two spaces of padding, and the column
        # rich keeps free on a legacy Windows console.
        lines = self.banner(["x" * 75])
        self.assertTrue([x for x in lines if re.fullmatch(r"\W x{75} *\W", x)], lines)

    def test_summary_lines_print_the_exact_text_on_one_line(self):
        for width, buffer in ((80, TTYBuffer), (40, TTYBuffer), (80, UTF8TTYBuffer)):
            lib, out = self.load(width, buffer())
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

    def test_ansi_constants_are_empty_without_a_terminal(self):
        lib, _ = self.load(80, io.StringIO())
        names = ("BOLD", "DIM", "RESET", "BLUE", "GREEN", "YELLOW", "RED")
        self.assertEqual([getattr(lib, n) for n in names], [""] * len(names))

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

    def test_unencodable_caller_text_is_replaced(self):
        text = "Zażółć → 日本"
        for encoding in ("cp1252", "ascii"):
            shown = text.encode(encoding, "replace").decode(encoding)
            lib, out, err = self.load(encoding)
            wiz = lib.Wizard(text, 1, intro=[text])
            wiz.written.append(("KEY", text))
            wiz.todo.append(text)
            calls = {
                **{f.__name__: f for f in (lib.say, lib.step, lib.note, lib.warn, lib.ok)},
                "show_url": lib.show_url,
                "die": lib.die,
                "banner": lambda _: wiz.banner(),
                "stage": wiz.stage,
                "finish": lambda _: wiz.finish(ok=False),
            }
            for name, fn in calls.items():
                with (
                    self.subTest(encoding=encoding, call=name),
                    mock.patch.object(sys, "stdout", out),
                    mock.patch.object(sys, "stderr", err),
                    mock.patch.object(lib, "_require_terminal"),
                    mock.patch.object(lib, "pause"),
                    contextlib.suppress(SystemExit),
                ):
                    stream = err if name == "die" else out
                    stream.flush()
                    start = len(stream.buffer.getvalue())
                    fn(text)
                    stream.flush()
                    got = stream.buffer.getvalue()[start:].decode(encoding)
                    self.assertIn(shown, got)
            with self.subTest(encoding=encoding, call="status"):
                term = Console(file=out, force_terminal=True)
                with mock.patch.object(lib, "console", term), lib.status(text):
                    pass
                out.flush()
            for fn, reader in (
                (lib.ask, "visible_prompt_func"),
                (lib.ask_secret, "hidden_prompt_func"),
                (lib.pause, "visible_prompt_func"),
                (lib.confirm, "visible_prompt_func"),
            ):
                # getpass opens the terminal itself, so the prompt has to be
                # encodable before it gets there.
                with (
                    self.subTest(encoding=encoding, call=fn.__name__),
                    mock.patch.object(sys, "stdout", out),
                    mock.patch.object(lib, "_require_terminal"),
                    mock.patch.object(click.termui, reader, return_value="y") as read,
                ):
                    fn(text)
                    self.assertIn(shown, read.call_args.args[0])

    def test_select_on_narrow_consoles(self):
        for encoding, pointer in (("cp1252", "»"), ("ascii", ">"), ("utf-8", "»")):
            with self.subTest(encoding=encoding):
                lib, out, _ = self.load(encoding)
                answer, shown = drive_select(lib, out, "Which → one?", ["a", "日本"])
                self.assertEqual(answer, "日本")  # the caller gets its own text back
                arrow = "→" if encoding == "utf-8" else "?"
                self.assertIn(f"? Which {arrow} one?", shown)
                self.assertIn(f"{pointer} a", shown)

    def test_utf8_consoles_keep_glyphs(self):
        lib, _, _ = self.load("utf-8")
        self.assertEqual((lib.STAGE, lib.CHECK, lib.ARROW), ("▸", "✓", "→"))


FAKE_SCREENCAPTURE = """\
import os, sys, time
with open(sys.argv[-1], "w") as f:
    f.write(f"fake video pid={os.getpid()}")
try:
    while True:
        time.sleep(0.05)
except KeyboardInterrupt:
    pass
"""

WIZARD_PRELUDE = """\
import json, os, sys
from pathlib import Path
from click.testing import CliRunner
sys.path.insert(0, os.environ["WIZARDLIB_DIR"])
import wizardlib as w
w.RECORDINGS = Path(os.environ["REC_DIR"])
w.SCREENCAPTURE = json.loads(os.environ["REC_CMD"])
w.WHISPER = json.loads(os.environ["REC_WHISPER"])
w.WHISPER_MODELS = Path(os.environ["REC_MODELS"])
w.AFCONVERT = json.loads(os.environ["REC_AFCONVERT"])
w._require_terminal = lambda: None
"""

# afconvert stand-in: the "audio" is the fake movie's text.
FAKE_AFCONVERT = """\
import shutil, sys
shutil.copyfile(sys.argv[-2], sys.argv[-1])
"""

# whisper-cli stand-in: one phrase naming the segment it heard and one silence
# marker. Like the real one, a segment starts early, at the end of the silence
# before it; DTW token timing (t_dtw, in centiseconds) has the true start.
FAKE_WHISPER = """\
import json, os, re, sys
def arg(flag):
    return sys.argv[sys.argv.index(flag) + 1]
args = {flag: arg(flag) for flag in ("-m", "-f", "-of")}
if not os.path.isfile(args["-m"]) or "-ojf" not in sys.argv:
    sys.exit(2)
heard = open(args["-f"]).read()
if "mic=1" not in heard:
    sys.exit(3)
segment = re.search(r"\\d{3}\\.(mov|mp4)", heard).group()
dtw = 180 if "--dtw" in sys.argv and arg("--dtw") == "tiny" else -1
phrases = [
    {"offsets": {"from": 0, "to": 2900}, "text": f" Said in {segment}.", "tokens": [
        {"text": "[_BEG_]", "t_dtw": 0}, {"text": " Said", "t_dtw": dtw},
    ]},
    {"offsets": {"from": 2900, "to": 4000}, "text": " [BLANK_AUDIO]", "tokens": []},
]
with open(args["-of"] + ".json", "w") as f:
    json.dump({"transcription": phrases}, f)
"""

NO_PERMISSION = [sys.executable, "-c", "raise SystemExit(1)"]
skip_sigint = unittest.skipIf(os.name == "nt", "stops the recorder with SIGINT")


def recorder_pids(run):
    return [int(m) for p in run.glob("*.mov") for m in re.findall(r"pid=(\d+)", p.read_text())]


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class RecordTests(unittest.TestCase):
    """Runs small wizards in a child process, as a user would, with a fake
    screencapture that writes a file and exits on SIGINT."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.rec = self.tmp / "recordings"
        fakes = {}
        for name, source in (
            ("screencapture", FAKE_SCREENCAPTURE),
            ("afconvert", FAKE_AFCONVERT),
            ("whisper", FAKE_WHISPER),
        ):
            (self.tmp / f"fake_{name}.py").write_text(source)
            fakes[name] = [sys.executable, str(self.tmp / f"fake_{name}.py")]
        self.fake, self.whisper = fakes["screencapture"], fakes["whisper"]
        self.afconvert = fakes["afconvert"]
        self.model = self.tmp / "models" / "ggml-tiny.bin"
        self.model.parent.mkdir()
        self.model.write_text("fake model")

    def wizard(self, body, args, cmd=None, env=None):
        script = self.tmp / "wizard.py"
        script.write_text(WIZARD_PRELUDE + textwrap.dedent(body))
        env = {
            **{k: v for k, v in os.environ.items() if k != "SSH_CONNECTION"},
            "WIZARDLIB_DIR": str(BIN),
            "REC_DIR": str(self.rec),
            "REC_CMD": json.dumps(cmd or self.fake),
            "REC_WHISPER": json.dumps(self.whisper),
            "REC_MODELS": str(self.model.parent),
            "REC_AFCONVERT": json.dumps(self.afconvert),
            "PYTHONIOENCODING": "utf-8",
            **(env or {}),
        }
        return {
            "args": [sys.executable, "-B", str(script), *args],
            "text": True,
            "encoding": "utf-8",
            "env": env,
        }

    def run_wizard(self, body, *args, cmd=None, env=None):
        return subprocess.run(
            **self.wizard(body, args, cmd, env),
            capture_output=True,
            timeout=60,
            check=False,
        )

    def kill_wizard_mid_stage(self, kill):
        """Start a recording wizard, kill it with `kill(proc)` once the
        recorder is up, and return (proc, stdout, run, recorder pids)."""
        body = """\
            import time
            wiz = w.Wizard("Demo", 1)
            wiz.stage("Only")
            print("READY", flush=True)
            time.sleep(60)
        """
        proc = subprocess.Popen(
            **self.wizard(body, ["--record"]), stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        pids = []
        try:
            for line in proc.stdout:  # the stage heading comes first
                if line.strip() == "READY":
                    break
            [run] = self.runs()
            pids = recorder_pids(run)
            self.assertEqual(len(pids), 1)
            kill(proc)
            out, _ = proc.communicate(timeout=30)
            deadline = time.monotonic() + 5
            while alive(pids[0]) and time.monotonic() < deadline:
                time.sleep(0.05)
            return proc, out, run, [p for p in pids if alive(p)]
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
            for pid in pids:  # never leave a recorder behind, even on failure
                if alive(pid):
                    os.kill(pid, signal.SIGKILL)

    def runs(self):
        return sorted(self.rec.iterdir()) if self.rec.exists() else []

    def events(self, run):
        lines = (run / "steps.jsonl").read_text().splitlines()
        return [json.loads(line) for line in lines]

    def test_record_flag_is_consumed_and_recording_is_off_without_it(self):
        body = """\
            wiz = w.Wizard("Demo", 1)
            print("ARGV", json.dumps(sys.argv[1:]))
            wiz.todo.append("x")
            wiz.finish(ok=False)
        """
        for args, recorded in ((["--name", "x"], False), (["--record", "--name", "x"], True)):
            with self.subTest(args=args):
                proc = self.run_wizard(body, *args, cmd=NO_PERMISSION)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                argv = proc.stdout.split("ARGV ", 1)[1].splitlines()[0]
                self.assertEqual(json.loads(argv), ["--name", "x"])
                self.assertEqual(len(self.runs()), int(recorded))

    @skip_sigint
    def test_private_block_and_secret_prompt_split_the_video(self):
        proc = self.run_wizard(
            """\
            wiz = w.Wizard("Demo wizard", 2)
            typed = "\\n\\ny\\ns3cret-value\\nhidden-account\\nshown-region\\n"
            with CliRunner().isolation(input=typed):
                wiz.stage("One")
                w.pause("Ready?")
                with w.private("sign in"):
                    w.pause("Signed in?")
                wiz.stage("Two")
                w.confirm("Go?")
                w.ask_secret("Key")
                w.ask("Account", private=True)
                w.ask("Region")
            wiz.todo.append("revoke the old key")
            wiz.finish(ok=False)
            # While the wizard still runs, so its watchdogs can't cover for stop().
            import glob, re
            movies = glob.glob(os.path.join(os.environ["REC_DIR"], "*", "*.mov"))
            pids = [int(m) for f in movies for m in re.findall(r"pid=(\\d+)", open(f).read())]
            def alive(pid):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    return False
                return True
            print("RECORDERS", len(pids), "LEFT", json.dumps([p for p in pids if alive(p)]))
            """,
            "--record",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("RECORDERS 3 LEFT []", proc.stdout)
        [run] = self.runs()
        self.assertTrue(run.name.startswith("demo-wizard-"), run.name)
        files = sorted(p.name for p in run.iterdir())
        self.assertEqual(files, ["000.mov", "001.mov", "002.mov", "steps.jsonl"])
        self.assertIn(f"recording kept in {run}", proc.stdout)

        got = [
            (e["event"], e["segment"], e.get("prompt") or e.get("name"))
            for e in self.events(run)
        ]
        self.assertEqual(
            got,
            [
                ("stage", "000.mov", "One"),
                ("pause", "000.mov", "Ready?"),
                ("private start", "000.mov", None),
                ("pause", None, "Signed in?"),
                ("private end", "001.mov", None),
                ("stage", "001.mov", "Two"),
                ("confirm", "001.mov", "Go?"),
                ("ask_secret", "001.mov", "Key"),
                ("ask_secret end", "002.mov", None),
                ("ask", "002.mov", "Account"),
                ("ask", "002.mov", "Region"),
                ("todo", "002.mov", None),
                ("warn", "002.mov", None),  # "still to do by hand:"
                ("finish", "002.mov", None),
            ],
        )
        events = self.events(run)
        self.assertEqual(events[2]["reason"], "sign in")
        self.assertIs(events[6]["answer"], True)
        self.assertNotIn("answer", events[9])
        self.assertEqual(events[10]["answer"], "shown-region")
        self.assertEqual(events[11]["item"], "revoke the old key")
        self.assertIs(events[13]["ok"], False)
        for e in events:
            if e["segment"] is None:
                self.assertIsNone(e["offset"])
            else:
                self.assertGreaterEqual(e["offset"], 0)
        elapsed = [e["elapsed"] for e in events]
        self.assertEqual(elapsed, sorted(elapsed))

        for path in run.iterdir():
            data = path.read_bytes()
            self.assertNotIn(b"s3cret-value", data, path.name)
            self.assertNotIn(b"hidden-account", data, path.name)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path.name)
        self.assertEqual(stat.S_IMODE(run.stat().st_mode), 0o700)

    @skip_sigint
    def test_clean_finish_deletes_the_run(self):
        proc = self.run_wizard(
            """\
            wiz = w.Wizard("Demo", 1)
            wiz.stage("Only")
            wiz.finish(ok=True)
            """,
            "--record",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.runs(), [])
        self.assertNotIn("recording kept", proc.stdout)

    @skip_sigint
    def test_runs_that_end_badly_are_kept(self):
        endings = {
            "todo": ('wiz.todo.append("x")\nwiz.finish(ok=True)', 0, "finish"),
            "not ok": ("wiz.finish(ok=False)", 0, "finish"),
            "die": ('w.die("boom")', 1, "die"),
            # Python re-raises an uncaught Ctrl-C as death by SIGINT.
            "ctrl-c": ("raise KeyboardInterrupt", -2, "exception"),
            "exception": ('raise RuntimeError("bug")', 1, "exception"),
        }
        for name, (ending, code, last) in endings.items():
            with self.subTest(name):
                for run in self.runs():
                    for p in run.iterdir():
                        p.unlink()
                    run.rmdir()
                body = 'wiz = w.Wizard("Demo", 1)\nwiz.stage("Only")\n' + ending
                proc = self.run_wizard(body, "--record")
                self.assertEqual(proc.returncode, code, proc.stderr)
                [run] = self.runs()
                self.assertIn(f"recording kept in {run}", proc.stdout)
                self.assertTrue((run / "000.mov").exists())
                self.assertEqual(self.events(run)[-1]["event"], last)
                pids = recorder_pids(run)
                self.assertEqual(len(pids), 1)
                self.assertEqual([p for p in pids if alive(p)], [], "recorder outlived the wizard")

    def test_ctrl_c_outside_a_prompt_stops_without_a_traceback(self):
        places = {
            "status": 'with w.status("Working"):\n    raise KeyboardInterrupt',
            "between prompts": "raise KeyboardInterrupt",
        }
        for name, interrupt in places.items():
            for args in ([], ["--record"]):
                with self.subTest(name, args=args):
                    body = 'wiz = w.Wizard("Demo", 1)\n' + interrupt
                    proc = self.run_wizard(body, *args, cmd=NO_PERMISSION)
                    self.assertNotIn("Traceback", proc.stderr)
                    self.assertIn("Stopped. Re-run any time.", proc.stderr)
                    if args:  # still logged, and still the exit status of a Ctrl-C
                        self.assertNotIn(proc.returncode, (0, 1))
                        last = self.events(self.runs()[-1])[-1]
                        self.assertEqual(last["event"], "exception")
                        self.assertEqual(last["type"], "KeyboardInterrupt")
                    else:
                        self.assertEqual(proc.returncode, 1)

    def test_other_exceptions_still_show_a_traceback(self):
        proc = self.run_wizard('w.Wizard("Demo", 1)\nraise RuntimeError("bug")')
        self.assertEqual(proc.returncode, 1)
        self.assertIn("RuntimeError: bug", proc.stderr)
        self.assertNotIn("Stopped", proc.stderr)

    @skip_sigint
    def test_sigterm_stops_the_recorder_and_keeps_the_run(self):
        proc, out, run, left = self.kill_wizard_mid_stage(lambda p: p.send_signal(signal.SIGTERM))
        self.assertEqual(left, [], "recorder outlived the wizard")
        self.assertEqual(proc.returncode, 128 + signal.SIGTERM)
        self.assertIn(f"recording kept in {run}", out)
        self.assertEqual(stat.S_IMODE((run / "000.mov").stat().st_mode), 0o600)

    @skip_sigint
    def test_sigkill_stops_the_recorder(self):
        proc, _, _, left = self.kill_wizard_mid_stage(lambda p: p.kill())
        self.assertEqual(proc.returncode, -signal.SIGKILL)
        self.assertEqual(left, [], "recorder outlived the wizard")

    def test_nothing_typed_inside_private_is_logged(self):
        proc = self.run_wizard(
            """\
            import types
            w.questionary.select = lambda *a, **k: types.SimpleNamespace(
                ask=lambda: "picked-in-private"
            )
            wiz = w.Wizard("Demo", 1)
            typed = "123456\\n\\npaused-in-private\\ny\\nshown-region\\n"
            with CliRunner().isolation(input=typed):
                with w.private("sign in"):
                    w.ask("MFA code")
                    w.ask("Account", current="kept-in-private")
                    w.pause("Signed in?")
                    w.confirm("Trusted device?")
                    w.select("Which account?", ["a", "picked-in-private"])
                w.ask("Region")
            wiz.todo.append("x")
            wiz.finish(ok=False)
            """,
            "--record",
            cmd=NO_PERMISSION,  # the log rule holds without video too
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        [run] = self.runs()
        events = self.events(run)
        got = [(e["event"], e.get("prompt"), "answer" in e) for e in events[:7]]
        self.assertEqual(
            got,
            [
                ("private start", None, False),
                ("ask", "MFA code", False),
                ("ask", "Account", False),
                ("pause", "Signed in?", False),
                ("confirm", "Trusted device?", False),
                ("select", "Which account?", False),
                ("private end", None, False),
            ],
        )
        self.assertEqual(events[7]["answer"], "shown-region")
        log = (run / "steps.jsonl").read_text()
        for value in ("123456", "kept-in-private", "paused-in-private", "picked-in-private"):
            self.assertNotIn(value, log)

    def test_record_works_with_a_click_wizard(self):
        proc = self.run_wizard(
            """\
            import click

            @click.command()
            @click.option("--name")
            def main(name):
                wiz = w.Wizard("Demo", 1)
                print("NAME", name)
                wiz.todo.append("x")
                wiz.finish(ok=False)

            main()
            """,
            "--record",
            "--name",
            "x",
            cmd=NO_PERMISSION,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("NAME x", proc.stdout)
        self.assertEqual(len(self.runs()), 1)

    @skip_sigint
    def test_caught_exception_inside_private_resumes_the_video(self):
        proc = self.run_wizard(
            """\
            wiz = w.Wizard("Demo", 2)
            wiz.stage("One")
            try:
                with w.private("sign in"):
                    raise ValueError("bad code")
            except ValueError:
                pass
            wiz.stage("Two")
            wiz.todo.append("x")
            wiz.finish(ok=False)
            """,
            "--record",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        [run] = self.runs()
        got = [(e["event"], e["segment"]) for e in self.events(run)[:4]]
        self.assertEqual(
            got,
            [
                ("stage", "000.mov"),
                ("private start", "000.mov"),
                ("private end", "001.mov"),
                ("stage", "001.mov"),
            ],
        )

    @skip_sigint
    def test_exit_inside_private_starts_no_new_segment(self):
        proc = self.run_wizard(
            """\
            wiz = w.Wizard("Demo", 1)
            wiz.stage("Only")
            with w.private("sign in"):
                w.die("gave up")
            """,
            "--record",
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        [run] = self.runs()
        self.assertEqual(sorted(p.name for p in run.iterdir()), ["000.mov", "steps.jsonl"])
        got = [(e["event"], e["segment"]) for e in self.events(run)]
        self.assertEqual(
            got,
            [
                ("stage", "000.mov"),
                ("private start", "000.mov"),
                ("die", None),
                ("private end", None),
            ],
        )

    @skip_sigint
    def test_watchdog_ignores_modules_in_the_working_directory(self):
        work = self.tmp / "work"
        work.mkdir()
        marker = self.tmp / "planted-ran"
        (work / "threading.py").write_text(f"open({str(marker)!r}, 'w').close()\n")
        kwargs = self.wizard(
            """\
            wiz = w.Wizard("Demo", 1)
            wiz.stage("Only")
            wiz.todo.append("keep the run")
            wiz.finish(ok=True)
            """,
            ["--record"],
        )
        proc = subprocess.run(**kwargs, cwd=work, capture_output=True, timeout=60, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(marker.exists())
        [run] = self.runs()
        self.assertIn("000.mov", [p.name for p in run.iterdir()])

    @skip_sigint
    def test_finish_inside_private_starts_no_new_segment(self):
        proc = self.run_wizard(
            """\
            wiz = w.Wizard("Demo", 1)
            wiz.stage("Only")
            with w.private("sign in"):
                wiz.finish(ok=False)
            """,
            "--record",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        [run] = self.runs()
        self.assertEqual(sorted(p.name for p in run.iterdir()), ["000.mov", "steps.jsonl"])
        self.assertNotIn(w.PERMISSION_HINT, proc.stdout)

    @skip_sigint
    def test_a_second_wizard_logs_an_exception_once(self):
        proc = self.run_wizard(
            """\
            first = w.Wizard("First", 1)
            first.finish(ok=False)
            second = w.Wizard("Second", 1)
            raise ValueError("boom")
            """,
            "--record",
        )
        self.assertNotEqual(proc.returncode, 0)
        last = self.runs()[-1]
        got = [e["event"] for e in self.events(last)]
        self.assertEqual(got.count("exception"), 1, got)

    def test_unreadable_recordings_path_does_not_stop_wizards(self):
        self.rec.write_text("not a directory")
        with mock.patch.object(w, "RECORDINGS", self.rec):
            w.Wizard("Demo", 1)  # raised NotADirectoryError before

    @unittest.skipIf(os.name == "nt", "symlinks need extra rights on Windows")
    def test_prune_leaves_symlink_targets_alone(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep")
        stamp = time.time() - 30 * 86400
        os.utime(outside, (stamp, stamp))
        self.rec.mkdir()
        (self.rec / "link").symlink_to(outside, target_is_directory=True)
        with mock.patch.object(w, "RECORDINGS", self.rec):
            w.Wizard("Demo", 1)
        self.assertEqual((outside / "keep.txt").read_text(), "keep")

    def test_old_kept_runs_are_pruned_at_start(self):
        with mock.patch.object(w, "RECORDINGS", self.rec):
            now = time.time()
            for name, days in (("old", 15), ("recent", 13)):
                (self.rec / name).mkdir(parents=True)
                (self.rec / name / "steps.jsonl").write_text("{}\n")
                stamp = now - days * 86400
                os.utime(self.rec / name, (stamp, stamp))
            w.Wizard("Demo", 1)
        self.assertEqual([p.name for p in self.runs()], ["recent"])

    def test_missing_permission_warns_once_and_continues(self):
        proc = self.run_wizard(
            """\
            wiz = w.Wizard("Demo", 1)
            with CliRunner().isolation(input="s3cret-value\\n"):
                with w.private("sign in"):
                    pass
                w.ask_secret("Key")
            print("continued")
            wiz.todo.append("x")
            wiz.finish(ok=False)
            """,
            "--record",
            cmd=NO_PERMISSION,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.count("System Settings"), 1, proc.stdout)
        self.assertIn("continued", proc.stdout)
        [run] = self.runs()
        self.assertEqual([p.name for p in run.iterdir()], ["steps.jsonl"])

    def test_over_ssh_the_run_only_logs_for_a_client(self):
        before = time.time()
        proc = self.run_wizard(
            """\
            wiz = w.Wizard("Demo", 1)
            with CliRunner().isolation(input="\\ns3cret-value\\n"):
                wiz.stage("Only")
                with w.private("sign in"):
                    w.pause("Signed in?")
                w.ask_secret("Key")
            wiz.todo.append("x")
            wiz.finish(ok=False)
            """,
            "--record",
            env={"SSH_CONNECTION": "192.0.2.1 50000 192.0.2.2 22", "WIZARD_RECORD_ID": "ab12"},
        )
        after = time.time()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("System Settings", proc.stdout)
        [run] = self.runs()
        self.assertTrue(run.name.startswith("demo-") and run.name.endswith("-ab12"), run.name)
        # The fake recorder writes a .mov as soon as it starts.
        self.assertEqual([p.name for p in run.iterdir()], ["steps.jsonl"])
        events = self.events(run)
        self.assertEqual(
            [e["event"] for e in events],
            [
                "stage",
                "private start",
                "pause",
                "private end",
                "ask_secret",
                "ask_secret end",
                "todo",
                "warn",
                "finish",
            ],
        )
        for e in events:
            self.assertIsNone(e["segment"])
            self.assertTrue(before <= e["t"] <= after, e)
        self.assertEqual([e["t"] for e in events], sorted(e["t"] for e in events))
        self.assertNotIn("s3cret-value", (run / "steps.jsonl").read_text())

    def wait_for_transcript(self, run):
        """The transcriber's closing line in steps.jsonl, once it is written."""
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            done = [e for e in self.events(run) if e["event"] == "transcript"]
            if done:
                return done[0]
            time.sleep(0.1)
        self.fail(f"no transcript event in {self.events(run)}")

    def copied_run(self, movies, name="demo-20261220-120000-ab12"):
        """A kept run with a client's segments copied in, as `movies` maps
        file name to whether it has audio."""
        run = self.rec / name
        run.mkdir(parents=True)
        (run / "steps.jsonl").write_text('{"event": "finish"}\n')
        for movie, mic in movies.items():
            (run / movie).write_text(f"fake video {movie} mic={int(mic)}")
        return run

    def test_transcribe_turns_copied_segments_into_a_transcript(self):
        run = self.copied_run({"000.mp4": True, "001.mov": True, "002.mp4": False})
        (run / "segments.jsonl").write_text("{}\n")
        proc = self.run_wizard("w.transcribe(sys.argv[1])\n", str(run))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        done = self.wait_for_transcript(run)
        self.assertEqual((done["phrases"], done["failed"]), (2, ["002.mp4"]))
        transcript = (run / "transcript.jsonl").read_text().splitlines()
        self.assertEqual(
            [json.loads(line) for line in transcript],
            [
                {"segment": "000.mp4", "offset": 1.8, "text": "Said in 000.mp4."},
                {"segment": "001.mov", "offset": 1.8, "text": "Said in 001.mov."},
            ],
        )
        events = self.events(run)
        self.assertEqual([e["event"] for e in events], ["finish", "transcribing", "transcript"])
        self.assertEqual(events[1]["model"], "ggml-tiny.bin")
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE((run / "transcript.jsonl").stat().st_mode), 0o600)

    def test_transcribe_notes_what_is_missing_in_the_step_log(self):
        cases = {
            "no whisper-cli": ({"000.mp4": True}, ["no-such-whisper-cli"], "not found"),
            "no model": ({"000.mp4": True}, None, "no ggml-*.bin model"),
            "no movies": ({}, None, "no movies"),
        }
        for name, (movies, whisper, reason) in cases.items():
            with self.subTest(name):
                run = self.copied_run(movies, name.replace(" ", "-"))
                env = {"REC_WHISPER": json.dumps(whisper or self.whisper)}
                if name == "no model":
                    env["REC_MODELS"] = str(self.tmp / "no-models")
                proc = self.run_wizard("w.transcribe(sys.argv[1])\n", str(run), env=env)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                last = self.events(run)[-1]
                self.assertEqual(last["event"], "transcript skipped")
                self.assertIn(reason, last["reason"])
                self.assertFalse((run / "transcript.jsonl").exists())

    def test_transcribe_command_line(self):
        run = self.copied_run({})
        cli = [sys.executable, "-B", str(BIN / "wizardlib.py")]
        proc = subprocess.run([*cli, "transcribe", str(run)], capture_output=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.events(run)[-1]["reason"], "no movies")
        proc = subprocess.run([*cli, "transcribe"], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("usage: wizardlib.py transcribe RUN_DIR", proc.stderr)


if __name__ == "__main__":
    unittest.main()
