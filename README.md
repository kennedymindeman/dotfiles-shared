# dotfiles-shared

Shared terminal, editor, Git, and Copilot configuration for Windows, Red Hat Linux,
and macOS. Clone this repository over HTTPS without signing into GitHub. It contains
no Git identity, credential helpers, personal services, history sync, or private
repository dependency.

Choose the `work` or `home` profile for each installation. Cloning these files
needs no account.

## Set up Red Hat Linux

Install Git and Python 3.11 or newer through your package source. Clone
this repository, then inspect the package plan:

```sh
git clone https://github.com/kennedymindeman/dotfiles-shared.git ~/dotfiles-shared
sh ~/dotfiles-shared/install.sh --profile work --dry-run
sh ~/dotfiles-shared/install.sh --profile work
sh ~/dotfiles-shared/link.sh --profile work --dry-run
sh ~/dotfiles-shared/link.sh --profile work
```

The package installer uses enabled DNF repositories. It stops before installing
anything if a required package is unavailable. Install the missing tools through
a suitable package source and rerun. It does not enable EPEL,
CRB, or Copr, add repositories, or execute remote install scripts. RHEL releases
and enabled repositories differ, so a full setup can require additional
packages.

Start a new `zsh` shell after linking. The installer does not change your login shell.
Bash receives the Copilot launcher; the full interactive shell configuration is zsh.

## Set up Windows

Install Git, Python 3.11+, and PowerShell 7 with winget, then open a new PowerShell 7
window so the new executables are on PATH:

```powershell
winget install --id Git.Git --exact --source winget
winget install --id Python.Python.3.14 --exact --source winget
winget install --id Microsoft.PowerShell --exact --source winget
```

Clone and review the setup plan:

```powershell
git clone https://github.com/kennedymindeman/dotfiles-shared.git "$HOME\dotfiles-shared"
& "$HOME\dotfiles-shared\install.ps1" -Profile work -DryRun
& "$HOME\dotfiles-shared\install.ps1" -Profile work
& "$HOME\dotfiles-shared\link.ps1" -Profile work -DryRun
& "$HOME\dotfiles-shared\link.ps1" -Profile work
```

The installer uses exact winget package IDs and installs PSFzf for the current user.
The linker preserves existing PowerShell profile content and uses copies where
Windows symlinks would need extra privileges. It does not change execution policy
or PowerShell Gallery trust. Native Windows has no tmux; use tmux on the Linux host.

## Set up macOS

With Homebrew and Python 3.11+ already installed, run the same `install.sh` and
`link.sh` commands. Package installation uses Homebrew and does not bootstrap it.

## Configure Git identity

Existing Git identity and credential settings are preserved. A fresh installation
requires you to choose an identity before committing:

```sh
git config --global user.name 'Your Name'
git config --global user.email 'you@example.com'
```

Use a repository-local identity or Git include rules when appropriate.

If the host sets `COPILOT_HOME`, the linker installs Copilot instructions and
settings there. The shell launcher pins the inherited location and rejects later
overrides.

## Copilot permissions

Copilot uses assisted approvals. The work profile enables the sandbox for
commands and language servers. Relinking preserves the saved boolean
`sandbox.sandboxMcpServers` in Copilot's `settings.json`. Work defaults
to sandboxing MCP servers when the setting is missing or when switching
from home. A session-only change does not update this preference.
Both work launchers request
`--sandbox` even if an old overlay opted out. The settings disable
Git and GitHub CLI credential injection and developer tool access. They also
disable bypass and local network access unless an overlay
[loosens the sandbox](#loosen-the-sandbox). Outbound access defaults to on for approved services.
Existing outbound blocks, host rules and proxy settings remain in place.
This does not restrict outbound traffic to approved hosts by itself.

The work [researcher](copilot/work/researcher.agent.md) only gets web fetch
and the two named search and fetch tools in the [optional Exa setup](examples/work-overlay/README.md).
The launcher disables built-in MCP servers. Without an approved search server,
provide a public documentation URL. Send only public questions. A short report
can still carry misleading claims, so check the evidence before acting.

After relinking, start a fresh shell and Copilot session in a project. Run
`/sandbox status`, `/sandbox policy` and `/mcp list`. Check that shell
sandboxing is on, verify the effective MCP setting and check that local
servers connect. Try a public lookup with the researcher. Remote
servers run elsewhere. Localhost services, credential access and some Windows
proxy configurations can fail under these restrictions. Check the
[network settings](https://docs.github.com/en/copilot/how-tos/cloud-and-local-sandboxes/configuring-local-sandbox-settings)
with your administrator before changing access. Only a
[managed sandbox policy](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-command-reference#enterprise-managed-sandbox-floor)
can require Copilot to stop if the sandbox is unavailable.

### Loosen the sandbox

An overlay's `copilot/sandbox.json` can open three gaps when the sandbox blocks
real work. Each is closed by default. Add only the keys you need:

```json
{
  "allowLocalNetwork": true,
  "allowBypass": false,
  "readwritePaths": ["~/scratch"]
}
```

- `allowLocalNetwork` lets sandboxed commands reach localhost and the local
  network, including any service there that trusts local callers.
- `allowBypass` lets a single command run outside the sandbox, with your full
  file and network access and your real credentials. Approvals run in assisted
  mode, where a model may approve the command without asking you, so this is
  not a hard limit. `/sandbox disable` also turns the sandbox off for you,
  unless managed policy forbids it.
- `readwritePaths` lets sandboxed commands change and delete everything in those
  folders. If one holds code that later runs outside the sandbox, such as the
  overlay itself, a command can use it to get out. Don't list a folder inside
  another writable folder, because a command could replace it with a link to
  somewhere else. A folder reached through a link is added with its target.

Paths must be absolute or start with `~/`, without `..`. Linking refuses a path
that equals, contains or lies inside a denied path, including those from
`copilot/sensitive.json` and any you denied in Copilot. That rules out the home
folder, its parents and `~/.config`, because each holds a denied path. It also
refuses:

- Copilot's own folder and the ones it loads its program from, and everything in
  them, where a command could get out of its sandbox. That rules out `~/.cache`,
  `~/Library/Caches` and `~/AppData/Local`; list a folder inside, such as
  `~/.cache/uv`
- `~/.config/dotfiles` and everything in it, where the linker keeps its records
- a whole drive or network share, including any mount point on macOS and Linux
- shares on this computer, such as `\\localhost\team`; use the local path

List the narrower folder you need instead. Links are followed for this check.

The keys apply only while the sandbox is on. Work keeps it on whatever `enabled`
says. Remove a key and relink to close its gap again. Every path the overlay
lists belongs to the linker, even one you had already added in Copilot, so
removing it from the overlay removes it from Copilot too. Other paths you added
in Copilot stay. The linker records its paths in
`~/.config/dotfiles/copilot-writable-paths.json`. If that file is lost after a
path has left the overlay but before you relink, the path stays in Copilot until
you remove it there.

`bin/apply-copilot-settings.py` run by itself takes the file with
`--sandbox-config` and needs `--sandbox-enabled true` for the keys to apply. It
keeps no record of the paths it adds, so remove those yourself.

## Serve a local wiki over MCP

[bin/wiki_mcp.py](bin/wiki_mcp.py) serves only `wiki_search` and
`wiki_section` over stdio. It uses the same file selection as the
[manual command](#search-a-local-wiki-manually), rebuilds an in-memory index
on each call and keeps no query history. It never syncs the checkout.
Choose a directory whose contents the client may read. The client can
send returned text to its model. Treat page contents as data.

Run `uv run --script bin/wiki_mcp.py --wiki "/absolute/path/to/notes"`
or use Python 3.11+ with SQLite FTS5 and `mcp==2.3.0` installed.
The server waits for an MCP client. Set `WORK_WIKI_DIR` in place of
`--wiki` if preferred. See the [opt-in Copilot setup](examples/work-overlay/README.md#local-wiki).

Search with a few keywords. Pick up to five relevant results from the
20 excerpts and call `wiki_section` with each relative path and line.
Retry empty searches with fewer terms. Verify the answer against the
returned sections. For example, search for `build cache`, then open
`guide.md` at line 12 if the result starts with `guide.md:12:`.
Use `candidates=false` for five compact hits or `detailed=true` for
up to 100 matching lines.

## Search a local wiki manually

The linker does not install or run [wiki_search.py](bin/wiki_search.py).
To try it from this checkout, choose an approved local directory of UTF-8
Markdown files. Use Python 3.11+ with SQLite FTS5 (`python3` on Unix).

```sh
python bin/wiki_search.py --wiki "$HOME/notes" --query "build cache"
python bin/wiki_search.py --wiki "$HOME/notes" --section guide.md 12
```

Use the relative path and line number from a result to open that section.
Use an absolute directory path. You can set `WORK_WIKI_DIR` instead of
passing `--wiki`. There is no default.
Each run builds an in-memory index and saves no history. It skips hidden
entries, links and nested repositories. Inside a Git checkout it searches
only tracked, unconflicted `.md` files.

If a page contains all the keywords, the command prints up to 20 excerpts,
including partial matches. Sections matching more distinct keywords come
first. Within each group, `log.md` comes last. Ties favor pages containing
all keywords, then use the page score followed by the section score.
Both use SQLite FTS5's BM25 ranking with
extra weight for headings. A separate line index finds the matching line
within each section. Select up to five relevant excerpts, open the sections
you need and verify changeable facts against their original sources.

### Reuse the search in another wiki

To use this in another repository, copy `bin/wiki_search.py` and
`tests/test_wiki_search.py` with those paths. Run the synthetic tests with
`python -B -m unittest discover -s tests -p test_wiki_search.py`. Try keywords
from a familiar page and check that the returned line opens the right section.

The script runs independently of dotfiles. To adapt an existing tool, keep
its access rules and file selection. Use `sections()` to split Markdown
outside code fences and `index()` as the reference for the three tables.
Pass quoted keyword tokens to `candidates()`. Use `section()` to retrieve
evidence by relative path and line. A line can move between calls if someone
edits the page.

Before switching, label the sections that answer a sample of real questions.
Run both searches against the same snapshot. Compare how often a correct
section appears in the first five and first 20 results, then check whether
the passages still support the answers.

## Install agent skills

The shared agents are small single-job agents. The `builder`, `general-purpose`,
`researcher`, and `reviewer` agents preload skills from [kennedymindeman/skills](https://github.com/kennedymindeman/skills),
and the home Copilot `researcher` also preloads `research` from [mattpocock/skills](https://github.com/mattpocock/skills).
The work Copilot researcher uses its own instructions without preloaded skills.
Install those skills for each agent harness you use:

```sh
npx skills add kennedymindeman/skills -g -a claude-code -s subagent-rules builder-rules researcher-rules fetch-media review-evidence -y
npx skills add mattpocock/skills -g -a claude-code -s research -y
npx skills add kennedymindeman/skills -g -a github-copilot -s subagent-rules builder-rules researcher-rules fetch-media review-evidence -y
npx skills add mattpocock/skills -g -a github-copilot -s research -y
npx skills add kennedymindeman/skills -g -a codex -s review-evidence -y
```

Claude agents use `model: opus`, which follows the newest Opus your provider
recommends. Copilot agent files have no alias for the newest model, so they
inherit the session model. To pin one, set the version in the overlay's
`copilot/subagents.json`, as in [the work example](examples/work-overlay/copilot/subagents.json),
and update it when a new Opus ships.

## Update or change profiles

The profile resolves from `--profile`, then the profile and overlay recorded by
the last link, then `DOTFILES_ENV`, then `~/.dotfiles-env`. There is no default.
Invalid or absent choices stop before configuration writes. A rerun without
`--profile` stops if the recorded overlay no longer exists.
`--dry-run` validates conflicts and prints planned changes without writing files.

To pick up changes, pull; the hook relinks. The linker installs a `post-merge`
Git hook in this checkout, and in the overlay when it is a Git checkout, that
reruns the linker with the recorded profile and overlay. When the overlay holds
this checkout as a submodule, the overlay's hook first updates the submodule to
the commit the overlay records. It leaves a submodule that is on a branch
alone; relink by hand after you finish there. The hook never fails
the pull: on a linker error it prints the error and the command to rerun. The
linker leaves an existing hook in place and prints a warning when it did not
write that hook, when the hook was edited after a link, or when it is a symlink.
It also installs nothing when `core.hooksPath` is set, since that folder serves
other repositories. In each case, relink by hand in that checkout. Claude Code's SessionStart freshness hook also
reports when `~/.claude/CLAUDE.md` is older than this checkout's rules.

To relink by hand, run the linker without arguments to reuse the recorded
profile and overlay:

```sh
git pull
./link.sh
```

On Windows, run `git pull` and then `.\link.ps1`; the hook needs PowerShell 7
(`pwsh`). Passing `--profile` without `--overlay` removes the overlay (see below).

The linker records installed files and managed blocks in
`~/.config/dotfiles/state.json`. Before replacing a file it saves its previous
contents under `~/.config/dotfiles/backups/`. Unix config symlinks load other
updates from this checkout immediately; Windows copies refresh when relinked.
Agent rules go to `~/.codex/AGENTS.md`, `~/.claude/CLAUDE.md`,
`~/.gemini/AGENTS.md` (Antigravity), and `~/.copilot/copilot-instructions.md`.
The linker removes the managed block that earlier versions wrote to
`~/AGENTS.md`, keeping any other text in that file.

To change a previously installed `home` profile to `work`, use this repository
with `--profile work`. The linker removes
unchanged files it owns and replaces its managed blocks. Edited files, old untracked
installations, external MCP registrations, and known private startup or service references
require review before the switch. Existing agent instructions outside managed blocks
also require review. An old Windows `WEZTERM_CONFIG_FILE` override must be reviewed
and removed from the user environment before switching. Backups can contain personal
settings, so migrating an existing personal account does not sanitize that account.
Restart shells, tmux servers, and agent sessions after migration to clear loaded code.

## Use the herdr keys

The shared herdr config adds two keys. Both run scripts in `herdr/` from this
checkout with the Python that ran the link, so relink after removing that Python.

| Key | Action |
| --- | --- |
| `prefix+a` | Focus the next agent waiting on you: blocked agents first, then finished ones, newest finish first. Repeat presses cycle. |
| `prefix+/` | Prompt for a word, search the titles and conversations of Copilot sessions open in herdr, pick one in fzf with snippet previews, and focus its tab. |

An overlay `[[keys.command]]` with the same `key` replaces either binding.

## Add a private overlay

Keep common configuration here and environment-specific additions in separate
private overlay repositories. Clone only the overlay needed on that machine.
The public setup never fetches an overlay.

An overlay must contain `profiles/work.json` for `--profile work`, or
`profiles/home.json` for `--profile home`. The filename declares the supported
profile; a home-only overlay cannot be selected for work. There is no fallback to
the other profile. Start with [the synthetic work example](examples/work-overlay/README.md).

After cloning and reviewing an overlay at `~/dotfiles-work`:

```sh
sh ~/dotfiles-shared/link.sh --profile work --overlay ~/dotfiles-work --dry-run
sh ~/dotfiles-shared/link.sh --profile work --overlay ~/dotfiles-work
```

```powershell
& "$HOME\dotfiles-shared\link.ps1" -Profile work -Overlay "$HOME\dotfiles-work" -DryRun
& "$HOME\dotfiles-shared\link.ps1" -Profile work -Overlay "$HOME\dotfiles-work"
```

Use `--profile home` with the separate home overlay on personal machines.
With `--profile`, always pass `--overlay` when retaining it: omission removes the previous overlay's
unchanged owned files and replaces its managed blocks with shared configuration.
Selecting another overlay performs the same cleanup before installing its additions.
Existing references to the previous overlay outside managed blocks require review.
Backups remain on the machine; restart shells, tmux, and agents after a change.

The manifest maps destination paths relative to the user's home to source paths
relative to the overlay. Groups are `files` for every platform, `unix` or `windows`,
and optionally `darwin` or `linux`. Shared files, generated blocks,
and ownership state cannot be replaced by manifest entries. Files use the same
ownership checks and backups as shared configuration. The overlay is trusted code;
review it before linking.

These optional files load after the shared configuration; `<profile>` is exactly
`work` or `home`. Omit anything the environment does not need.

| Overlay file | Behavior |
| --- | --- |
| `gitconfig.<profile>` | Git include after shared preferences; identity or environment-specific includes. `diffCoverage.ownedRemote = <host>/<owner>`, repeatable, lists whose repositories the Claude Code coverage hook may run tests in; without it the hook does nothing |
| `agents/<profile>.md` | Appended to generated agent instructions; shared work rules remain present |
| `agents/home.codex.override.md` | Replaces the entire managed block in `~/.codex/AGENTS.md` for home only. Missing or blank files keep the usual core and home rules. |
| `agents/<profile>.claude.md` | Appended to `~/.claude/CLAUDE.md` only, after `agents/<profile>.md`, for Claude Code-only rules |
| `zshrc.<profile>`, `bashrc.<profile>` | Sourced after the corresponding shared shell setup on Unix |
| `tmux.<profile>.conf` | Sourced after shared tmux on Unix |
| `powershell/profile.<profile>.ps1` | Sourced after shared PowerShell setup on Windows |
| `herdr.<profile>.toml`, `herdr.<profile>.<os>.toml` | Merged in that order into shared `herdr/config.toml` (overlay tables extend, arrays of tables such as `[[keys.command]]` append and an entry with the same `key` replaces the shared one, other values replace), e.g. `terminal.default_shell`; `<os>` is `windows`, `darwin`, or `linux`; herdr has no include. Once herdr rewrites its config from Settings, linking keeps that file with a warning |
| `copilot/subagents.json` | Merged subagent fields; unchanged owned fields removed when no longer configured |
| `copilot/sandbox.json` | Home defaults to off. Set `{"enabled": true}` to enable the home sandbox with MCP servers outside it. Work always sandboxes commands and preserves the saved MCP preference on relink. `allowLocalNetwork`, `allowBypass` and `readwritePaths` [loosen the sandbox](#loosen-the-sandbox) while it is on. Both profiles reject invalid values. Managed policy can require stricter settings. |
| `copilot/sensitive.json` | Extra secrets for Copilot, e.g. `{"env": ["EXAMPLE_TOKEN"], "paths": [".config/example"]}`; `env` names join `--secret-env-vars`, home-relative `/`-separated `paths` join the sandbox deny list and launch refusal; invalid files fail linking and refuse launch |

Shell blocks set `DOTFILES_ENV` and `DOTFILES_PRIVATE_DIR` to the selected profile
and overlay; they clear `DOTFILES_PRIVATE_DIR` when no overlay is selected. Keep
credentials in machine-local storage or a credential manager. Private
repositories are suitable for environment-specific instructions and identity,
not secrets.

For tmux's shared `C-b ?` menu, an overlay can set
`@dotfiles-window-switch-command` (default `choose-tree -Zw`) and
`@dotfiles-waiting-command` (default empty). The latter enables the optional
`waiting agent` action on `g`. The six common actions stay defined in the shared
menu. Loading shared tmux again restores both defaults; the selected overlay loads
after it. Separate key bindings can use the same commands.

## Contribute

Read [AGENTS.md](AGENTS.md) before editing or publishing. Changes, fixtures, commit
metadata, issues, and pull requests must be suitable for public access.

## Validate changes

```sh
uv run --no-project --python 3.12 python -B -m unittest discover -s tests -p 'test_*.py' -v
sh tests/test_copilot_shell_defaults.sh
```

Without uv, run the first line as `python3 -B -m unittest ...` on Python 3.11 or newer.

On Windows, also run `./tests/test_copilot_shell_defaults.ps1` in PowerShell.
CI runs the Python tests on Linux, macOS, and Windows, plus the native shell tests.
