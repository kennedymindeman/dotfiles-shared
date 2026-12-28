#!/usr/bin/env python3
"""Apply hardened cross-platform defaults to Copilot CLI settings."""

import argparse
import json
import os
import re
import socket
import stat
import sys
import tempfile
import unicodedata
from pathlib import Path, PurePosixPath, PureWindowsPath


SENSITIVE_PATHS = (
    ".aws",
    ".claude",
    ".codex",
    ".config/Bitwarden CLI",
    ".config/gh",
    ".copilot/logs",
    ".copilot/permissions-config.json",
    ".copilot/session-state",
    ".git-credentials",
    ".gnupg",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".ssh",
    ".bash_history",
    ".zsh_history",
)

WINDOWS_SENSITIVE_PATHS = (
    "AppData/Local/Bitwarden",
    "AppData/Roaming/Bitwarden",
    "AppData/Roaming/GitHub CLI",
)

UNIX_SENSITIVE_PATHS = (
    "Library/Application Support/Bitwarden",
    "Library/Application Support/Bitwarden CLI",
)

COPILOT_SENSITIVE_PATHS = (
    "logs",
    "permissions-config.json",
    "session-state",
)


def require_object(parent, key, label):
    value = parent.get(key)
    if value is None:
        value = {}
        parent[key] = value
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    return value


def require_string_list(parent, key, label):
    value = parent.get(key)
    if value is None:
        value = []
        parent[key] = value
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"{label} must be an array of strings")
    return value


def home_path(home, relative, platform):
    path_class = PureWindowsPath if platform == "windows" else PurePosixPath
    home_path_value = path_class(home)
    if not home_path_value.is_absolute():
        raise ValueError("--home must be an absolute path")
    return str(home_path_value.joinpath(*relative.split("/")))


def merge_unique(existing, additions):
    return list(dict.fromkeys([*existing, *additions]))


def expand_home(item, home, platform):
    if item == "~" or item.startswith("~/"):
        return home_path(home, item[2:], platform)
    return item


def spellings(path, platform):
    """Return the path and, when this computer can follow links in it, its target."""
    if (platform == "windows") == (os.name == "nt") and os.path.isabs(path):
        return [path, os.path.realpath(path)]
    return [path]


def writable_path(item, home, platform, label):
    """Expand ~ and return an absolute path that means what it spells."""
    path_class = PureWindowsPath if platform == "windows" else PurePosixPath
    item = expand_home(item, home, platform)
    path = path_class(item)
    if not path.is_absolute() or ".." in path.parts or "\0" in item:
        raise ValueError(f"{label} entry must be an absolute path without ..: {item!r}")
    if platform == "windows":
        # Other spellings of a local folder that a comparison by name would miss.
        own_names = "|".join(
            re.escape(name)
            for name in (socket.gethostname(), os.environ.get("COMPUTERNAME", "localhost"))
        )
        this_computer = (
            rf"(localhost|127\.[\d.]+|::1|--1\.ipv6-literal\.net|({own_names})(\.[^\\]+)?)\.?"
        )
        if re.match(
            rf"\\\\([?.]\\|[^\\]+\\([a-z]|admin)\$|{this_computer}\\)",
            str(path),
            re.IGNORECASE,
        ) or any(part.endswith((".", " ")) or ":" in part for part in path.parts[1:]):
            raise ValueError(f"{label} entry must be a plain Windows path: {item!r}")
    elif path.parts[0] == "//":
        path = PurePosixPath("/", *path.parts[1:])
    return str(path)


def copilot_program_folders(home, platform):
    """Return the folders Copilot loads its own program from, on any platform."""
    folders = [
        home_path(home, path, platform)
        for path in (".cache/copilot", "AppData/Local/copilot", "Library/Caches/copilot")
    ]
    if (platform == "windows") == (os.name == "nt"):
        for name, inside in (
            ("COPILOT_PKG_CACHE_HOME", ""),
            ("COPILOT_CACHE_HOME", ""),
            ("XDG_CACHE_HOME", "copilot"),
            ("LOCALAPPDATA", "copilot"),
        ):
            value = os.environ.get(name, "")
            if os.path.isabs(value):
                folders.append(os.path.join(value, inside))
    return folders


def check_writable_path(path, denied_paths, platform, label):
    """Refuse a whole drive and any path that overlaps a protected one."""
    path_class = PureWindowsPath if platform == "windows" else PurePosixPath

    def forms(value):
        # macOS ignores case and Unicode composition, so compare that way everywhere.
        return {
            path_class(unicodedata.normalize("NFC", item).casefold())
            for item in spellings(value, platform)
        }

    def whole_drive(item):
        if item == item.parent:
            return True
        # These hold second names for folders that following links doesn't reveal.
        return sys.platform == "darwin" and (
            any(
                item.is_relative_to(alias)
                for alias in ("/system/volumes", "/.vol", "/.nofollow", "/.resolve")
            )
            or (item.is_relative_to("/volumes") and len(item.parts) <= 3)
        )

    candidates = forms(path)
    if any(whole_drive(item) for item in candidates) or (
        platform != "windows" and any(map(os.path.ismount, spellings(path, platform)))
    ):
        raise ValueError(f"{label} entry is a whole drive or share: {path}")
    for denied in denied_paths:
        for secret in forms(denied):
            if any(
                item.is_relative_to(secret) or secret.is_relative_to(item)
                for item in candidates
            ):
                raise ValueError(f"{label} entry {path} overlaps protected path {denied}")


def build_settings(
    existing,
    subagents,
    home,
    platform,
    sandbox_enabled=False,
    copilot_home=None,
    sensitive_paths=(),
    sandbox_mcp_servers=False,
    sandbox_options=None,
    added_paths=(),
):
    """Return updated settings. added_paths are writable paths an earlier link added."""
    if not isinstance(existing, dict):
        raise ValueError("Copilot settings must be a JSON object")
    if not isinstance(subagents, dict) or any(
        not isinstance(name, str) or not isinstance(config, dict)
        for name, config in subagents.items()
    ):
        raise ValueError("subagent settings must be an object of objects")

    existing["memory"] = False
    existing["effortLevel"] = "high"
    existing["includeCoAuthoredBy"] = True
    existing["theme"] = "default"
    existing["experimental"] = True
    existing["defaultPermissionMode"] = "assisted"

    footer = require_object(existing, "footer", "footer")
    footer.update(
        {
            "showModelEffort": True,
            "showDirectory": False,
            "showBranch": False,
            "showContextWindow": True,
            "showQuota": True,
            "showAiUsed": False,
            "showAgent": False,
            "showCodeChanges": False,
            "showUsername": False,
            "showSandbox": True,
            "showYolo": True,
            "showCiStatus": False,
            "showPullRequest": False,
            "showCustom": False,
        }
    )

    configured_subagents = require_object(existing, "subagents", "subagents")
    agents = require_object(configured_subagents, "agents", "subagents.agents")
    for name, config in subagents.items():
        target = require_object(agents, name, f"subagents.agents.{name}")
        target.update(config)

    disabled_mcp_servers = require_string_list(
        existing, "disabledMcpServers", "disabledMcpServers"
    )
    existing["disabledMcpServers"] = merge_unique(
        disabled_mcp_servers, ["github-mcp-server"]
    )

    sandbox_options = sandbox_options or {}
    # Loosening a sandbox that is off would only take effect by surprise later.
    loosen = sandbox_options if sandbox_enabled else {}
    sandbox = require_object(existing, "sandbox", "sandbox")
    sandbox.update(
        {
            "enabled": sandbox_enabled,
            "addCurrentWorkingDirectory": True,
            "sandboxMcpServers": sandbox_mcp_servers,
            "sandboxLspServers": True,
            "allowBypass": loosen.get("allowBypass", False),
            "allowDevToolAccess": False,
        }
    )

    auth = require_object(sandbox, "auth", "sandbox.auth")
    auth.update({"git": False, "gh": False})

    user_policy = require_object(sandbox, "userPolicy", "sandbox.userPolicy")
    filesystem = require_object(
        user_policy, "filesystem", "sandbox.userPolicy.filesystem"
    )
    denied_paths = require_string_list(
        filesystem, "deniedPaths", "sandbox.userPolicy.filesystem.deniedPaths"
    )
    platform_paths = (
        WINDOWS_SENSITIVE_PATHS if platform == "windows" else UNIX_SENSITIVE_PATHS
    )
    if copilot_home is None:
        copilot_home = home_path(home, ".copilot", platform)
    path_class = PureWindowsPath if platform == "windows" else PurePosixPath
    copilot_home_path = path_class(copilot_home)
    if not copilot_home_path.is_absolute():
        raise ValueError("--copilot-home must be an absolute path")
    filesystem["deniedPaths"] = merge_unique(
        denied_paths,
        [
            *[
                home_path(home, path, platform)
                for path in (*SENSITIVE_PATHS, *platform_paths, *sensitive_paths)
            ],
            *[
                str(copilot_home_path.joinpath(*path.split("/")))
                for path in COPILOT_SENSITIVE_PATHS
            ],
        ],
    )

    for path in sandbox_options.get("readwritePaths", ()):
        check_writable_path(
            path,
            # Copilot's own folders hold its settings, hooks, tool servers and program.
            # A command that can write there can switch its own sandbox off. The
            # installer's folder records which paths to take back.
            [
                *[expand_home(item, home, platform) for item in filesystem["deniedPaths"]],
                str(copilot_home_path),
                home_path(home, ".copilot", platform),
                home_path(home, ".config/dotfiles", platform),
                *copilot_program_folders(home, platform),
            ],
            platform,
            f"{sandbox_options['source']} readwritePaths",
        )
    wanted = loosen.get("readwritePaths", [])
    if wanted or added_paths:
        writable = require_string_list(
            filesystem, "readwritePaths", "sandbox.userPolicy.filesystem.readwritePaths"
        )
        ours = {path_class(path) for path in (*added_paths, *wanted)}
        filesystem["readwritePaths"] = [
            *[path for path in writable if path_class(path) not in ours],
            *wanted,
        ]
        if not filesystem["readwritePaths"]:
            del filesystem["readwritePaths"]

    network = require_object(user_policy, "network", "sandbox.userPolicy.network")
    if not isinstance(network.setdefault("allowOutbound", True), bool):
        raise ValueError("sandbox.userPolicy.network.allowOutbound must be true or false")
    network["allowLocalNetwork"] = loosen.get("allowLocalNetwork", False)

    if platform == "unix":
        seatbelt = require_object(user_policy, "seatbelt", "sandbox.userPolicy.seatbelt")
        seatbelt["keychainAccess"] = False

    return existing


def load_json(path, label):
    try:
        with path.open(encoding="utf-8-sig") as stream:
            return json.load(stream)
    except ValueError as error:
        raise ValueError(f"{label} is not valid JSON: {error}") from error


def load_sensitive(path):
    """Return an overlay's extra secret variables and home-relative paths."""
    if not path.exists():
        return {"env": [], "paths": []}
    data = load_json(path, str(path))
    if not isinstance(data, dict) or set(data) - {"env", "paths"}:
        raise ValueError(f"{path} must be an object with only env and paths")
    env = data.get("env", [])
    paths = data.get("paths", [])
    if not isinstance(env, list) or any(
        not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
        for name in env
    ):
        raise ValueError(f"{path} env must be an array of variable names")
    if not isinstance(paths, list) or any(
        not isinstance(item, str)
        or re.search(r"[\\:\n]", item)
        or any(part in ("", ".", "..") for part in item.split("/"))
        for item in paths
    ):
        raise ValueError(f"{path} paths must be an array of home-relative paths using /")
    return {"env": env, "paths": paths}


def load_sandbox(path, home, platform):
    """Return an overlay's sandbox switches and writable paths, with link targets."""
    data = load_json(path, str(path)) if path.exists() else {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must be an object")
    options = {"source": str(path)}
    for key in ("enabled", "allowLocalNetwork", "allowBypass"):
        options[key] = data.get(key, False)
        if not isinstance(options[key], bool):
            raise TypeError(f"{path} {key} must be true or false")
    paths = data.get("readwritePaths", [])
    label = f"{path} readwritePaths"
    if not isinstance(paths, list) or any(not isinstance(item, str) for item in paths):
        raise TypeError(f"{label} must be an array of paths")
    path_class = PureWindowsPath if platform == "windows" else PurePosixPath
    # Copilot's own dialog saves a link and its target, so grant both.
    granted = {}
    for item in paths:
        for spelling in spellings(writable_path(item, home, platform, label), platform):
            path = writable_path(spelling, home, platform, label)
            granted.setdefault(path_class(path), path)
    options["readwritePaths"] = list(granted.values())
    return options


def write_settings(path, settings):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f"refusing to replace symlinked settings file: {path}")
    if os.name != "nt":
        os.chmod(path.parent, stat.S_IRWXU)

    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent, prefix=f"{path.name}.", suffix=".tmp"
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(settings, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary_path, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(temporary_path, path)
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except (OSError, TypeError):
        temporary_path.unlink(missing_ok=True)
        raise


def apply_settings(
    settings_path,
    subagents_path,
    home,
    platform,
    sandbox_enabled=False,
    copilot_home=None,
    sensitive_path=None,
    sandbox_path=None,
):
    settings = load_json(settings_path, "Copilot settings") if settings_path.exists() else {}
    subagents = load_json(subagents_path, "subagent settings")
    updated = build_settings(
        settings,
        subagents,
        home,
        platform,
        sandbox_enabled=sandbox_enabled,
        copilot_home=copilot_home,
        sensitive_paths=load_sensitive(sensitive_path)["paths"] if sensitive_path else (),
        sandbox_options=(
            load_sandbox(sandbox_path, home, platform) if sandbox_path else None
        ),
    )
    write_settings(settings_path, updated)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", required=True, type=Path)
    parser.add_argument("--subagents", required=True, type=Path)
    parser.add_argument("--home", required=True)
    parser.add_argument("--copilot-home")
    parser.add_argument("--sensitive", type=Path)
    parser.add_argument(
        "--sandbox-config",
        type=Path,
        help="overlay copilot/sandbox.json; its loosening keys apply only with "
        "--sandbox-enabled true, which also decides over the file's enabled key",
    )
    parser.add_argument("--platform", required=True, choices=("unix", "windows"))
    parser.add_argument(
        "--sandbox-enabled",
        choices=("true", "false"),
        default="false",
    )
    args = parser.parse_args(argv)
    try:
        apply_settings(
            args.settings,
            args.subagents,
            args.home,
            args.platform,
            sandbox_enabled=args.sandbox_enabled == "true",
            copilot_home=args.copilot_home,
            sensitive_path=args.sensitive,
            sandbox_path=args.sandbox_config,
        )
    except (OSError, ValueError, TypeError) as error:
        parser.exit(1, f"apply-copilot-settings: {error}\n")


if __name__ == "__main__":
    main()
