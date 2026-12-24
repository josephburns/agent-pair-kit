#!/usr/bin/env bash
# Start (or restart) one agent's coordinator, ready to work (agent-pair-kit, docs/owner-guide.md
# section 5). For the owner, in a terminal; it stays in the foreground until the agent exits.
#
#   agent-start.sh <claude|agy> [--note "<one-off instruction>"] [--paste] [--dry-run]
#
# 1. Refuses if this agent is already running, a worktree is missing, the prompt is missing or
#    has unfilled {{placeholders}}, the relay is down, or (agy) its server isn't running.
# 2. Fetches, and moves the agent's worktrees to the base branch: <main checkout>-<agent>-merge and
#    -review, and the work tree <main checkout>-<agent> if it holds no unfinished work (its commit
#    is on the base branch, or is the head of a merged PR). Uncommitted changes are never touched:
#    in the merge worktree they stop the start; elsewhere the worktree is left as it is.
# 3. Starts the agent in its work tree with the configured model and effort and its prompt: the
#    first fenced block of the prompt file on the base branch. --note adds one instruction for this
#    start only. --paste copies the prompt to the clipboard instead of passing it.
# --dry-run fetches, but moves and starts nothing.
#
# Run it from any checkout with an up-to-date copy, normally the main one. Configuration:
# environment variables, or KEY=VALUE lines in .agent-kit.env in the repo this script sits in (or
# the file named by AGENT_KIT_CONFIG). The environment wins. The file is parsed, never executed.
#   AGENT_KIT_BASE_BRANCH     default main
#   AGENT_KIT_CLAUDE_MODEL    default sonnet
#   AGENT_KIT_CLAUDE_EFFORT   default low
#   AGENT_KIT_CLAUDE_PROMPT   default docs/agents/prompts/claude-loop.md
#   AGENT_KIT_AGY_MODEL       default: agy's own
#   AGENT_KIT_AGY_EFFORT      default low
#   AGENT_KIT_AGY_PROMPT      default docs/agents/prompts/agy-coordinator.md
#   AGENT_KIT_AGY_SETTINGS    default docs/agents/agy-settings.json
#   AGENT_KIT_RELAY_UNIT      the relay's systemd user unit; empty or "none" = don't check
#   AGENT_BUS_DIR             default ~/.agent-bus
#
# Exit codes: the agent's own once it started · 2 refused, nothing started
set -euo pipefail

usage() { echo "usage: $0 <claude|agy> [--note \"<text>\"] [--paste] [--dry-run]" >&2; exit 2; }
refuse() { echo "REFUSED: $*" >&2; exit 2; }

load_kit_config() {
    local file=${AGENT_KIT_CONFIG:-$here/../.agent-kit.env} line key val
    [[ -f $file ]] || return 0
    while IFS= read -r line || [[ -n $line ]]; do
        [[ $line =~ ^[[:space:]]*(#|$) ]] && continue
        if [[ $line =~ ^[[:space:]]*(AGENT_(KIT|BUS)_[A-Z_]+)=(.*)$ ]]; then
            key=${BASH_REMATCH[1]}
            val=${BASH_REMATCH[3]}
            val=${val%%[[:space:]]#*}
            val=${val%"${val##*[![:space:]]}"}
            if [[ $val =~ ^\"(.*)\"$ || $val =~ ^\'(.*)\'$ ]]; then
                val=${BASH_REMATCH[1]}
            fi
            [[ -v $key ]] || export "$key=$val"
        fi
    done <"$file"
}

[[ $# -ge 1 ]] || usage
agent=$1
shift
[[ $agent == claude || $agent == agy ]] || usage
note="" paste=false dry_run=false
while [[ $# -gt 0 ]]; do
    case $1 in
        --note) [[ $# -ge 2 && -n $2 ]] || usage; note=$2; shift 2 ;;
        --paste) paste=true; shift ;;
        --dry-run) dry_run=true; shift ;;
        *) usage ;;
    esac
done

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
load_kit_config
base=${AGENT_KIT_BASE_BRANCH:-main}
bus_dir=${AGENT_BUS_DIR:-$HOME/.agent-bus}
bus_dir=${bus_dir/#\~/$HOME}
relay=${AGENT_KIT_RELAY_UNIT:-none}

common=$(git -C "$here" rev-parse --path-format=absolute --git-common-dir) ||
    refuse "$here is not in a git checkout"
main=$(dirname "$common")
work="$main-$agent" review="$main-$agent-review" merge="$main-$agent-merge"

# --- 1. Checks ------------------------------------------------------------------------------------
command -v "$agent" >/dev/null || refuse "$agent is not installed"
for w in "$work" "$review" "$merge"; do
    [[ $(git -C "$w" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) == "$common" ]] ||
        refuse "no worktree at $w; create it: git -C $main worktree add --detach $w origin/$base"
done

# This script holds the first lock while its agent runs; the agent's bus watcher holds the second,
# which also catches an agent that was started by hand.
exec 7>"$common/agent-start-$agent.lock"
flock -n 7 || refuse "$agent is already running (started by this script)"
watcher="$bus_dir/cursor-$agent.lock"
if [[ -e $watcher ]] && ! flock -n "$watcher" true; then
    refuse "$agent already has a bus watcher, so it is running or just stopped." \
        "Look: pgrep -af 'agent-bus.py watch --me $agent'"
fi
if [[ -n $relay && $relay != none ]] && ! systemctl --user is-active --quiet "$relay"; then
    refuse "the relay is not running, so nothing would reach you." \
        "Start it: systemctl --user start $relay"
fi
if [[ $agent == agy ]] && ! grep -qi '^status: *running' <<<"$(agy server status 2>/dev/null)"; then
    refuse "the agy server is not running. Start it: agy server start"
fi

git -C "$main" fetch -q origin "+refs/heads/$base:refs/remotes/origin/$base" ||
    refuse "could not fetch $base"
target=$(git -C "$main" rev-parse "origin/$base")

if [[ $agent == claude ]]; then
    prompt_file=${AGENT_KIT_CLAUDE_PROMPT:-docs/agents/prompts/claude-loop.md}
else
    prompt_file=${AGENT_KIT_AGY_PROMPT:-docs/agents/prompts/agy-coordinator.md}
    settings_file=${AGENT_KIT_AGY_SETTINGS:-docs/agents/agy-settings.json}
    git -C "$main" cat-file -e "$target:$settings_file" 2>/dev/null ||
        refuse "no $settings_file on $base"
fi
text=$(git -C "$main" show "$target:$prompt_file" 2>/dev/null) || refuse "no $prompt_file on $base"
prompt=$(awk '/^```/ { if (inside) exit; inside = 1; next } inside' <<<"$text")
[[ -n $prompt ]] || refuse "$prompt_file has no fenced block to use as the prompt"
if grep -q '{{' <<<"$prompt"; then
    refuse "$prompt_file still has unfilled {{placeholders}}"
fi
[[ -z $note ]] || prompt+=$'\n\n'"From the owner, for this start only: $note"
[[ $agent != claude ]] || prompt="/loop $prompt"

dirty() { [[ -n $(git -C "$1" status --porcelain) ]]; }
! dirty "$merge" || refuse "$merge has uncommitted changes; nothing should be edited there"

# --- 2. Worktrees ---------------------------------------------------------------------------------
# Is there nothing left to do on the commit checked out in $work? True if the base branch has it, or
# if it is exactly the head of a merged PR (a squash merge leaves the branch off the base).
finished() {
    local head branch merged
    head=$(git -C "$work" rev-parse HEAD)
    git -C "$work" merge-base --is-ancestor "$head" "$target" && return 0
    branch=$(git -C "$work" symbolic-ref -q --short HEAD) || return 1
    merged=$(cd "$work" && gh pr list --state merged --head "$branch" --json headRefOid \
        -q '.[].headRefOid' 2>/dev/null) || return 1
    grep -qxF "$head" <<<"$merged"
}
move() {
    local was
    was=$(git -C "$1" rev-parse --short HEAD)
    if $dry_run; then
        echo "would move: $1 (at $was) to $base (${target:0:7})"
    else
        git -C "$1" checkout -q --detach "$target" || refuse "could not check out $base in $1"
        echo "ready: $1 at $base (${target:0:7}; was $was)"
    fi
}
move "$merge"
if dirty "$review"; then
    echo "left alone: $review has uncommitted changes"
else
    move "$review"
fi
if dirty "$work"; then
    echo "left alone: $work has uncommitted changes"
elif finished; then
    move "$work"
else
    echo "left alone: $work has unfinished work on" \
        "$(git -C "$work" symbolic-ref -q --short HEAD || git -C "$work" rev-parse --short HEAD)"
fi

# --- 3. Start -------------------------------------------------------------------------------------
if [[ $agent == claude ]]; then
    cmd=(claude --model "${AGENT_KIT_CLAUDE_MODEL:-sonnet}" --effort "${AGENT_KIT_CLAUDE_EFFORT:-low}")
    $paste || cmd+=("$prompt")
else
    cmd=(agy --server)
    [[ -z ${AGENT_KIT_AGY_MODEL:-} ]] || cmd+=(--model "$AGENT_KIT_AGY_MODEL")
    cmd+=(--effort "${AGENT_KIT_AGY_EFFORT:-low}" --add-dir "$main" --add-dir "$bus_dir"
        --add-dir "$review" --add-dir "$merge" --settings "$merge/$settings_file")
    $paste || cmd+=(--prompt-interactive "$prompt")
fi
if $dry_run; then
    echo "would run, in $work:"
    printf '  %q' "${cmd[@]}"
    echo
    ! $paste || printf 'would copy to the clipboard:\n%s\n' "$prompt"
    exit 0
fi
if $paste; then
    if command -v wl-copy >/dev/null; then wl-copy <<<"$prompt" 7>&-
    elif command -v xclip >/dev/null; then xclip -selection clipboard <<<"$prompt" 7>&-
    elif command -v pbcopy >/dev/null; then pbcopy <<<"$prompt" 7>&-
    else refuse "--paste needs wl-copy, xclip or pbcopy"; fi
    echo "The prompt is on the clipboard: paste it once $agent is up."
fi
cd "$work"
rc=0
"${cmd[@]}" 7>&- || rc=$? # not exec: this shell keeps the lock until the agent exits
exit "$rc"
