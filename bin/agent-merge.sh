#!/usr/bin/env bash
# Merge one PR under the agent-pair contract (agent-pair-kit, docs/playbook.md "Merge gate").
# Every agent merges only through this script.
#
#   agent-merge.sh <pr-number> [--dry-run]
#
# It holds a lock shared by every worktree of this repo, so two agents can't merge into one
# deploy window, and it refuses unless:
#   - the PR is open, not a draft, targets the base branch and has no conflicts;
#   - it carries second-read-approved, and none of second-read-requested, changes-requested or
#     any owner-* label (those wait for a review or for the owner's "merge it");
#   - it has checks, and every one passed or was skipped (an error reading them is a refusal);
#   - no deploy run on the base branch is queued or in progress, and the last one succeeded.
# Then it squash-merges (pinned to the head commit it checked), deletes the remote branch, and
# keeps the lock until the merge's deploy run has appeared.
#
# Configuration: environment variables, or KEY=VALUE lines in .agent-kit.env at the top of the
# worktree (or the file named by AGENT_KIT_CONFIG). The environment wins over the file. The file
# is parsed, never executed.
#   AGENT_KIT_REPO                   owner/name (default: gh repo view)
#   AGENT_KIT_BASE_BRANCH            default main
#   AGENT_KIT_DEPLOY_WORKFLOW        default deploy.yml; empty or "none" = no deploy gating
#   AGENT_KIT_OWNER_LABEL_PREFIX     default owner-
#   AGENT_KIT_DEPLOY_APPEAR_SECONDS  how long to hold the lock for the deploy run (default 180)
#
# Exit codes: 0 merged (or --dry-run: would merge) · 2 refused · 3 another merge holds the lock
#             · 4 merged, but its deploy run did not appear in time (check by hand)
set -euo pipefail

usage() { echo "usage: $0 <pr-number> [--dry-run]" >&2; exit 2; }
refuse() { echo "REFUSED: $*" >&2; exit 2; }

# Read AGENT_KIT_* lines from the kit config without executing it. Variables already set in the
# environment are kept.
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
            val=${val%%[[:space:]]#*}             # a trailing " # comment"
            val=${val%"${val##*[![:space:]]}"}    # trailing spaces
            if [[ $val =~ ^\"(.*)\"$ || $val =~ ^\'(.*)\'$ ]]; then
                val=${BASH_REMATCH[1]}
            fi
            [[ -v $key ]] || export "$key=$val"
        fi
    done <"$file"
}

# Anything but exactly "<n>" or "<n> --dry-run" is refused: a typo such as --dryrun must never
# fall through to a real merge.
[[ ($# -eq 1 || $# -eq 2) && $1 =~ ^[0-9]+$ ]] || usage
pr=$1
dry_run=false
if [[ $# -eq 2 ]]; then
    [[ $2 == "--dry-run" ]] || usage
    dry_run=true
fi

load_kit_config
base_branch=${AGENT_KIT_BASE_BRANCH:-main}
workflow=${AGENT_KIT_DEPLOY_WORKFLOW-deploy.yml}
[[ $workflow == "none" ]] && workflow=""
owner_prefix=${AGENT_KIT_OWNER_LABEL_PREFIX:-owner-}
appear_seconds=${AGENT_KIT_DEPLOY_APPEAR_SECONDS:-180}
repo=${AGENT_KIT_REPO:-$(gh repo view --json nameWithOwner -q .nameWithOwner)}

# The git common dir is shared by every worktree, so the lock is too.
lock="$(git rev-parse --path-format=absolute --git-common-dir)/agent-merge.lock"
exec 9>"$lock"
if ! flock -n 9; then
    echo "BUSY: another merge holds $lock; try again after its deploy run appears" >&2
    exit 3
fi

# --- The PR -----------------------------------------------------------------------------------
pr_json=$(gh pr view "$pr" -R "$repo" \
    --json state,isDraft,baseRefName,headRefName,headRefOid,mergeable,labels,title)
state=$(jq -r .state <<<"$pr_json")
draft=$(jq -r .isDraft <<<"$pr_json")
base=$(jq -r .baseRefName <<<"$pr_json")
head_ref=$(jq -r .headRefName <<<"$pr_json")
head_sha=$(jq -r .headRefOid <<<"$pr_json")
mergeable=$(jq -r .mergeable <<<"$pr_json")
title=$(jq -r .title <<<"$pr_json")
labels=$(jq -r '.labels[].name' <<<"$pr_json")

[[ $state == "OPEN" ]] || refuse "#$pr is $state"
[[ $draft == "false" ]] || refuse "#$pr is a draft"
[[ $base == "$base_branch" ]] || refuse "#$pr targets $base, not $base_branch"
[[ $mergeable == "MERGEABLE" ]] ||
    refuse "#$pr is $mergeable (CONFLICTING: rebase it; UNKNOWN: GitHub is still computing, retry)"

has_label() { grep -qxF "$1" <<<"$labels"; }
has_label second-read-approved || refuse "#$pr has no second-read-approved label"
for blocking in second-read-requested changes-requested; do
    if has_label "$blocking"; then
        refuse "#$pr has $blocking"
    fi
done
owner_label=""
while IFS= read -r l; do
    if [[ -n $l && $l == "$owner_prefix"* ]]; then
        owner_label=$l
        break
    fi
done <<<"$labels"
[[ -z $owner_label ]] || refuse "#$pr has $owner_label"

# Checks on the PR's head commit. Fail closed: an error reading them, or no checks at all (just
# after a push, before Actions registers its jobs), is a refusal; so is any bucket but pass/skip.
# gh pr checks exits 8 when some are pending, which still yields JSON, so read it either way.
checks_rc=0
checks=$(gh pr checks "$pr" -R "$repo" --json name,bucket) || checks_rc=$?
if ! jq -e 'type == "array"' >/dev/null 2>&1 <<<"$checks"; then
    refuse "could not read the checks on #$pr (gh exit $checks_rc)"
fi
[[ $(jq length <<<"$checks") -gt 0 ]] || refuse "#$pr has no checks yet"
pending=$(jq -r '[.[] | select(.bucket == "pending") | .name] | join(", ")' <<<"$checks")
[[ -z $pending ]] || refuse "#$pr has checks still running: $pending"
bad=$(jq -r '[.[] | select(.bucket != "pass" and .bucket != "skipping")
              | "\(.name) (\(.bucket))"] | join(", ")' <<<"$checks")
[[ -z $bad ]] || refuse "#$pr has checks that did not pass: $bad"

# --- Deploys on the base branch ------------------------------------------------------------------
if [[ -n $workflow ]]; then
    runs=$(gh run list -R "$repo" --workflow "$workflow" --branch "$base_branch" --limit 10 \
        --json databaseId,status,conclusion,headSha)
    active=$(jq -r '[.[] | select(.status != "completed")] | length' <<<"$runs")
    [[ $active == "0" ]] ||
        refuse "a deploy run ($workflow) on $base_branch is still queued or in progress"
    last=$(jq -r '[.[] | select(.status == "completed")][0].conclusion // "none"' <<<"$runs")
    [[ $last == "success" ]] ||
        refuse "the last deploy run on $base_branch ended '$last': fix it before merging anything"
fi

if $dry_run; then
    echo "DRY RUN: would merge #$pr ($title) at ${head_sha:0:7}"
    exit 0
fi

# --- Merge ----------------------------------------------------------------------------------------
# -R and no --delete-branch: gh then leaves local git alone (in a worktree it would try to check
# out the base branch, which is checked out elsewhere). --match-head-commit refuses if a push
# landed after the checks above.
gh pr merge "$pr" -R "$repo" --squash --match-head-commit "$head_sha"
merge_sha=$(gh pr view "$pr" -R "$repo" --json mergeCommit -q .mergeCommit.oid)
echo "MERGED: #$pr ($title) as ${merge_sha:0:7}"
gh api -X DELETE "repos/$repo/git/refs/heads/$head_ref" >/dev/null 2>&1 ||
    echo "note: could not delete remote branch $head_ref (already gone?)" >&2

[[ -n $workflow ]] || exit 0

# Hold the lock until the merge's deploy run exists, so the next merge sees it as in progress.
for _ in $(seq 1 $((appear_seconds / 5))); do
    # A failed poll (network blip) is retried, not fatal: the lock must stay held until the run
    # appears or the time runs out.
    run_id=$(gh run list -R "$repo" --workflow "$workflow" --branch "$base_branch" --limit 10 \
        --json databaseId,headSha \
        -q "[.[] | select(.headSha == \"$merge_sha\")][0].databaseId // empty" 2>/dev/null) ||
        run_id=""
    if [[ -n $run_id ]]; then
        echo "DEPLOY RUN: $run_id (gh run watch $run_id -R $repo --exit-status)"
        exit 0
    fi
    sleep 5
done
echo "WARNING: merged, but no deploy run for ${merge_sha:0:7} appeared within ${appear_seconds}s" >&2
exit 4
