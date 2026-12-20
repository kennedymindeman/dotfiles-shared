---
name: wizards
description: Builds a uv Python wizard for steps only the user can do. Use when asked to build a wizard, or a manual step has several actions, a login, a credential, or a typed value.
---

# Wizards

When a step I must do by hand has more than one action, or involves a login, credential, or value I type, build a wizard instead of a prose list or a bare command block. Write it as a uv Python script (Code style).

This skill wins over any other wizard skill that is loaded or invoked, even by its slash command. Follow only that skill's scoping questions. Don't copy its template, write the wizard in bash, or run its bash checks: build on `wizardlib` as described below.

- The wizard checks preconditions, shows one step at a time, runs the commands those steps need, and verifies the result. Hand me the one command that launches it.
- A single one-line command with no login, credential, or typed value still gets the plain copy-pasteable block.
- When a wizard walks me through a web flow that shows its own numbered steps (like an AWS "Step 1 to Step 4" sidebar), give each of those steps its own wizard screen, titled with the site's step name, and end each screen with a pause that names the page I should land on next.
- For a credential, the wizard prompts with hidden input, saves to the agreed path with private permissions, and keeps the secret out of chat and shell history.

A wizard covers only the steps that need my hands: a sign-in, a passkey or MFA tap, a secret, or a setting with no API. Do every other step yourself with the CLI or API. If a console step only unlocks access (creating a key, approving a role), have me do just that step, then finish the rest yourself.

## Shared library

Build every wizard on `wizardlib`, which the dotfiles linker installs at `~/.config/dotfiles/wizardlib.py`, so all wizards look the same. It draws output with rich, prompts with click, and shows select lists with questionary, so wizards require uv: list those three packages in the script's dependency block as in the template. Import it with `sys.path.insert(0, str(Path.home() / ".config/dotfiles"))`, then `import wizardlib as w`. A wizard exits with one line when stdin is not a terminal.

```python
#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["click>=8.5,<9", "rich>=15,<16", "questionary>=2.1,<3"]
# ///
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path.home() / ".config/dotfiles"))
import wizardlib as w

ENV = Path.home() / ".config/example/example.env"
URL = "https://example.com/settings/keys"

wiz = w.Wizard("Example API key", 2, intro=[f"Saves EXAMPLE_API_KEY to {ENV}"])
wiz.banner()

wiz.stage("Create the key")
w.show_url(URL)
with w.private("sign-in and new key on screen"):  # off the --record video
    w.step("Sign in, click New key, then copy it.")
    w.pause("Copied? Press Enter")

wiz.stage("Save the key")
region = w.select("Which region is the key for?", ["us", "eu"])
key = w.ask_secret("Paste the key (hidden):", w.read_env(ENV, "EXAMPLE_API_KEY"))
wiz.write_env(ENV, "EXAMPLE_API_KEY", key)  # mode 600
wiz.write_env(ENV, "EXAMPLE_REGION", region)
with w.status("Checking the key"):
    time.sleep(1)  # stand-in for the command that verifies the key
w.ok("key accepted")
if not w.confirm("Revoked the old key?"):
    wiz.todo.append(f"revoke the old key at {URL}")
wiz.finish(ok=not wiz.todo)
```

Other helpers: `w.ask` (visible input, Enter keeps the current value; `private=True` keeps the answer out of a recording's log), `w.select` (arrow-key list, returns the chosen value), `w.status` (spinner around a command the wizard runs), `w.say`, `w.note`, `w.warn`, `w.ok`, `w.die`, and `w.write_secret_file` for key files. Never prompt inside `w.status`: the spinner redraws over the prompt. Close the `with` block first, then ask.

## Recording

Running any wizard with `--record` records the whole screen (macOS `screencapture`, no sound) plus a step log, with no wizard code needed. Importing `wizardlib` removes the flag from `sys.argv`, so argument parsing that runs after the import, click or argparse, never sees it. Runs go to `~/.local/state/wizard-recordings/<wizard>-<time>/` (directory mode 700, files 600) as `000.mov`, `001.mov`, ... and `steps.jsonl`. A clean `finish(ok=True)` with no todo deletes the run; a run that ends with todos, `die`, Ctrl-C, SIGTERM, or an exception is kept, and the recorder stops even if the wizard is killed, and kept runs older than 14 days are deleted at the next wizard start.

- Wrap every sign-in, MFA step, and screen that shows a key, recovery code, or token in `with w.private("reason"):`. The video stops for the block and a new segment starts after it, even when the block raises. Prompts inside it are logged without their answers. `w.ask_secret` does this on its own, and its value is never logged.
- Over SSH (`SSH_CONNECTION` set) the screen I look at is on the computer I connect from, so `--record` records no video and only writes `steps.jsonl`. Every line has a wall-clock `t` (UTC epoch seconds), so a client recorder on that computer can line its video up with the log. A client sets `WIZARD_RECORD_ID=<id>` on the wizard's command line, finds the run as the directory ending in `-<id>`, follows its `steps.jsonl` with `tail -F` over a second SSH connection, and stops its own segment on `private start` and `ask_secret` and starts the next on `private end` and `ask_secret end`. Its segment stops up to about half a second after the event, so the first half second of a private screen can be on the client's video. When the wizard exits, the client copies its segments into the kept run (directory 700, files 600) and runs `uv run --script ~/.config/dotfiles/wizardlib.py transcribe <run>`. That transcribes every `*.mov` and `*.mp4` in the run with `whisper-cli` in the background, using the first `ggml-*.bin` model in `~/.local/share/whisper-cpp/`. It writes `transcript.jsonl` (one line per spoken phrase with `segment`, `offset` in seconds into that movie, and `text`). A `transcribing` line in `steps.jsonl` means it started, a closing `transcript` line means `transcript.jsonl` is complete, and a `transcript skipped` line names what was missing.
- An agent reading a kept run checks `steps.jsonl` first, and `transcript.jsonl` with it when there is one. Each line names its `segment` and `offset` in seconds; extract only the frames near the reported moment, e.g. `ffmpeg -ss <offset> -i <segment> -frames:v 1 frame.png`. Never send frames or the video anywhere outside the machine.
