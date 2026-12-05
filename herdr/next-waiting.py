#!/usr/bin/env python3
"""Focus the next herdr agent waiting on you.

Blocked agents come first, then finished ones, newest finish first. The
search starts after the focused agent and wraps, so repeat presses cycle.
"""

import json
import os
import subprocess

HERDR = os.environ.get("HERDR_BIN_PATH", "herdr")


def herdr(*args):
    result = subprocess.run([HERDR, *args], capture_output=True, encoding="utf-8", check=True)
    return json.loads(result.stdout)["result"]


def waiting(agents):
    """Return agents waiting on you, in visiting order."""
    blocked = [a for a in agents if a.get("agent_status") == "blocked"]
    # herdr reports "done" until you look at a finished agent, then "idle".
    finished = sorted(
        (a for a in agents if a.get("agent_status") in ("done", "idle")),
        key=lambda a: a.get("completion_seq", 0),
        reverse=True,
    )
    return blocked + finished


def next_agent(agents):
    queue = waiting(agents)
    if not queue:
        return None
    focused = [i for i, a in enumerate(queue) if a.get("focused")]
    return queue[(focused[0] + 1) % len(queue) if focused else 0]


def main():
    agent = next_agent(herdr("agent", "list")["agents"])
    if agent:
        herdr("agent", "focus", agent["pane_id"])


if __name__ == "__main__":
    main()
