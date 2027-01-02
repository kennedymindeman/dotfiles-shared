# Only for `uv run --script wizardlib.py transcribe <run>`; wizards that import
# it list these in their own block.
# /// script
# requires-python = ">=3.12"
# dependencies = ["click>=8.5,<9", "rich>=15,<16", "questionary>=2.1,<3"]
# ///
"""Shared helpers for setup wizards: one screen per stage, hidden secret entry,
idempotent .env upserts, and a closing summary.

The dotfiles linker installs it as ~/.config/dotfiles/wizardlib.py. Wizards
import it from there:

    sys.path.insert(0, os.path.expanduser("~/.config/dotfiles"))
    import wizardlib as w

Needs click, rich, and questionary from the wizard's own uv dependency block.
Output goes through rich, prompts through click, select lists through
questionary. Prompts exit with one line when stdin is not a terminal; tests
drive them by patching `_require_terminal` and feeding input through
click.testing.CliRunner().isolation(input=...).

Running any wizard with --record (macOS) records the screen in segments plus
a JSON-lines step log under ~/.local/state/wizard-recordings/; see _Recorder.
Over SSH it only logs, for a client on the computer in front of the user to
record that screen; `wizardlib.py transcribe <run>` transcribes what it copies
back.
"""

from __future__ import annotations

import atexit
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import NoReturn, TypeVar, Union

import click
import questionary
from rich.cells import cell_len
from rich.console import Console, ConsoleOptions, RenderResult
from rich.control import strip_control_codes
from rich.panel import Panel
from rich.rule import Rule
from rich.segment import Segment
from rich.status import Status
from rich.text import Text

# Messages print literally on one physical line so commands and URLs copy
# whole: no wrapping, no auto-highlighting, no :emoji: codes.
console = Console(soft_wrap=True, highlight=False, emoji=False)
err_console = Console(stderr=True, soft_wrap=True, highlight=False, emoji=False)

_TTY = sys.stdout.isatty()

StrPath = Union[str, "os.PathLike[str]"]


def _c(code: int) -> str:
    return f"\033[{code}m" if _TTY and os.environ.get("TERM") != "dumb" else ""


BOLD, DIM, RESET = _c(1), _c(2), _c(0)
BLUE, GREEN, YELLOW, RED = _c(34), _c(32), _c(33), _c(31)


def _encodes(stream: object, text: str) -> bool:
    try:
        text.encode(getattr(stream, "encoding", None) or "ascii")
    except (LookupError, UnicodeEncodeError):
        return False
    return True


# Text the console can't encode prints as "?" instead of raising.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(errors="replace")


# ASCII stand-ins where the console can't encode the glyphs (cp1252 on Windows).
_GLYPHS = "▸·✓⚠↗→•✗"
if all(_encodes(s, _GLYPHS) for s in (sys.stdout, sys.stderr)):
    STAGE, SEP, CHECK, WARN, OPEN, ARROW, BULLET, CROSS = list(_GLYPHS)
    SPINNER, RULE = "dots", "─"
else:
    SPINNER, RULE = "line", "-"  # untitled Rule ignores ascii_only
    STAGE, SEP, CHECK, WARN, OPEN, ARROW, BULLET, CROSS = [
        ">",
        "-",
        "ok",
        "!",
        "->",
        "->",
        "*",
        "x",
    ]


RECORDINGS = Path.home() / ".local/state/wizard-recordings"
KEEP_DAYS = 14
SCREENCAPTURE = ["screencapture", "-v", "-x"]  # whole screen, no sound
START_CHECK = 0.5  # seconds screencapture must stay up to count as started
PERMISSION_HINT = (
    "screen recording didn't start; allow your terminal in System Settings > "
    "Privacy & Security > Screen & System Audio Recording, then re-run. "
    "Continuing without video."
)
WHISPER = ["whisper-cli"]
WHISPER_MODELS = Path.home() / ".local/share/whisper-cpp"  # first ggml-*.bin wins
AFCONVERT = ["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1"]  # whisper's input
# Runs screencapture as its child and stops it with SIGINT when its stdin
# closes: when the wizard calls stop(), or when the wizard dies by any means,
# SIGKILL included, since the kernel closes the pipe either way.
WATCHDOG = """\
import os, signal, subprocess, sys, threading
rec = subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
signal.signal(signal.SIGINT, signal.SIG_IGN)  # after Popen: rec must not inherit it
def watch():
    os.read(0, 1)  # the wizard never writes: returns when the pipe closes
    if rec.poll() is None:
        rec.send_signal(signal.SIGINT)  # finalizes the movie file
        try:
            rec.wait(timeout=10)
        except subprocess.TimeoutExpired:
            rec.kill()
threading.Thread(target=watch, daemon=True).start()
os._exit(rec.wait())  # skip teardown while the reader thread is blocked
"""

# Runs detached, so the shell prompt never waits on whisper. transcript.jsonl
# appears in one rename, then a "transcript" line in steps.jsonl says it is
# complete. A phrase's start comes from DTW token timing: whisper's own
# segment start runs back over the silence before it, seconds early.
TRANSCRIBE = r"""
import json, os, re, subprocess, sys, tempfile, time
run, model = sys.argv[1], sys.argv[2]
afconvert, whisper = json.loads(sys.argv[3]), json.loads(sys.argv[4])
# ggml-small.en-q5_1.bin -> small.en; DTW needs the model's alignment heads.
preset = re.sub(r"-(q\d_\d|tdrz)$", "", os.path.basename(model)[5:-4]).replace("-", ".")
dtw = ["--dtw", preset, "-nfa"] if preset in (
    "tiny", "tiny.en", "base", "base.en", "small", "small.en", "medium", "medium.en",
    "large.v1", "large.v2", "large.v3", "large.v3.turbo") else []
lines, failed = [], []
with tempfile.TemporaryDirectory(dir=run) as tmp:
    wav, out = os.path.join(tmp, "audio.wav"), os.path.join(tmp, "out")
    for seg in sys.argv[5:]:
        try:
            subprocess.run([*afconvert, os.path.join(run, seg), wav],
                           check=True, capture_output=True)
            subprocess.run([*whisper, "-m", model, "-f", wav, "-ojf", "-of", out, "-np", *dtw],
                           check=True, capture_output=True)
            with open(out + ".json", encoding="utf-8") as f:
                phrases = json.load(f)["transcription"]
        except (OSError, ValueError, KeyError, subprocess.CalledProcessError):
            failed.append(seg)
            continue
        for p in phrases:
            text = p["text"].strip()
            if not text or re.fullmatch(r"[\[(].*[\])]", text):  # [BLANK_AUDIO]
                continue
            starts = [t["t_dtw"] * 10 for t in p.get("tokens", [])
                      if not t["text"].startswith("[_") and t.get("t_dtw", -1) >= 0]
            offset = round((starts[0] if starts else p["offsets"]["from"]) / 1000, 2)
            lines.append({"segment": seg, "offset": offset, "text": text})
    done = os.path.join(tmp, "transcript.jsonl")
    with os.fdopen(os.open(done, os.O_WRONLY | os.O_CREAT, 0o600), "w", encoding="utf-8") as f:
        f.writelines(json.dumps(line) + "\n" for line in lines)
    os.replace(done, os.path.join(run, "transcript.jsonl"))
with open(os.path.join(run, "steps.jsonl"), "a", encoding="utf-8") as f:
    line = {"t": round(time.time(), 2), "event": "transcript", "phrases": len(lines)}
    f.write(json.dumps({**line, "failed": failed}) + "\n")
"""

# Taken out of sys.argv on import, before a wizard's own argument parsing
# (click, argparse) runs and rejects it; Wizard() starts the recording.
_RECORD = "--record" in sys.argv[1:]
if _RECORD:
    sys.argv[1:] = [a for a in sys.argv[1:] if a != "--record"]


class _Recorder:
    """One --record run: video segments 000.mov, 001.mov, ... and steps.jsonl.

    screencapture can't pause, so hiding the screen (ask_secret, w.private)
    ends a segment and showing it again starts the next. Each log line names
    its segment and the offset into it (null while hidden), so a frame can be
    pulled with `ffmpeg -ss <offset> -i <segment>`.

    Over SSH (SSH_CONNECTION set) the screen in front of the user is on the
    client, so the run records no video and only logs. A client recording that
    screen sets WIZARD_RECORD_ID to find the run by its directory suffix, and
    follows the log's wall-clock `t` to split its own video."""

    def __init__(self, title: str) -> None:
        RECORDINGS.mkdir(mode=0o700, parents=True, exist_ok=True)
        slug = re.sub(r"[^a-z0-9]+", "-", str(title).lower()).strip("-") or "wizard"
        base = f"{slug}-{time.strftime('%Y%m%d-%H%M%S')}"
        client = re.sub(r"[^a-z0-9]+", "", os.environ.get("WIZARD_RECORD_ID", "").lower())
        if client:
            base += f"-{client}"
        self.dir, n = RECORDINGS / base, 1
        while True:  # two runs started in the same second
            try:
                self.dir.mkdir(mode=0o700)
                break
            except FileExistsError:
                n += 1
                self.dir = RECORDINGS / f"{base}-{n}"
        fd = os.open(self.dir / "steps.jsonl", os.O_WRONLY | os.O_CREAT, 0o600)
        # Line buffered, so every event logged before a crash is on disk.
        self.log_file = os.fdopen(fd, "w", buffering=1)
        self.t0 = time.monotonic()
        self.proc: subprocess.Popen[bytes] | None = None
        self.segment, self.seg_start, self.next_segment = "", 0.0, 0
        self.hide_depth, self.video = 0, "SSH_CONNECTION" not in os.environ
        self.ended = False  # finish() inside a private block starts no segment
        self.start()

    def start(self) -> None:
        if not self.video or self.ended:
            return
        name = f"{self.next_segment:03d}.mov"
        seg_start = time.monotonic()
        try:
            proc = subprocess.Popen(
                [sys.executable, "-I", "-c", WATCHDOG, *SCREENCAPTURE, str(self.dir / name)],
                # The recorder's own stdin is DEVNULL: screencapture -v stops
                # on any typed character it reads.
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            proc.wait(timeout=START_CHECK)
        except subprocess.TimeoutExpired:
            self.proc, self.segment, self.seg_start = proc, name, seg_start
            self.next_segment += 1
            return
        except OSError:
            pass
        self.video = False  # warn once, keep the step log
        warn(PERMISSION_HINT)

    def stop(self) -> None:
        if self.proc is None:
            return
        assert self.proc.stdin is not None
        self.proc.stdin.close()  # the watchdog stops the recorder and exits
        self.proc.wait()
        with contextlib.suppress(FileNotFoundError):
            (self.dir / self.segment).chmod(0o600)
        self.proc = None

    @contextlib.contextmanager
    def hidden(self) -> Iterator[None]:
        self.hide_depth += 1
        if self.hide_depth == 1:
            self.stop()
        exiting = False
        try:
            yield
        except (SystemExit, KeyboardInterrupt):
            exiting = True  # no new segment just to exit
            raise
        finally:
            # A caught exception (a retried sign-in) still resumes the video.
            self.hide_depth -= 1
            if self.hide_depth == 0 and not exiting:
                self.start()

    def log(self, event: str, **fields: object) -> None:
        if self.hide_depth:
            fields.pop("answer", None)  # nothing typed while hidden is logged
        now = time.monotonic()
        on = self.proc is not None
        line = {
            "t": round(time.time(), 2),  # UTC epoch seconds, to line up a client's video
            "elapsed": round(now - self.t0, 2),
            "segment": self.segment if on else None,
            "offset": round(now - self.seg_start, 2) if on else None,
            "event": event,
            **fields,
        }
        self.log_file.write(json.dumps(line) + "\n")


_rec: _Recorder | None = None
_hooked = False  # atexit, excepthook and SIGTERM are installed once per process


def _log(event: str, **fields: object) -> None:
    if _rec is not None:
        _rec.log(event, **fields)


def _end_recording(keep: bool) -> Path | None:
    """Stop the run; return its directory when kept, else delete it."""
    global _rec
    rec, _rec = _rec, None
    if rec is None:
        return None
    rec.ended = True
    rec.stop()
    rec.log_file.close()
    if keep:
        return rec.dir
    shutil.rmtree(rec.dir)
    return None


def _end_at_exit() -> None:
    """die, Ctrl-C, or an exception: keep the run and say where it is."""
    kept = _end_recording(keep=True)
    if kept is not None:
        note(f"recording kept in {kept}")


def _log_exception(prev: Callable[..., object]) -> Callable[..., object]:
    def hook(tp: type[BaseException], value: BaseException, tb: object) -> None:
        _log("exception", type=tp.__name__)  # not the message: it may hold a value
        prev(tp, value, tb)

    return hook


def transcribe(run: StrPath) -> None:
    """Transcribe the narration in a kept run's movies (*.mov, *.mp4) with
    whisper-cli in the background, into transcript.jsonl. For a client that
    recorded the screen and mic on another computer and copied its segments
    into the run; a missing whisper-cli or model is noted in steps.jsonl."""
    run = Path(run)
    segments = sorted(p.name for p in run.iterdir() if p.suffix in (".mov", ".mp4"))
    whisper = shutil.which(WHISPER[0])
    models = sorted(WHISPER_MODELS.glob("ggml-*.bin"))
    if not segments:
        line: dict[str, object] = {"event": "transcript skipped", "reason": "no movies"}
    elif whisper is None:
        line = {"event": "transcript skipped", "reason": f"{WHISPER[0]} not found"}
    elif not models:
        reason = f"no ggml-*.bin model in {WHISPER_MODELS}"
        line = {"event": "transcript skipped", "reason": reason}
    else:
        line = {"event": "transcribing", "model": models[0].name}
    with (run / "steps.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"t": round(time.time(), 2), **line}) + "\n")
    if line["event"] != "transcribing":
        return
    args = [str(run), str(models[0]), json.dumps(AFCONVERT)]
    args += [json.dumps([whisper, *WHISPER[1:]]), *segments]
    subprocess.Popen(
        [sys.executable, "-I", "-c", TRANSCRIBE, *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,  # outlives the SSH session that started it
    )


def _prune_recordings() -> None:
    cutoff = time.time() - KEEP_DAYS * 86400
    with contextlib.suppress(OSError):  # best effort: never stop a wizard
        for entry in RECORDINGS.iterdir():
            if entry.is_dir() and entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)


@contextlib.contextmanager
def private(reason: str) -> Iterator[None]:
    """Stop recording for the body and log its prompts without their answers:
    wrap sign-ins, MFA, and any screen that shows a key, recovery code, or
    token. A no-op without --record."""
    if _rec is None:
        yield
        return
    _log("private start", reason=reason)
    try:
        with _rec.hidden():
            yield
    finally:
        _log("private end", reason=reason)


def _exit_on_sigterm(signum: int, frame: object) -> None:
    sys.exit(128 + signum)  # runs atexit, which stops the recorder and keeps the run


class _TodoList(list):  # type: ignore[type-arg]
    def append(self, item: str) -> None:
        super().append(item)
        _log("todo", item=str(item))


class Wizard:
    def __init__(self, title: str, total: int, intro: Iterable[str] = ()) -> None:
        self.title, self.total, self.intro = title, total, intro
        self.index = 0
        # (key, path) pairs written this run
        self.written: list[tuple[str, str]] = []
        self.todo: list[str] = _TodoList()  # things left for the human
        _prune_recordings()
        global _rec, _hooked
        if _RECORD and _rec is None:
            _rec = _Recorder(title)
        if _RECORD and not _hooked:
            _hooked = True
            atexit.register(_end_at_exit)
            sys.excepthook = _log_exception(sys.excepthook)
            # Python's default SIGTERM action skips atexit.
            if signal.getsignal(signal.SIGTERM) == signal.SIG_DFL:
                signal.signal(signal.SIGTERM, _exit_on_sigterm)

    # screens
    def clear(self) -> None:
        console.clear()  # no-op when stdout is not a terminal

    def banner(self) -> None:
        _require_terminal()
        _log("banner", title=str(self.title))
        self.clear()
        body = [f"{self.total} stages", "", *self.intro]
        body.append("Stop any time with Ctrl-C and re-run later.")
        text = "\n".join(map(str, body))
        console.print(Text(str(self.title), style="bold blue"))
        # The box would wrap a longer line, and a path in it no longer copies whole.
        if all(cell_len(x.expandtabs()) <= console.width - 4 for x in text.splitlines()):
            console.print(Panel(Text(text, style="dim")), soft_wrap=False)
        else:
            console.print(_Message((text, "dim")))
        pause("Ready to start?")

    # Headings print as a text line over a plain Rule: a Rule title would be
    # cut off with "…", which ascii and cp1252 consoles can't encode.
    def stage(self, name: str) -> None:
        self.clear()
        self.index += 1
        heading = f"{STAGE} Stage {self.index} of {self.total} {SEP} {name}"
        _log("stage", index=self.index, name=str(name))
        console.print(Text(heading, style="bold blue"))
        console.print(Rule(characters=RULE, style="blue"))

    def finish(self, ok: bool = True) -> None:
        self.clear()
        title, style = (
            (f"{CHECK} Done", "green")
            if ok
            else (f"{WARN} Finished with steps left", "yellow")
        )
        console.print(Text(title, style=f"bold {style}"))
        console.print(Rule(characters=RULE, style=style))
        for key, path in self.written:
            note(f"wrote {key} {ARROW} {path}")
        if self.todo:
            warn("still to do by hand:")
            for item in self.todo:
                note(f"  - {item}")
        _log("finish", ok=ok)
        kept = _end_recording(keep=not ok or bool(self.todo))
        if kept is not None:
            note(f"recording kept in {kept}")

    def write_env(self, path: StrPath, key: str, value: str) -> None:
        write_env(path, key, value)
        self.written.append((key, str(path)))
        console.print(
            _Message("  ", (f"{CHECK} wrote", "green"), f" {key} {ARROW} {path}")
        )


class _Message:
    """Message text, plain or as (text, style) parts, that prints exactly as
    given: [tags], :emoji: codes and backslashes stay literal, and tabs stay
    tabs, which rich's Text turns into spaces. BEL, BS, VT, FF and CR are
    dropped, as Text does: they beep or move the cursor over text already
    shown, so a command could look different from what it is. ESC stays for the
    ANSI constants above."""

    def __init__(self, *parts: str | tuple[str, str]) -> None:
        self.parts = parts

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        for part in self.parts:
            text, style = (part, "") if isinstance(part, str) else part
            yield Segment(strip_control_codes(text), console.get_style(style))
        yield Segment.line()


def say(msg: str) -> None:
    console.print(_Message("  ", str(msg)))


def step(msg: str) -> None:
    console.print(_Message("  ", (BULLET, "blue"), " ", str(msg)))


def note(msg: str) -> None:
    console.print(_Message("  ", (str(msg), "dim")))


def warn(msg: str) -> None:
    _log("warn", message=str(msg))
    console.print(_Message("  ", (f"{WARN} {msg}", "yellow")))


def ok(msg: str) -> None:
    console.print(_Message("  ", (CHECK, "green"), " ", str(msg)))


def die(msg: str, code: int = 1) -> NoReturn:
    _log("die", message=str(msg), code=code)
    err_console.print(_Message("  ", (f"{CROSS} {msg}", "red")))
    sys.exit(code)


def show_url(url: str) -> None:
    """Print a URL for the human to open. Never launches a browser: these
    wizards often run on a headless machine over ssh."""
    console.print(_Message("  ", (f"{OPEN} open", "green"), " ", str(url)))


def status(msg: str) -> Status:
    """Spinner while the wizard runs a command:

        with w.status("Uploading"):
            subprocess.run(...)

    Never prompt inside it: the live display redraws over the prompt
    (https://github.com/Textualize/rich/discussions/1641)."""
    return console.status(Text(str(msg)), spinner=SPINNER)


def _require_terminal() -> None:
    if not sys.stdin.isatty():
        die("This wizard needs an interactive terminal; run it directly, not piped.")


_T = TypeVar("_T")
_STOPPED = "Stopped. Re-run any time."


def _prompt(fn: Callable[..., _T], text: str, **kwargs: object) -> _T:
    """Run a click prompt; Ctrl-C or closed input stops the wizard cleanly."""
    _require_terminal()
    # A hidden prompt opens the terminal itself, without errors="replace".
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    text = text.encode(encoding, "replace").decode(encoding)
    try:
        return fn(text, **kwargs)
    except click.Abort:
        console.print()
        die(_STOPPED)


_prev_excepthook = sys.excepthook


def _stop_on_ctrl_c(tp: type[BaseException], value: BaseException, tb: object) -> None:
    """Ctrl-C outside a prompt ends like Ctrl-C at one, not in a traceback."""
    if not issubclass(tp, KeyboardInterrupt):
        _prev_excepthook(tp, value, tb)  # type: ignore[arg-type]
        return
    err_console.print()
    err_console.print(_Message("  ", (f"{CROSS} {_STOPPED}", "red")))
    if not _RECORD:  # a recorded run keeps the exit status of a Ctrl-C
        sys.exit(1)


sys.excepthook = _stop_on_ctrl_c


def pause(msg: str = "Press Enter to continue") -> None:
    answer = _prompt(
        click.prompt, f"  {msg}", default="", show_default=False, prompt_suffix=" "
    )
    _log("pause", prompt=str(msg), answer=answer)


def confirm(question: str) -> bool:
    answer = _prompt(click.confirm, f"  {question}", default=False)
    _log("confirm", prompt=str(question), answer=answer)
    return answer


def ask(
    prompt: str, current: str | None = None, required: bool = True, private: bool = False
) -> str:
    """Visible input. Enter keeps `current` when one is given. `private` keeps
    the answer out of a --record step log."""
    hint = f" [Enter keeps {current}]" if current else ""
    while True:
        value: str = _prompt(
            click.prompt,
            f"  {prompt}{hint}",
            default="",
            show_default=False,
            prompt_suffix=" ",
        ).strip()
        if not value and current:
            value = current
        if value or not required:
            if private:
                _log("ask", prompt=str(prompt))
            else:
                _log("ask", prompt=str(prompt), answer=value)
            return value
        warn("a value is required")


def ask_secret(prompt: str, current: str | None = None) -> str:
    """Hidden input. Enter keeps `current` when one is given; it is never shown.
    Under --record the video stops for the prompt, since the secret is often on
    screen while it is copied, and the value is never logged."""
    hint = " [Enter keeps current]" if current else ""
    _log("ask_secret", prompt=str(prompt))
    with _rec.hidden() if _rec is not None else contextlib.nullcontext():
        while True:
            value: str = _prompt(
                click.prompt,
                f"  {prompt}{hint}",
                default="",
                show_default=False,
                hide_input=True,
                prompt_suffix=" ",
            ).strip()
            if not value and current:
                value = current
            if value:
                break
            warn("a value is required")
    _log("ask_secret end")  # a client recording over SSH resumes its video here
    return value


def select(prompt: str, choices: Sequence[str]) -> str:
    """Arrow-key list; returns the chosen value. Esc or Ctrl-C stops the wizard.

    Keep `prompt` to a few words: questionary breaks one wider than the terminal
    into separate lines. Print long text, or anything to copy, with `say` first."""
    _require_terminal()
    # questionary's own pointer prints as "?" where the console can't encode it.
    pointer = {} if _encodes(sys.stdout, "»") else {"pointer": ">"}
    value: str | None = questionary.select(prompt, choices=choices, **pointer).ask()
    if value is None:
        die(_STOPPED)
    _log("select", prompt=str(prompt), answer=value)
    return value


def read_env(path: StrPath, key: str) -> str | None:
    """Current value of KEY in a dotenv file, or None. Undoes write_env's quoting."""
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return None
    value = None
    for line in lines:
        if line.startswith(f"{key}="):
            value = line[len(key) + 1 :]
    if value is None:
        return None
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1].replace("'\\''", "'")
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return value[1:-1]
    return value


def write_env(path: StrPath, key: str, value: str) -> None:
    """Upsert KEY='VALUE' in a dotenv file. Creates it (and its directory) at
    mode 600, rewrites atomically, and keeps the file mode 600. On Windows mode
    bits don't apply; privacy comes from the user profile's ACLs."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        raise ValueError(f"bad env key {key!r}")
    if "\n" in value or "\r" in value:
        raise ValueError(f"{key} value contains a newline")
    # python-dotenv can't read a shell-escaped quote inside '...', so refuse it.
    if "'" in value:
        raise ValueError(f"{key} value contains a single quote")
    # realpath: write through a symlinked env file instead of replacing the link.
    path = os.path.realpath(os.path.expanduser(str(path)))
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        lines = []
    lines = [line for line in lines if not line.startswith(f"{key}=")]
    lines.append(f"{key}='{value}'")
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".")
    try:
        with os.fdopen(fd, "w") as f:
            f.write("\n".join(lines) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def write_secret_file(path: StrPath, data: str | bytes, mode: int = 0o600) -> None:
    """Write bytes or text to a file created private from the start. On Windows
    mode bits don't apply; privacy comes from the user profile's ACLs."""
    path = os.path.expanduser(str(path))
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    if isinstance(data, str):
        data = data.encode()
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "transcribe":
        sys.exit("usage: wizardlib.py transcribe RUN_DIR")
    transcribe(sys.argv[2])
