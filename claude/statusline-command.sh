#!/bin/bash
# Claude Code statusLine: chrome only. Directory/git/branch are already shown
# by starship on the prompt line below, so this deliberately omits them.
# Shows: short model name (+1M tag for large-context variants), context
# window used %, and cache-read share with miss/cold warnings. Claude.ai
# rate-limit usage gets its own line above, in the right-hand corner. Any
# missing field is dropped silently rather than printing "null" or erroring.
# Starting a process is slow on Windows, so one jq call reads every field and
# the rest uses bash builtins where it can. Must run on macOS bash 3.2.
command -v jq >/dev/null 2>&1 || exit 0
columns=$COLUMNS  # set by Claude Code; saved before bash can update it
export LC_ALL=C   # same number and time formats everywhere

# Fields are joined with the unit separator, which keeps empty ones in place.
IFS=$'\037' read -r ctx_size remaining ctx_used c_read c_write c_in \
  five five_reset week week_reset sid model tpath < <(jq -r '
  def int: if type == "number" then round else "" end;
  .context_window as $c | ($c.current_usage // {}) as $u | .rate_limits as $r
  | [ ($c.context_window_size | int),
      ($c.remaining_percentage // ""),
      ($c.remaining_percentage | if type == "number" then 100 - . else "" end),
      ($u.cache_read_input_tokens // 0),
      ($u.cache_creation_input_tokens // 0),
      ($u.input_tokens // 0),
      ($r.five_hour.used_percentage | int), ($r.five_hour.resets_at | int),
      ($r.seven_day.used_percentage | int), ($r.seven_day.resets_at | int),
      (.session_id // ""), (.model.display_name // ""), (.transcript_path // "") ]
  | map(tostring) | join("\u001f")')
tpath=${tpath%$'\r'}  # jq ends lines with CRLF on Windows

# The builtin clock needs bash 4.2; macOS has 3.2 and BSD date.
if printf -v now '%(%s)T' -1 2>/dev/null; then
  fmt_time() { printf -v "$1" "%($3)T" "$2"; }
else
  now=$(date +%s)
  fmt_time() { printf -v "$1" '%s' "$(date -r "$2" "+$3")"; }
fi

model=${model#Claude }
if [ -n "$ctx_size" ] && [ "$ctx_size" -ge 1000000 ] 2>/dev/null; then
  model="$model (1M)"
fi

ctx_str=""
[ -n "$ctx_used" ] && printf -v ctx_str 'ctx %.0f%% used' "$ctx_used"

# Cache: share of the last request's input served from cache reads. A request
# that writes more than it reads rebuilt the prefix at full price (MISS).
# Assumes the 1h cache TTL, so a transcript idle 60m+ means the next prompt
# pays to rebuild the cache (COLD).
cache_str=""
c_total=$(( ${c_read:-0} + ${c_write:-0} + ${c_in:-0} ))
if [ "$c_total" -gt 0 ]; then
  cache_str="cache $(( c_read * 100 / c_total ))%"
  [ "$c_write" -gt "$c_read" ] && cache_str="$cache_str \033[0;33mMISS $((c_write / 1000))k\033[0;2m"
fi
if [ -f "$tpath" ]; then
  # GNU form first: GNU stat reads -f as "file system" and prints junk.
  idle=$(( now - $(stat -c %Y "$tpath" 2>/dev/null || stat -f %m "$tpath") ))
  if [ "$idle" -ge 3600 ]; then
    cache_str="$cache_str \033[0;31mCOLD\033[0;2m"
  elif [ "$idle" -ge 3000 ]; then
    cache_str="$cache_str \033[0;33mcold in $(( (3600 - idle) / 60 ))m\033[0;2m"
  fi
fi

# Cache the context fill per session so the UserPromptSubmit hook in
# settings.json can surface it to Claude (hooks don't receive context_window).
if [ -n "$sid" ] && [ -n "$remaining" ]; then
  [ -d "$HOME/.cache/claude-ctx" ] || mkdir -p "$HOME/.cache/claude-ctx"
  printf 'ctx: %dk used of %dk (%.0f%% left)' "$((c_total / 1000))" "$((${ctx_size:-0} / 1000))" "$remaining" > "$HOME/.cache/claude-ctx/$sid"
fi

# Usage line. reset_label sets $label to a local time within a day, a weekday
# within six days, and a date beyond that, where a weekday would be ambiguous.
reset_label() {
  label=""
  [ -z "$1" ] && return
  local away=$(( $1 - now ))
  if [ "${away#-}" -lt 86400 ]; then
    fmt_time label "$1" '%I:%M %p'
    label=${label#0}
  elif [ "$away" -gt 0 ] && [ "$away" -lt 518400 ]; then
    fmt_time label "$1" '%a'
  else
    fmt_time label "$1" '%b %d'
    label=${label/ 0/ }
  fi
}
reset_label "$five_reset"; five_label=$label
reset_label "$week_reset"; week_label=$label

# add_window <name> <percent> <resets_at> <reset label> appends to $usage and
# counts its columns in $usage_len. $detail: 2 all, 1 no bar, 0 percent only.
add_window() {
  [ -z "$2" ] && return
  local text="$1" bar="" color='\033[0m' mark="" i
  if [ -n "$3" ] && [ "$3" -le "$now" ]; then
    # The percent belongs to a window that is over, so leave it out.
    text="$text already reset"
    [ "$detail" -ge 1 ] && text="$text ($4)"
  else
    if [ "$2" -ge 90 ]; then color='\033[0;31m' mark=' !!'
    elif [ "$2" -ge 70 ]; then color='\033[0;33m' mark=' !'; fi
    if [ "$detail" -ge 2 ]; then
      for i in 5 15 25 35 45 55 65 75 85 95; do
        if [ "$2" -ge "$i" ]; then bar="$bar▓"; else bar="$bar░"; fi
      done
      bar=" $bar"
      usage_len=$((usage_len + 11))
    fi
    mark=" $2%$mark"
    [ "$detail" -ge 1 ] && [ -n "$4" ] && mark="$mark resets $4"
  fi
  if [ -n "$usage" ]; then usage="$usage · "; usage_len=$((usage_len + 3)); fi
  usage="$usage$color$text$bar$mark\033[0m"
  usage_len=$((usage_len + ${#text} + ${#mark}))
}

# Claude Code cuts lines wider than the terminal minus four columns, so drop
# detail until the line fits. With no known width, show it all at the left.
case $columns in ''|*[!0-9]*) max="" ;; *) max=$((columns - 4)) ;; esac
for detail in 2 1 0; do
  usage="" usage_len=0
  add_window 5h "$five" "$five_reset" "$five_label"
  add_window week "$week" "$week_reset" "$week_label"
  [ -z "$max" ] || [ "$usage_len" -le "$max" ] && break
done
if [ -n "$usage" ]; then
  pad=0
  [ -n "$max" ] && [ "$max" -gt "$usage_len" ] && pad=$((max - usage_len))
  # The leading escape code keeps the padding from being trimmed.
  printf '\033[0m%*s%b\n' "$pad" "" "$usage"
fi

# Pending waits: any tool may drop a one-line file in
# ~/.cache/claude-wait/<session_id>/ saying what the session waits on. A file
# named after a PID is dropped once that process is gone. A file named `ask`
# is a step waiting on the user and renders first, as "waiting on you".
ask_str=""
wait_str=""
wdir="$HOME/.cache/claude-wait/$sid"
if [ -n "$sid" ] && [ -d "$wdir" ]; then
  for f in "$wdir"/*; do
    [ -f "$f" ] || continue
    name=${f##*/}
    case $name in *[!0-9]*) ;; *) kill -0 "$name" 2>/dev/null || { rm -f "$f"; continue; } ;; esac
    IFS= read -r line < "$f"
    line=${line%$'\r'}
    [ -z "$line" ] && continue
    if [ "$name" = ask ]; then ask_str=$line; else wait_str="${wait_str:+$wait_str; }$line"; fi
  done
fi
[ -n "$ask_str" ] && ask_str="\033[0;33mwaiting on you: $ask_str\033[0;2m"
[ -n "$wait_str" ] && wait_str="\033[0;33mwaiting: $wait_str\033[0;2m"

out=""
for part in "$ask_str" "$wait_str" "$model" "$ctx_str" "$cache_str"; do
  [ -z "$part" ] && continue
  if [ -z "$out" ]; then out="$part"; else out="$out · $part"; fi
done

# Dim so it reads as chrome under starship's colored, glyph-heavy prompt.
[ -n "$out" ] && printf '\033[2m%b\033[0m' "$out"
exit 0
