#!/bin/sh
# PreToolUse hook (matcher: Write|Edit) for the reviewer agent. Allows file
# writes only inside a scratch dir made by
#   mktemp -d "${TMPDIR:-/tmp}/claude-review-XXXXXX"
# that the current user owns with mode 700, plus the findings file (below).
# Paths are compared after
# resolving symlinks, so a link from the scratch dir into the repo is blocked.
# Exit 2 = block; fails closed when the input can't be parsed.
#
# On Windows (Git Bash) paths look like C:\dir\file or C:/dir/file. The path
# must name the folder directly, so a link, a short name or different letter
# case is refused. Git Bash invents Unix modes there, so the folder's owner and
# access list stand in for mode 700; see private_dir.
set -u
block() {
  echo "Blocked: reviewer writes only go in a dir made by mktemp -d \"\${TMPDIR:-/tmp}/claude-review-XXXXXX\", or to a .md findings file directly in a mode-700 ~/.cache/review-findings ($1: ${path:-no path})." >&2
  exit 2
}
path=
case "$(uname -s)" in MINGW* | MSYS* | CYGWIN*) windows=1 ;; *) windows= ;; esac
command -v jq >/dev/null 2>&1 || block "jq not found"
path=$(jq -r '.tool_input.file_path // empty' 2>/dev/null)
if [ "$windows" ]; then
  # A /tmp/x path means one folder to Git Bash and another to Windows programs.
  case "$path" in [A-Za-z]:[/\\]*) ;; *) block "not a path like C:/dir/file" ;; esac
  case "$path" in */*\\* | *\\*/*) block "mixed slashes" ;; esac
  path=$(printf '%s' "$path" | tr '\\' /)
  drive=$(printf '%s' "${path%%:*}" | tr '[:lower:]' '[:upper:]')
  path=$drive:${path#*:}
  # name:stream writes a hidden stream; Windows drops trailing dots and spaces.
  case "${path#*:}/" in *:*) block "colon in a name" ;; *[.\ ]/*) block "name ends in a dot or space" ;; esac
else
  case "$path" in /*) ;; *) block "not an absolute path" ;; esac
fi
case "/$path/" in */../*|*/./*) block "dot path component" ;; esac
[ -L "$path" ] && block "target is a symlink"
[ -d "$path" ] && block "target is a directory"
# A hard link would let a write reach a file outside the allowed dirs.
[ -n "$(find "$path" -maxdepth 0 -links +1 2>/dev/null)" ] && block "target has another hard link"

# Print a folder's real path: links resolved and, on Windows, short names
# expanded.
resolve() {
  resolved=$(cd "$1" 2>/dev/null && pwd -P) || return 1
  if [ "$windows" ]; then cygpath -m -l "$resolved"; else printf '%s\n' "$resolved"; fi
}

# True when the folder is yours and closed to other users. Windows folders
# inherit access, so named accounts the user let into the parent folder are
# accepted; groups that hold every user of the machine are not. Windows also
# checks the folder name's letter case here, since cygpath keeps it as typed.
private_dir() {
  if [ "$windows" ]; then
    [ "$(REVIEW_DIR=$1 "$(cygpath -S)/WindowsPowerShell/v1.0/powershell.exe" -NoProfile -NonInteractive -Command "
      \$ErrorActionPreference = 'Stop'
      \$sid = [Security.Principal.SecurityIdentifier]
      \$me = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
      \$acl = [IO.Directory]::GetAccessControl(\$env:REVIEW_DIR)
      \$dir = [IO.DirectoryInfo]\$env:REVIEW_DIR
      if (\$dir.Parent.GetDirectories(\$dir.Name)[0].Name -cne \$dir.Name) { 'wrong case'; exit }
      # An elevated session's folders belong to Administrators (S-1-5-32-544).
      if (@(\$me, 'S-1-5-32-544') -notcontains \$acl.GetOwner(\$sid).Value) { 'not yours'; exit }
      # Everyone, Local, Network, Interactive, Anonymous, Authenticated Users,
      # Users, Guests, Power Users, and a domain's users, guests and computers.
      \$wide = '^S-1-(1-0|2-0|5-(2|4|7|11|32-54[567]|21-.*-51[345]))\$'
      foreach (\$rule in \$acl.GetAccessRules(\$true, \$true, \$sid)) {
        if (\$rule.AccessControlType -eq 'Allow' -and \$rule.IdentityReference.Value -match \$wide) { 'shared'; exit }
      }
      'private'" </dev/null 2>/dev/null | tr -d '\r')" = private ]
  else
    [ -n "$(find "$1" -maxdepth 0 -type d -user "$(id -u)" -perm 700 2>/dev/null)" ]
  fi
}

tmp=$(resolve "${TMPDIR:-/tmp}") || block "temp dir missing"

# Resolve the deepest existing ancestor; components below it don't exist yet.
dir=$(dirname "$path")
while [ ! -d "$dir" ]; do
  { [ -e "$dir" ] || [ -L "$dir" ]; } && block "ancestor is not a directory"
  dir=$(dirname "$dir")
done
real=$(resolve "$dir") || block "cannot resolve parent"
[ -z "$windows" ] || [ "$dir" = "$real" ] || block "spelled differently from its real folder $real"

# The one write outside the scratch dir: the findings file, a .md file
# directly inside ~/.cache/review-findings, whose real path must be exactly
# <real home>/.cache/review-findings (no symlinked .cache or findings dir),
# owned by you with mode 700.
home=${HOME:-}
case "$home" in /*) ;; *) home= ;; esac
case "$path" in
  *.md)
    if [ -n "$home" ] && [ "$dir" = "$(dirname "$path")" ] \
      && realhome=$(resolve "$home") \
      && findings=$(resolve "$home/.cache/review-findings") \
      && [ "$findings" = "$realhome/.cache/review-findings" ] \
      && [ "$real" = "$findings" ] \
      && private_dir "$findings"; then
      exit 0
    fi ;;
esac

case "$real/" in
  "$tmp"/claude-review-?*/*) ;;
  *) block "outside the scratch dir" ;;
esac
rest=${real#"$tmp"/}
scratch=$tmp/${rest%%/*}
private_dir "$scratch" || block "scratch dir not owned by you with mode 700, or its name's letter case differs"
exit 0
