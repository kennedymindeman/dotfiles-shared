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
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
from collections.abc import Callable, Iterable, Sequence
from typing import NoReturn, TypeVar, Union

import click
import questionary
from rich.console import Console
from rich.panel import Panel
from rich.rule import Rule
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


class Wizard:
    def __init__(self, title: str, total: int, intro: Iterable[str] = ()) -> None:
        self.title, self.total, self.intro = title, total, intro
        self.index = 0
        # (key, path) pairs written this run
        self.written: list[tuple[str, str]] = []
        self.todo: list[str] = []  # things left for the human

    # screens
    def clear(self) -> None:
        console.clear()  # no-op when stdout is not a terminal

    def banner(self) -> None:
        _require_terminal()
        self.clear()
        body = [f"{self.total} stages", "", *self.intro]
        body.append("Stop any time with Ctrl-C and re-run later.")
        console.print(Text(str(self.title), style="bold blue"))
        console.print(
            Panel(Text("\n".join(map(str, body)), style="dim")),
            soft_wrap=False,  # wrap intro lines inside the box
        )
        pause("Ready to start?")

    # Headings print as a text line over a plain Rule: a Rule title would be
    # cut off with "…", which ascii and cp1252 consoles can't encode.
    def stage(self, name: str) -> None:
        self.clear()
        self.index += 1
        heading = f"{STAGE} Stage {self.index} of {self.total} {SEP} {name}"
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

    def write_env(self, path: StrPath, key: str, value: str) -> None:
        write_env(path, key, value)
        self.written.append((key, str(path)))
        console.print(
            Text.assemble("  ", (f"{CHECK} wrote", "green"), f" {key} {ARROW} {path}")
        )


# Message text goes in as plain Text, never markup, so it prints exactly as
# given: no escaping, and [tags], :emoji: codes, and backslashes stay literal.
def say(msg: str) -> None:
    console.print(Text.assemble("  ", str(msg)))


def step(msg: str) -> None:
    console.print(Text.assemble("  ", (BULLET, "blue"), " ", str(msg)))


def note(msg: str) -> None:
    console.print(Text.assemble("  ", (str(msg), "dim")))


def warn(msg: str) -> None:
    console.print(Text.assemble("  ", (f"{WARN} {msg}", "yellow")))


def ok(msg: str) -> None:
    console.print(Text.assemble("  ", (CHECK, "green"), " ", str(msg)))


def die(msg: str, code: int = 1) -> NoReturn:
    err_console.print(Text.assemble("  ", (f"{CROSS} {msg}", "red")))
    sys.exit(code)


def show_url(url: str) -> None:
    """Print a URL for the human to open. Never launches a browser: these
    wizards often run on a headless machine over ssh."""
    console.print(Text.assemble("  ", (f"{OPEN} open", "green"), " ", str(url)))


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


def _prompt(fn: Callable[..., _T], *args: object, **kwargs: object) -> _T:
    """Run a click prompt; Ctrl-C or closed input stops the wizard cleanly."""
    _require_terminal()
    try:
        return fn(*args, **kwargs)
    except click.Abort:
        console.print()
        die("Stopped. Re-run any time.")


def pause(msg: str = "Press Enter to continue") -> None:
    _prompt(click.prompt, f"  {msg}", default="", show_default=False, prompt_suffix=" ")


def confirm(question: str) -> bool:
    return _prompt(click.confirm, f"  {question}", default=False)


def ask(prompt: str, current: str | None = None, required: bool = True) -> str:
    """Visible input. Enter keeps `current` when one is given."""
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
            return current
        if value or not required:
            return value
        warn("a value is required")


def ask_secret(prompt: str, current: str | None = None) -> str:
    """Hidden input. Enter keeps `current` when one is given; it is never shown."""
    hint = " [Enter keeps current]" if current else ""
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
            return current
        if value:
            return value
        warn("a value is required")


def select(prompt: str, choices: Sequence[str]) -> str:
    """Arrow-key list; returns the chosen value. Esc or Ctrl-C stops the wizard."""
    _require_terminal()
    value: str | None = questionary.select(prompt, choices=choices).ask()
    if value is None:
        die("Stopped. Re-run any time.")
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
