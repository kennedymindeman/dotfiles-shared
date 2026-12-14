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


FAKE_SCREENCAPTURE = """\
import os, sys, time
mic = "-g" in sys.argv
if mic and os.environ.get("FAKE_NO_MIC"):
    sys.exit("No capture audio device available.")
with open(sys.argv[-1], "w") as f:
    f.write(f"fake video {os.path.basename(sys.argv[-1])} mic={int(mic)} pid={os.getpid()}")
try:
    while True:
        time.sleep(0.05)
except KeyboardInterrupt:
    pass
"""

# afconvert stand-in: the "audio" is the fake movie's text.
FAKE_AFCONVERT = """\
import shutil, sys
shutil.copyfile(sys.argv[-2], sys.argv[-1])
"""

# whisper-cli stand-in: one phrase naming the segment it heard, one silence
# marker, after a delay so a test can tell whether the wizard waited for it.
# Like the real one, a segment starts early, at the end of the silence before
# it; DTW token timing (t_dtw, in centiseconds) has the true start.
FAKE_WHISPER = """\
import json, os, re, sys, time
def arg(flag):
    return sys.argv[sys.argv.index(flag) + 1]
args = {flag: arg(flag) for flag in ("-m", "-f", "-of")}
if not os.path.isfile(args["-m"]) or "-ojf" not in sys.argv:
    sys.exit(2)
heard = open(args["-f"]).read()
if "mic=1" not in heard:
    sys.exit(3)
time.sleep(float(os.environ.get("FAKE_WHISPER_DELAY", "0")))
segment = re.search(r"\\d{3}\\.mov", heard).group()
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
        # No model by default, so kept runs skip transcription; tests of the
        # transcript point REC_MODELS at self.model.parent instead.
        self.no_models = self.tmp / "no-models"
        self.no_models.mkdir()
        self.model = self.tmp / "models" / "ggml-tiny.bin"
        self.model.parent.mkdir()
        self.model.write_text("fake model")

    def wizard(self, body, args, cmd=None, env=None):
        script = self.tmp / "wizard.py"
        script.write_text(WIZARD_PRELUDE + textwrap.dedent(body))
        env = {
            **os.environ,
            "WIZARDLIB_DIR": str(BIN),
            "REC_DIR": str(self.rec),
            "REC_CMD": json.dumps(cmd or self.fake),
            "REC_WHISPER": json.dumps(self.whisper),
            "REC_MODELS": str(self.no_models),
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
                ("ask", "002.mov", "Account"),
                ("ask", "002.mov", "Region"),
                ("todo", "002.mov", None),
                ("warn", "002.mov", None),  # "still to do by hand:"
                ("finish", "002.mov", None),
                ("transcript skipped", None, None),  # no model in REC_MODELS
            ],
        )
        events = self.events(run)
        self.assertEqual(events[2]["reason"], "sign in")
        self.assertIs(events[6]["answer"], True)
        self.assertNotIn("answer", events[8])
        self.assertEqual(events[9]["answer"], "shown-region")
        self.assertEqual(events[10]["item"], "revoke the old key")
        self.assertIs(events[12]["ok"], False)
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
                got = [e["event"] for e in self.events(run)][-2:]
                self.assertEqual(got, [last, "transcript skipped"])
                pids = recorder_pids(run)
                self.assertEqual(len(pids), 1)
                self.assertEqual([p for p in pids if alive(p)], [], "recorder outlived the wizard")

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
                ("transcript skipped", None),
            ],
        )

    @skip_sigint
    def test_watchdog_and_transcriber_ignore_modules_in_the_working_directory(self):
        work = self.tmp / "work"
        work.mkdir()
        marker = self.tmp / "planted-ran"
        for module in ("threading.py", "tempfile.py"):
            (work / module).write_text(f"open({str(marker)!r}, 'w').close()\n")
        kwargs = self.wizard(
            """\
            wiz = w.Wizard("Demo", 1)
            wiz.stage("Only")
            wiz.todo.append("keep the run")
            wiz.finish(ok=True)
            """,
            ["--record"],
            env={"REC_MODELS": str(self.model.parent)},
        )
        proc = subprocess.run(**kwargs, cwd=work, capture_output=True, timeout=60, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        [run] = self.runs()
        self.assertEqual(self.wait_for_transcript(run)["failed"], [])
        self.assertFalse(marker.exists())
        self.assertIn("000.mov", [p.name for p in run.iterdir()])

    def wait_for_transcript(self, run):
        """The transcriber's closing line in steps.jsonl, once it is written."""
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            done = [e for e in self.events(run) if e["event"] == "transcript"]
            if done:
                return done[0]
            time.sleep(0.1)
        self.fail(f"no transcript event in {self.events(run)}")

    def transcript(self, run):
        return [json.loads(line) for line in (run / "transcript.jsonl").read_text().splitlines()]

    @skip_sigint
    def test_kept_run_is_transcribed_after_the_wizard_exits(self):
        proc = self.run_wizard(
            """\
            wiz = w.Wizard("Demo", 2)
            wiz.stage("One")
            with w.private("sign in"):
                pass
            wiz.stage("Two")
            wiz.todo.append("x")
            wiz.finish(ok=False)
            """,
            "--record",
            env={"REC_MODELS": str(self.model.parent), "FAKE_WHISPER_DELAY": "2"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        [run] = self.runs()
        self.assertFalse((run / "transcript.jsonl").exists(), "the wizard waited for whisper")
        self.assertEqual(self.events(run)[-1]["event"], "transcribing")
        self.assertEqual(self.events(run)[-1]["model"], "ggml-tiny.bin")

        self.assertEqual(self.wait_for_transcript(run), {
            "event": "transcript", "phrases": 2, "failed": [],
        })
        self.assertEqual(
            self.transcript(run),
            [
                {"segment": "000.mov", "offset": 1.8, "text": "Said in 000.mov."},
                {"segment": "001.mov", "offset": 1.8, "text": "Said in 001.mov."},
            ],
        )
        files = sorted(p.name for p in run.iterdir())
        self.assertEqual(files, ["000.mov", "001.mov", "steps.jsonl", "transcript.jsonl"])
        self.assertEqual(stat.S_IMODE((run / "transcript.jsonl").stat().st_mode), 0o600)

    @skip_sigint
    def test_no_mic_flag_records_video_only(self):
        proc = self.run_wizard(
            """\
            wiz = w.Wizard("Demo", 1)
            print("ARGV", json.dumps(sys.argv[1:]))
            wiz.stage("Only")
            wiz.todo.append("x")
            wiz.finish(ok=False)
            """,
            "--record",
            "--no-mic",
            "--name",
            "x",
            env={"REC_MODELS": str(self.model.parent)},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        argv = proc.stdout.split("ARGV ", 1)[1].splitlines()[0]
        self.assertEqual(json.loads(argv), ["--name", "x"])
        [run] = self.runs()
        self.assertIn("mic=0", (run / "000.mov").read_text())
        self.assertEqual(sorted(p.name for p in run.iterdir()), ["000.mov", "steps.jsonl"])
        self.assertEqual(self.events(run)[-1]["event"], "finish")
        self.assertNotIn("Microphone", proc.stdout)

    @skip_sigint
    def test_missing_mic_warns_once_and_keeps_the_video(self):
        proc = self.run_wizard(
            """\
            wiz = w.Wizard("Demo", 1)
            wiz.stage("Only")
            with w.private("sign in"):
                pass
            wiz.todo.append("x")
            wiz.finish(ok=False)
            """,
            "--record",
            env={"REC_MODELS": str(self.model.parent), "FAKE_NO_MIC": "1"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.count("Privacy & Security > Microphone"), 1, proc.stdout)
        self.assertNotIn(w.PERMISSION_HINT, proc.stdout)
        [run] = self.runs()
        for movie in ("000.mov", "001.mov"):
            self.assertIn("mic=0", (run / movie).read_text())
        self.assertEqual(self.events(run)[-1]["event"], "finish")
        self.assertFalse((run / "transcript.jsonl").exists())

    @skip_sigint
    def test_missing_whisper_or_model_is_noted_in_the_step_log(self):
        cases = {
            "no whisper-cli": (["no-such-whisper-cli"], self.model.parent, "not found"),
            "no model": (self.whisper, self.no_models, "no ggml-*.bin model"),
        }
        for name, (whisper, models, reason) in cases.items():
            with self.subTest(name):
                proc = self.run_wizard(
                    'wiz = w.Wizard("Demo", 1)\nwiz.stage("Only")\nwiz.finish(ok=False)\n',
                    "--record",
                    env={"REC_WHISPER": json.dumps(whisper), "REC_MODELS": str(models)},
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                run = self.runs()[-1]
                last = self.events(run)[-1]
                self.assertEqual(last["event"], "transcript skipped")
                self.assertIn(reason, last["reason"])
                self.assertFalse((run / "transcript.jsonl").exists())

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


if __name__ == "__main__":
    unittest.main()
