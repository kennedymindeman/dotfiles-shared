#!/usr/bin/env python3
"""Find a Copilot session open in herdr by a word, and focus its tab.

Run in a herdr popup: prompts for a word, searches each Copilot pane's title
and conversation, lists matches in fzf with snippet previews, and focuses
the picked pane's tab.
"""

import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

HERDR = os.environ.get("HERDR_BIN_PATH", "herdr")
SNIPPET = 70
MAX_SNIPPETS = 30
HIGHLIGHT = "\033[1;33m{}\033[0m"


def herdr(*args):
    result = subprocess.run([HERDR, *args], capture_output=True, encoding="utf-8", check=True)
    return json.loads(result.stdout)["result"]


def quote(path):
    """Quote a path for the shell fzf runs its preview in."""
    return f'"{path}"' if os.name == "nt" else shlex.quote(str(path))


def messages(session_dir):
    """Yield the text of user and assistant messages in a Copilot session."""
    try:
        # errors="replace": Copilot may be mid-way through writing a character.
        with open(session_dir / "events.jsonl", encoding="utf-8", errors="replace") as events:
            for line in events:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue  # A line Copilot is still writing.
                data = event.get("data") if isinstance(event, dict) else None
                if isinstance(data, dict) and event.get("type") in ("user.message", "assistant.message"):
                    content = data.get("content")
                    if isinstance(content, str):
                        yield content
    except OSError:
        return


def snippets(text, pattern):
    """Return one ~SNIPPET-character excerpt per match, matches highlighted."""
    flat = " ".join(text.split())
    found = []
    for match in pattern.finditer(flat):
        centered = match.start() - (SNIPPET - len(match.group())) // 2
        start = max(0, min(centered, len(flat) - SNIPPET))
        excerpt = flat[start : start + SNIPPET]
        found.append(pattern.sub(lambda m: HIGHLIGHT.format(m.group()), excerpt))
    return found


def search(panes, word, state_dir):
    """Return matching Copilot panes, title matches first, then by hit count."""
    pattern = re.compile(re.escape(word), re.IGNORECASE)
    results = []
    for pane in panes:
        session = pane.get("agent_session") or {}
        if session.get("agent") != "copilot" or not session.get("value"):
            continue
        # One line per pane: fzf reads a newline in a title as a new entry.
        title = " ".join((pane.get("terminal_title_stripped") or pane.get("terminal_title") or "").split())
        found = [
            s for text in messages(state_dir / session["value"]) for s in snippets(text, pattern)
        ]
        title_hit = bool(pattern.search(title))
        if title_hit or found:
            results.append({
                "tab_id": pane["tab_id"],
                "title": title or pane["pane_id"],
                "title_hit": title_hit,
                "hits": len(found),
                "snippets": found[:MAX_SNIPPETS] or ["(matches the title only)"],
            })
    results.sort(key=lambda r: (not r["title_hit"], -r["hits"]))
    return results


def pick(results):
    """Show results in fzf and return the chosen one, or None."""
    with tempfile.NamedTemporaryFile(
        "w", suffix=".json", delete=False, encoding="utf-8"
    ) as data:
        json.dump([r["snippets"] for r in results], data)
    try:
        lines = "".join(
            f"{i}\t{r['title']}  ({r['hits']} hits)\n" for i, r in enumerate(results)
        )
        script = Path(__file__).resolve()
        preview = f"{quote(sys.executable)} {quote(script)} --preview {quote(data.name)} {{1}}"
        chosen = subprocess.run(
            ["fzf", "--ansi", "--delimiter", "\t", "--with-nth", "2..",
             "--preview", preview, "--preview-window", "down,60%,wrap"],
            input=lines, stdout=subprocess.PIPE, encoding="utf-8", check=False,
        ).stdout
    finally:
        os.unlink(data.name)
    return results[int(chosen.split("\t", 1)[0])] if chosen.strip() else None


def main():
    if sys.argv[1:2] == ["--preview"]:
        sys.stdout.reconfigure(encoding="utf-8")
        with open(sys.argv[2], encoding="utf-8") as data:
            print("\n\n".join(json.load(data)[int(sys.argv[3])]))
        return
    word = input("Search Copilot sessions: ").strip()
    if not word:
        return
    state_dir = Path(os.environ.get("COPILOT_HOME", Path.home() / ".copilot")) / "session-state"
    results = search(herdr("pane", "list")["panes"], word, state_dir)
    if not results:
        input(f"No Copilot session mentions {word!r}. Press Enter to close.")
        return
    chosen = pick(results)
    if chosen:
        herdr("tab", "focus", chosen["tab_id"])


if __name__ == "__main__":
    main()
