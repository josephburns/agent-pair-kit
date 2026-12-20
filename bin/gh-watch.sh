#!/usr/bin/env bash
# GitHub backstop watcher for one agent coordinator (agent-pair-kit, docs/claude-side.md).
# Run it as a background command: its exit is what wakes the coordinator.
#
#   gh-watch.sh --me <agent> [--dir <worktree>]
#
# It exits at once with "WAITING ON <agent>:" if a PR is waiting on this agent:
#   - another agent's PR (author:<other>) carries second-read-requested, or
#   - this agent's PR (author:<me>) carries second-read-approved or changes-requested,
# and no owner-* label is on it. Otherwise it snapshots the open PRs (numbers, heads, labels)
# and the last deploy runs on the base branch, and exits with "CHANGED" and a diff as soon as
# either changes. This catches what the agent bus can't see: owner merges, owner label changes,
# deploy results.
#
# Configuration: environment variables, or KEY=VALUE lines in .agent-kit.env at the top of the
# worktree. The environment wins over the file. The file is parsed, never executed.
#   AGENT_KIT_BASE_BRANCH         default main
#   AGENT_KIT_DEPLOY_WORKFLOW     default deploy.yml; empty or "none" = don't watch deploys
#   AGENT_KIT_OWNER_LABEL_PREFIX  default owner-
#   AGENT_KIT_WATCH_INTERVAL      seconds between polls (default 60)
#   AGENT_KIT_WATCH_TICKS         polls before giving up (default 120, so 2 hours)
#   AGENT_KIT_WATCH_IGNORE        file of PR numbers (one per line) not to report as waiting,
#                                 e.g. an approved PR whose CI is still running. Default:
#                                 <git common dir>/agent-watch-ignore-<agent>, shared by every
#                                 worktree and never committed.
#
# Exit codes: 0 woke (waiting, changed, or no change before the last tick) · 1 could not read
#             GitHub or bad arguments
set -uo pipefail

usage() { echo "usage: $0 --me <agent> [--dir <worktree>]" >&2; exit 1; }

me="" dir=""
while [[ $# -gt 0 ]]; do
    case $1 in
        --me) me=${2:-}; shift 2 ;;
        --dir) dir=${2:-}; shift 2 ;;
        *) usage ;;
    esac
done
[[ $me =~ ^[a-z][a-z0-9_-]{0,31}$ ]] || usage
if [[ -n $dir ]]; then
    cd "$dir" || { echo "watch: no such directory $dir" >&2; exit 1; }
fi

load_kit_config() {
    local file=${AGENT_KIT_CONFIG:-}
    if [[ -z $file ]]; then
        local top
        top=$(git rev-parse --show-toplevel 2>/dev/null) || return 0
        file="$top/.agent-kit.env"
    fi
    [[ -f $file ]] || return 0
    local line key val
    while IFS= read -r line || [[ -n $line ]]; do
        [[ $line =~ ^[[:space:]]*(#|$) ]] && continue
        if [[ $line =~ ^[[:space:]]*(AGENT_KIT_[A-Z_]+)=(.*)$ ]]; then
            key=${BASH_REMATCH[1]}
            val=${BASH_REMATCH[2]}
            val=${val%%[[:space:]]#*}
            val=${val%"${val##*[![:space:]]}"}
            if [[ $val =~ ^\"(.*)\"$ || $val =~ ^\'(.*)\'$ ]]; then
                val=${BASH_REMATCH[1]}
            fi
            [[ -v $key ]] || export "$key=$val"
        fi
    done <"$file"
}

load_kit_config
base_branch=${AGENT_KIT_BASE_BRANCH:-main}
workflow=${AGENT_KIT_DEPLOY_WORKFLOW-deploy.yml}
[[ $workflow == "none" ]] && workflow=""
owner_prefix=${AGENT_KIT_OWNER_LABEL_PREFIX:-owner-}
interval=${AGENT_KIT_WATCH_INTERVAL:-60}
ticks=${AGENT_KIT_WATCH_TICKS:-120}
ignore_file=${AGENT_KIT_WATCH_IGNORE:-}
if [[ -z $ignore_file ]]; then
    common=$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null) || common=""
    [[ -n $common ]] && ignore_file="$common/agent-watch-ignore-$me"
fi

snap() {
    local prs runs=""
    prs=$(gh pr list --state open --json number,labels,headRefOid 2>/dev/null |
        jq -c '[.[] | {n: .number, h: .headRefOid, l: ([.labels[].name] | sort)}] | sort_by(.n)' \
            2>/dev/null) || return 1
    [[ -n $prs ]] || return 1
    if [[ -n $workflow ]]; then
        runs=$(gh run list --workflow "$workflow" --branch "$base_branch" -L 3 \
            --json databaseId,status,conclusion 2>/dev/null | jq -c . 2>/dev/null) || return 1
    fi
    printf '%s\n%s\n' "$prs" "$runs"
}

waiting=$(gh pr list --state open --json number,labels 2>/dev/null | jq -r \
    --arg me "$me" --arg owner "$owner_prefix" '
    .[] | [.labels[].name] as $l
    | select(([$l[] | select(startswith($owner))] | length) == 0)
    | ([$l[] | select(startswith("author:")) | ltrimstr("author:")]) as $authors
    | select(
        (($authors | length) > 0 and ($authors | index($me) | not)
            and ($l | index("second-read-requested")))
        or (($authors | index($me)) and (($l | index("second-read-approved"))
            or ($l | index("changes-requested"))))
      )
    | "#\(.number) [\($l | join(","))]"' 2>/dev/null)

if [[ -n $waiting && -n $ignore_file && -f $ignore_file ]]; then
    while read -r n; do
        [[ $n =~ ^#?([0-9]+)$ ]] && waiting=$(grep -v "^#${BASH_REMATCH[1]} " <<<"$waiting")
    done <"$ignore_file"
fi
if [[ -n $waiting ]]; then
    echo "WAITING ON ${me^^}:"
    echo "$waiting"
    exit 0
fi

base=$(snap) || { echo "watch: could not read GitHub" >&2; exit 1; }
for _ in $(seq 1 "$ticks"); do
    sleep "$interval"
    now=$(snap) || continue
    if [[ $now != "$base" ]]; then
        echo "CHANGED"
        diff <(echo "$base") <(echo "$now")
        exit 0
    fi
done
echo "watch: no change in $((interval * ticks / 60)) minutes"
exit 0
