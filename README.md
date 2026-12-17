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

## Configure Copilot sandboxing

The work launcher warns when a local mandatory sandbox policy is absent. If a
policy file is present, the launcher refuses to start unless it passes
validation. See
[the policy example](copilot/managed-settings.example.json) and
[GitHub's managed settings deployment instructions](https://docs.github.com/en/copilot/how-tos/administer-copilot/manage-for-enterprise/use-managed-settings/deploy-managed-settings).
The file belongs at:

| Platform | Managed policy file |
| --- | --- |
| Red Hat Linux | `/etc/github-copilot/managed-settings.json` |
| Windows | `%ProgramFiles%\GitHubCopilot\managed-settings.json` |
| macOS | `/Library/Application Support/GitHubCopilot/managed-settings.json` |

The policy requires `sandbox.enabled: true`, `sandbox.failIfUnavailable: true`,
and `sandbox.allowBypass: false`. These settings make Copilot block model and tool
execution when it cannot enforce sandboxing. See [GitHub's sandbox policy reference](https://docs.github.com/en/copilot/reference/enterprise-administrators/enterprise-managed-settings#sandbox).
The linker cannot install an administrator-owned policy.

On Linux, the launcher also checks bubblewrap 0.5+, slirp4netns, compatible
`unshare`/`nsenter`, iptables tools, and `/dev/net/tun`. An older RHEL release can
lack the required util-linux capabilities. On Windows it checks the native
sandbox capabilities. If a host fails these checks, the launcher warns and lets
Copilot apply its configured sandbox behavior.

The shell functions are convenience checks. Copilot and its managed policy enforce
the security boundary. A missing local policy file does not prove that managed
settings delivered through registry, MDM, or the server are absent. On Windows,
a local policy file needs the appropriate ACLs; the Python check does not
validate ACLs. Package tests and mocked launcher tests do not prove OS containment.
Check `/sandbox status` and `/sandbox policy` in the installed CLI to inspect
the effective policy on that machine.

Copilot uses assisted approvals: a model approves requests it judges safe and
prompts for the rest. The user-level sandbox is off unless the overlay's
`copilot/sandbox.json` turns it on; a managed policy can still require it. When
it is on, it restricts sensitive paths, and MCP servers run outside it so they
can reach their credentials and local services. The launcher disables Copilot's
built-in MCP servers.

## Install agent skills

The shared agents are small single-job agents. The `builder`, `general-purpose`,
`researcher`, and `reviewer` agents preload skills from [kennedymindeman/skills](https://github.com/kennedymindeman/skills),
and the Copilot `researcher` also preloads `research` from [mattpocock/skills](https://github.com/mattpocock/skills).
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
Agent rules go to `~/.codex/AGENTS.md`, `~/.claude/CLAUDE.md`, and
`~/.copilot/copilot-instructions.md`. The linker removes the managed block that
earlier versions wrote to `~/AGENTS.md`, keeping any other text in that file.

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
and optionally `darwin` or `linux`. Shared files, generated blocks, policy helpers,
and ownership state cannot be replaced by manifest entries. Files use the same
ownership checks and backups as shared configuration. The overlay is trusted code;
review it before linking. It does not waive the Copilot launcher's policy checks.

These optional files load after the shared configuration; `<profile>` is exactly
`work` or `home`. Omit anything the environment does not need.

| Overlay file | Behavior |
| --- | --- |
| `gitconfig.<profile>` | Git include after shared preferences; identity or environment-specific includes |
| `agents/<profile>.md` | Appended to generated agent instructions; shared work rules remain present |
| `agents/<profile>.claude.md` | Appended to `~/.claude/CLAUDE.md` only, after `agents/<profile>.md`, for Claude Code-only rules |
| `zshrc.<profile>`, `bashrc.<profile>` | Sourced after the corresponding shared shell setup on Unix |
| `tmux.<profile>.conf` | Sourced after shared tmux on Unix |
| `powershell/profile.<profile>.ps1` | Sourced after shared PowerShell setup on Windows |
| `herdr.<profile>.toml`, `herdr.<profile>.<os>.toml` | Merged in that order into shared `herdr/config.toml` (overlay tables extend, arrays of tables such as `[[keys.command]]` append and an entry with the same `key` replaces the shared one, other values replace), e.g. `terminal.default_shell`; `<os>` is `windows`, `darwin`, or `linux`; herdr has no include. Once herdr rewrites its config from Settings, linking keeps that file with a warning |
| `copilot/subagents.json` | Merged subagent fields; unchanged owned fields removed when no longer configured |
| `copilot/sandbox.json` | `{"enabled": true}` turns the Copilot sandbox on in `~/.copilot/settings.json`; without the file it stays off. A value other than `true` or `false` fails linking. The work launcher's managed policy check still applies |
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
