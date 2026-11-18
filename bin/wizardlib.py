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

import os
import re
import sys
import tempfile

import click
import questionary
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.rule import Rule

# Messages print literally on one physical line so commands and URLs copy
# whole: no wrapping, no auto-highlighting, no :emoji: codes.
_PLAIN = {"soft_wrap": True, "highlight": False, "emoji": False}
console = Console(**_PLAIN)
err_console = Console(stderr=True, **_PLAIN)

_TTY = sys.stdout.isatty()


def _c(code):
    return f"\033[{code}m" if _TTY and os.environ.get("TERM") != "dumb" else ""


BOLD, DIM, RESET = _c(1), _c(2), _c(0)
BLUE, GREEN, YELLOW, RED = _c(34), _c(32), _c(33), _c(31)


def _encodes(stream, text):
    try:
        text.encode(getattr(stream, "encoding", None) or "ascii")
    except (LookupError, UnicodeEncodeError):
        return False
    return True


# ASCII stand-ins where the console can't encode the glyphs (cp1252 on Windows).
_GLYPHS = "▸·✓⚠↗→•✗"
if all(_encodes(s, _GLYPHS) for s in (sys.stdout, sys.stderr)):
    STAGE, SEP, CHECK, WARN, OPEN, ARROW, BULLET, CROSS = _GLYPHS
    SPINNER = "dots"
else:
    SPINNER = "line"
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
    def __init__(self, title, total, intro=()):
        self.title, self.total, self.intro = title, total, intro
        self.index = 0
        self.written = []  # (key, path) pairs written this run
        self.todo = []  # things left for the human

    # screens
    def clear(self):
        console.clear()  # no-op when stdout is not a terminal

    def banner(self):
        _require_terminal()
        self.clear()
        body = [f"[dim]{self.total} stages[/]", ""]
        body += [f"[dim]{escape(line)}[/]" for line in self.intro]
        body.append("[dim]Stop any time with Ctrl-C and re-run later.[/]")
        console.print(
            Panel("\n".join(body), title=f"[bold blue]{escape(self.title)}"),
            soft_wrap=False,  # wrap intro lines inside the box
        )
        pause("Ready to start?")

    def stage(self, name):
        self.clear()
        self.index += 1
        console.print(
            Rule(
                f"[bold blue]{STAGE} Stage {self.index} of {self.total} {SEP} "
                f"{escape(name)}",
                align="left",
            )
        )

    def finish(self, ok=True):
        self.clear()
        title, style = (
            (f"{CHECK} Done", "green")
            if ok
            else (f"{WARN} Finished with steps left", "yellow")
        )
        console.print(Rule(f"[bold]{title}", style=style, align="left"))
        for key, path in self.written:
            note(f"wrote {key} {ARROW} {path}")
        if self.todo:
            warn("still to do by hand:")
            for item in self.todo:
                note(f"  - {item}")

    def write_env(self, path, key, value):
        write_env(path, key, value)
        self.written.append((key, str(path)))
        console.print(f"  [green]{CHECK} wrote[/] {key} {ARROW} {escape(str(path))}")


def say(msg):
    console.print(f"  {escape(str(msg))}")


def step(msg):
    console.print(f"  [blue]{BULLET}[/] {escape(str(msg))}")


def note(msg):
    console.print(f"  [dim]{escape(str(msg))}[/]")


def warn(msg):
    console.print(f"  [yellow]{WARN} {escape(str(msg))}[/]")


def ok(msg):
    console.print(f"  [green]{CHECK}[/] {escape(str(msg))}")


def die(msg, code=1):
    err_console.print(f"  [red]{CROSS} {escape(str(msg))}[/]")
    sys.exit(code)


def show_url(url):
    """Print a URL for the human to open. Never launches a browser: these
    wizards often run on a headless machine over ssh."""
    console.print(f"  [green]{OPEN} open[/] {escape(str(url))}")


def status(msg):
    """Spinner while the wizard runs a command:

        with w.status("Uploading"):
            subprocess.run(...)

    Never prompt inside it: the live display redraws over the prompt
    (https://github.com/Textualize/rich/discussions/1641)."""
    return console.status(escape(str(msg)), spinner=SPINNER)


def _require_terminal():
    if not sys.stdin.isatty():
        die("This wizard needs an interactive terminal; run it directly, not piped.")


def _prompt(fn, *args, **kwargs):
    """Run a click prompt; Ctrl-C or closed input stops the wizard cleanly."""
    _require_terminal()
    try:
        return fn(*args, **kwargs)
    except click.Abort:
        console.print()
        die("Stopped. Re-run any time.")


def pause(msg="Press Enter to continue"):
    _prompt(click.prompt, f"  {msg}", default="", show_default=False, prompt_suffix=" ")


def confirm(question):
    return _prompt(click.confirm, f"  {question}", default=False)


def ask(prompt, current=None, required=True):
    """Visible input. Enter keeps `current` when one is given."""
    hint = " [Enter keeps current]" if current else ""
    while True:
        value = _prompt(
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


def ask_secret(prompt, current=None):
    """Hidden input. Enter keeps `current` when one is given; it is never shown."""
    hint = " [Enter keeps current]" if current else ""
    while True:
        value = _prompt(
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


def select(prompt, choices):
    """Arrow-key list; returns the chosen value. Esc or Ctrl-C stops the wizard."""
    _require_terminal()
    value = questionary.select(prompt, choices=choices).ask()
    if value is None:
        die("Stopped. Re-run any time.")
    return value


def read_env(path, key):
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


def write_env(path, key, value):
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


def write_secret_file(path, data, mode=0o600):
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
