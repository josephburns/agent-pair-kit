#!/usr/bin/env bash
# Merge one PR under the agent-pair contract (agent-pair-kit, docs/playbook.md "Merge gate").
# Every agent merges only through this script.
#
#   agent-merge.sh <pr-number> [--dry-run | --wait]
#
# It holds a lock shared by every worktree of this repo, so two agents can't merge into one
# deploy window, and it refuses unless:
#   - the PR is open, not a draft, targets the base branch and has no conflicts;
#   - it carries exactly one author:<agent> label and second-read-approved, and none of
#     second-read-requested, changes-requested or any owner-* label (those wait for a review or
#     for the owner's "merge it");
#   - the newest "Approved-head: <full sha>" line in a review or comment signed by another agent
#     ("... — <agent>" as its last line) names the PR's head commit. The one exception: the head
#     is exactly that commit plus a clean merge of (or rebase onto) the base branch;
#   - it has checks, and every one passed or was skipped (an error reading them is a refusal);
#   - no deploy run on the base branch is queued or in progress, and the last one succeeded.
# Then it squash-merges (pinned to the head commit it checked), deletes the remote branch, and
# keeps the lock until the merge's deploy run has appeared.
#
# --wait is for a coordinator's background command. It waits out what passes by itself (checks
# running or not registered yet, a deploy in progress, another merge, GitHub still computing or
# unreachable) without holding the lock, merges, follows the deploy to its end, and records both:
# one signed PR comment, and pr.merged and deploy.succeeded / deploy.failed on the bus (through
# agent-bus.py next to this script). Anything that needs a decision still exits at once. One
# waiter runs per PR; gh-watch.sh doesn't report a PR that has one.
#
# Configuration: environment variables, or KEY=VALUE lines in .agent-kit.env at the top of the
# worktree (or the file named by AGENT_KIT_CONFIG). The environment wins over the file. The file
# is parsed, never executed.
#   AGENT_KIT_REPO                   owner/name (default: gh repo view)
#   AGENT_KIT_BASE_BRANCH            default main
#   AGENT_KIT_DEPLOY_WORKFLOW        default deploy.yml; empty or "none" = no deploy gating
#   AGENT_KIT_OWNER_LABEL_PREFIX     default owner-
#   AGENT_KIT_DEPLOY_APPEAR_SECONDS  how long to hold the lock for the deploy run (default 180)
#   AGENT_KIT_MERGE_POLL_SECONDS     --wait: seconds between looks (default 30)
#   AGENT_KIT_MERGE_WAIT_MINUTES     --wait: give up on merging after this long (default 60)
#   AGENT_KIT_DEPLOY_WAIT_MINUTES    --wait: give up on the deploy's result after this (default 60)
#
# Exit codes: 0 merged, and with --wait deployed too (--dry-run: would merge) · 2 refused
#             · 3 another merge holds the lock, or this PR already has a waiter
#             · 4 merged, but its deploy run did not appear or finish in time (check by hand)
#             · 5 --wait gave up; not merged · 6 merged, but its deploy failed (--wait only)
set -euo pipefail

usage() { echo "usage: $0 <pr-number> [--dry-run | --wait]" >&2; exit 2; }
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

# Anything but exactly "<n>", "<n> --dry-run" or "<n> --wait" is refused: a typo such as
# --dryrun must never fall through to a real merge.
[[ ($# -eq 1 || $# -eq 2) && $1 =~ ^[0-9]+$ ]] || usage
pr=$1
dry_run=false
wait_mode=false
if [[ $# -eq 2 ]]; then
    case $2 in
        --dry-run) dry_run=true ;;
        --wait) wait_mode=true ;;
        *) usage ;;
    esac
fi

load_kit_config
base_branch=${AGENT_KIT_BASE_BRANCH:-main}
workflow=${AGENT_KIT_DEPLOY_WORKFLOW-deploy.yml}
[[ $workflow == "none" ]] && workflow=""
owner_prefix=${AGENT_KIT_OWNER_LABEL_PREFIX:-owner-}
appear_seconds=${AGENT_KIT_DEPLOY_APPEAR_SECONDS:-180}
poll_seconds=${AGENT_KIT_MERGE_POLL_SECONDS:-30}
merge_wait_minutes=${AGENT_KIT_MERGE_WAIT_MINUTES:-60}
deploy_wait_minutes=${AGENT_KIT_DEPLOY_WAIT_MINUTES:-60}
repo=${AGENT_KIT_REPO:-$(gh repo view --json nameWithOwner -q .nameWithOwner)}

# The git common dir is shared by every worktree, so the locks are too.
common=$(git rev-parse --path-format=absolute --git-common-dir)
lock="$common/agent-merge.lock"
exec 9>"$lock"
if $wait_mode; then
    # One waiter per PR. gh-watch.sh probes this lock for an instant, hence -w and not -n.
    exec 8>"$common/agent-merge-wait-$pr.lock"
    if ! flock -w 2 8; then
        echo "BUSY: #$pr already has an agent-merge.sh --wait running" >&2
        exit 3
    fi
fi

# --- The gate -------------------------------------------------------------------------------------
# check_gate returns 0 when the PR may merge now. It exits (refuse) on anything that needs a
# decision, and returns 1 with the reason in $why on anything that passes by itself. It runs
# inside an `if`, where set -e is off, so every command that can fail is handled here.
why=""
hold() { why=$*; return 1; }
has_label() { grep -qxF "$1" <<<"$labels"; }

# The full SHA in the newest Approved-head line signed by an agent other than the author. Only
# people with a role on the repo count: anyone can comment on a public one.
approved_head() {
    jq -r --arg author "$author" '
        [ ((.reviews // [])[] | {body, at: .submittedAt, role: .authorAssociation}),
          ((.comments // [])[] | {body, at: .createdAt, role: .authorAssociation}) ]
        | map(select(.role == "OWNER" or .role == "MEMBER" or .role == "COLLABORATOR")
            | .lines = ((.body // "") | gsub("\r"; "") | split("\n")
                | map(gsub("^\\s+|\\s+$"; "")) | map(select(. != "")))
            | .signer = ((.lines[-1] // "")
                | capture("(^|\\s)(—|--)\\s*(?<s>[a-z][a-z0-9_-]*)$").s // "")
            | .sha = ([.lines[] | gsub("[*`]"; "")
                | capture("^Approved-head:\\s*(?<s>[0-9a-f]{40})$").s] | last // "")
            | select(.signer != "" and .signer != $author and .sha != ""))
        | sort_by(.at) | last | .sha // ""' <<<"$pr_json"
}

# Is $head_sha exactly the approved commit $1 plus a clean merge of the base branch? Redo that
# merge and compare whole trees: any other edit, or a conflict resolved by hand, differs.
only_updated_from_base() {
    local approved=$1 sha base_tip merged_base expected actual rc=0
    for sha in "$approved" "$head_sha"; do
        git cat-file -e "$sha^{commit}" 2>/dev/null ||
            git fetch -q --no-tags origin "$sha" 2>/dev/null ||
            { hold "could not fetch ${sha:0:7} to compare it with the approved commit"; return 1; }
    done
    git fetch -q --no-tags origin "refs/heads/$base_branch" 2>/dev/null ||
        { hold "could not fetch $base_branch"; return 1; }
    base_tip=$(git rev-parse FETCH_HEAD) || { hold "could not read $base_branch"; return 1; }
    merged_base=$(git merge-base "$head_sha" "$base_tip") ||
        refuse "#$pr shares no history with $base_branch"
    actual=$(git rev-parse "$head_sha^{tree}") || { hold "could not read $head_sha"; return 1; }
    expected=$(git merge-tree --write-tree "$approved" "$merged_base" 2>/dev/null) || rc=$?
    [[ $rc -eq 0 && $expected == "$actual" ]] ||
        refuse "#$pr changed after its approval: ${approved:0:7} was approved, the head is" \
            "${head_sha:0:7}; re-request the second read"
}

check_gate() {
    local state draft base mergeable blocking owner_label l authors approved
    local checks checks_rc pending bad runs active last
    pr_json=$(gh pr view "$pr" -R "$repo" --json \
        state,isDraft,baseRefName,headRefName,headRefOid,mergeable,labels,title,reviews,comments) &&
        jq -e 'type == "object"' >/dev/null 2>&1 <<<"$pr_json" ||
        { hold "could not read #$pr"; return 1; }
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

    case $mergeable in
        MERGEABLE) ;;
        UNKNOWN) hold "#$pr is UNKNOWN (GitHub is still computing whether it merges; retry)"; return 1 ;;
        *) refuse "#$pr is $mergeable: merge origin/$base_branch into its branch (never rebase a" \
            "pushed branch), then re-request the second read" ;;
    esac

    # The approval must be for this commit: the label alone survives a later push.
    authors=$(sed -n 's/^author://p' <<<"$labels")
    [[ $authors =~ ^[a-z][a-z0-9_-]*$ ]] || refuse "#$pr needs exactly one author:<agent> label"
    author=$authors
    approved=$(approved_head) || refuse "could not read the reviews on #$pr"
    [[ -n $approved ]] ||
        refuse "#$pr has no 'Approved-head: <sha>' line signed by an agent other than $author"
    if [[ $approved != "$head_sha" ]]; then
        only_updated_from_base "$approved" || return 1
    fi

    # Checks on the PR's head commit. Fail closed: an error reading them, or no checks at all
    # (just after a push, before Actions registers its jobs), never merges; nor does any bucket
    # but pass/skip. gh pr checks exits 8 when some are pending, which still yields JSON, so read
    # it either way.
    checks_rc=0
    checks=$(gh pr checks "$pr" -R "$repo" --json name,bucket) || checks_rc=$?
    jq -e 'type == "array"' >/dev/null 2>&1 <<<"$checks" ||
        { hold "could not read the checks on #$pr (gh exit $checks_rc)"; return 1; }
    [[ $(jq length <<<"$checks") -gt 0 ]] || { hold "#$pr has no checks yet"; return 1; }
    bad=$(jq -r '[.[] | select(.bucket != "pass" and .bucket != "skipping" and .bucket != "pending")
                  | "\(.name) (\(.bucket))"] | join(", ")' <<<"$checks")
    [[ -z $bad ]] || refuse "#$pr has checks that did not pass: $bad"
    pending=$(jq -r '[.[] | select(.bucket == "pending") | .name] | join(", ")' <<<"$checks")
    [[ -z $pending ]] || { hold "#$pr has checks still running: $pending"; return 1; }

    # Deploys on the base branch.
    [[ -n $workflow ]] || return 0
    runs=$(gh run list -R "$repo" --workflow "$workflow" --branch "$base_branch" --limit 10 \
        --json databaseId,status,conclusion,headSha) &&
        jq -e 'type == "array"' >/dev/null 2>&1 <<<"$runs" ||
        { hold "could not read the deploy runs"; return 1; }
    active=$(jq -r '[.[] | select(.status != "completed")] | length' <<<"$runs")
    [[ $active == "0" ]] ||
        { hold "a deploy run ($workflow) on $base_branch is still queued or in progress"; return 1; }
    last=$(jq -r '[.[] | select(.status == "completed")][0].conclusion // "none"' <<<"$runs")
    [[ $last == "success" ]] ||
        refuse "the last deploy run on $base_branch ended '$last': fix it before merging anything"
}

# Sleep without passing the locks on: a killed script must not leave them held by its sleep.
pause() { sleep "$1" 8>&- 9>&-; }

SECONDS=0
last_why=""
while :; do
    if ! flock -n 9; then
        why="another merge holds $lock; try again after its deploy run appears"
        $wait_mode || { echo "BUSY: $why" >&2; exit 3; }
    elif check_gate; then
        break
    else
        $wait_mode || refuse "$why"
        flock -u 9 # other PRs may merge while this one waits
    fi
    if ((SECONDS >= merge_wait_minutes * 60)); then
        echo "GAVE UP: #$pr not merged after $merge_wait_minutes minutes: $why" >&2
        exit 5
    fi
    [[ $why == "$last_why" ]] || echo "waiting: $why"
    last_why=$why
    pause "$poll_seconds"
done

if $dry_run; then
    echo "DRY RUN: would merge #$pr ($title) at ${head_sha:0:7}"
    exit 0
fi

# --- Merge ----------------------------------------------------------------------------------------
# --wait announces what it did, as the PR's author. A failed announcement never undoes or hides
# the merge: warn and go on. The step comes from the branch name, <lane>/<step>.
announce() { # type, note
    $wait_mode || return 0
    local bus step=()
    bus="$(dirname "${BASH_SOURCE[0]}")/agent-bus.py"
    [[ $head_ref == */* ]] && step=(--step "${head_ref##*/}")
    python3 "$bus" post --from "$author" --to all --type "$1" --pr "$pr" \
        --sha "${merge_sha:0:7}" "${step[@]}" --note "$2" >/dev/null 8>&- 9>&- ||
        echo "WARNING: could not post $1 on the bus; post it by hand" >&2
}
comment() {
    $wait_mode || return 0
    gh pr comment "$pr" -R "$repo" --body "$1 — $author" >/dev/null ||
        echo "WARNING: could not comment on #$pr; post by hand: $1" >&2
}

# -R and no --delete-branch: gh then leaves local git alone (in a worktree it would try to check
# out the base branch, which is checked out elsewhere). --match-head-commit refuses if a push
# landed after the checks above.
gh pr merge "$pr" -R "$repo" --squash --match-head-commit "$head_sha" ||
    refuse "gh could not merge #$pr (a push since the checks?); re-read the PR before retrying"
merge_sha=""
for _ in 1 2 3 4 5; do
    merge_sha=$(gh pr view "$pr" -R "$repo" --json mergeCommit -q .mergeCommit.oid) || merge_sha=""
    [[ -z $merge_sha ]] || break
    pause 2
done
if [[ -z $merge_sha ]]; then
    echo "WARNING: #$pr merged, but its merge commit could not be read; check its deploy by hand" >&2
    exit 4
fi
echo "MERGED: #$pr ($title) as ${merge_sha:0:7}"
announce pr.merged "Merged as ${merge_sha:0:7}."
gh api -X DELETE "repos/$repo/git/refs/heads/$head_ref" >/dev/null 2>&1 ||
    echo "note: could not delete remote branch $head_ref (already gone?)" >&2

if [[ -z $workflow ]]; then
    comment "Merged as ${merge_sha:0:7}."
    exit 0
fi

# Hold the lock until the merge's deploy run exists, so the next merge sees it as in progress.
run_id=""
for _ in $(seq 1 $((appear_seconds / 5))); do
    # A failed poll (network blip) is retried, not fatal: the lock must stay held until the run
    # appears or the time runs out.
    run_id=$(gh run list -R "$repo" --workflow "$workflow" --branch "$base_branch" --limit 10 \
        --json databaseId,headSha \
        -q "[.[] | select(.headSha == \"$merge_sha\")][0].databaseId // empty" 2>/dev/null) ||
        run_id=""
    [[ -z $run_id ]] || break
    pause 5
done
if [[ -z $run_id ]]; then
    echo "WARNING: merged, but no deploy run for ${merge_sha:0:7} appeared within ${appear_seconds}s" >&2
    comment "Merged as ${merge_sha:0:7}; no deploy run appeared within ${appear_seconds}s."
    exit 4
fi
echo "DEPLOY RUN: $run_id (gh run watch $run_id -R $repo --exit-status)"
$wait_mode || exit 0

# --- Follow the deploy (--wait) -------------------------------------------------------------------
flock -u 9 # the run exists, so the gate itself now holds back other merges
SECONDS=0
result=""
while ((SECONDS < deploy_wait_minutes * 60)); do
    result=$(gh run view "$run_id" -R "$repo" --json status,conclusion \
        -q 'select(.status == "completed") | .conclusion' 2>/dev/null) || result=""
    [[ -z $result ]] || break
    pause "$poll_seconds"
done
case $result in
    success)
        echo "DEPLOYED: #$pr as ${merge_sha:0:7}"
        comment "Merged as ${merge_sha:0:7}; deploy run $run_id succeeded."
        announce deploy.succeeded "Deploy run $run_id succeeded."
        ;;
    "")
        echo "WARNING: deploy run $run_id did not finish within $deploy_wait_minutes minutes" >&2
        comment "Merged as ${merge_sha:0:7}; deploy run $run_id still running after $deploy_wait_minutes minutes."
        exit 4
        ;;
    *)
        echo "DEPLOY FAILED: run $run_id for #$pr ended '$result'" >&2
        comment "Merged as ${merge_sha:0:7}; deploy run $run_id ended '$result'."
        announce deploy.failed "Deploy run $run_id ended '$result'. Merging is stopped until it is fixed."
        exit 6
        ;;
esac
