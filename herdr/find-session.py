#!/usr/bin/env python3
"""Find a Copilot session open in herdr by a word, and focus its tab.

Run in a herdr popup: prompts for a word, searches each Copilot pane's title
and conversation, lists matches in fzf with snippet previews, and focuses
the picked pane's tab.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERDR = os.environ.get("HERDR_BIN_PATH", "herdr")
SNIPPET = 70
MAX_SNIPPETS = 30
HIGHLIGHT = "\033[1;33m{}\033[0m"


def herdr(*args):
    result = subprocess.run([HERDR, *args], capture_output=True, text=True, check=True)
    return json.loads(result.stdout)["result"]


def messages(session_dir):
    """Yield the text of user and assistant messages in a Copilot session."""
    try:
        with open(session_dir / "events.jsonl", encoding="utf-8") as events:
            for line in events:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue  # A line Copilot is still writing.
                if event.get("type") in ("user.message", "assistant.message"):
                    content = event.get("data", {}).get("content")
                    if isinstance(content, str):
                        yield content
    except FileNotFoundError:
        return


def snippets(text, pattern):
    """Return one ~SNIPPET-character excerpt per match, matches highlighted."""
    flat = " ".join(text.split())
    found = []
    for match in pattern.finditer(flat):
        start = max(0, match.start() - (SNIPPET - len(match.group())) // 2)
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
        title = pane.get("terminal_title_stripped") or pane.get("terminal_title") or ""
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
                "snippets": found[:MAX_SNIPPETS],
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
        preview = f'"{sys.executable}" "{Path(__file__).resolve()}" --preview "{data.name}" {{1}}'
        chosen = subprocess.run(
            ["fzf", "--ansi", "--delimiter", "\t", "--with-nth", "2..",
             "--preview", preview, "--preview-window", "down,60%,wrap"],
            input=lines, stdout=subprocess.PIPE, text=True, check=False,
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
    state_dir = Path.home() / ".copilot/session-state"
    results = search(herdr("pane", "list")["panes"], word, state_dir)
    if not results:
        input(f"No Copilot session mentions {word!r}. Press Enter to close.")
        return
    chosen = pick(results)
    if chosen:
        herdr("tab", "focus", chosen["tab_id"])


if __name__ == "__main__":
    main()
