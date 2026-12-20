#!/usr/bin/env bash
# Create or update the agent-pair label set on a GitHub repo (agent-pair-kit, docs/playbook.md
# "Labels"). Idempotent: `gh label create --force` updates a label that already exists.
#
#   github-labels.sh [--repo owner/name] [--agents claude,agy] [--apply]
#
# Dry run by default: prints the gh commands. --apply runs them.
set -euo pipefail

repo="" agents=${AGENT_BUS_AGENTS:-claude,agy} apply=false
while [[ $# -gt 0 ]]; do
    case $1 in
        --repo) repo=${2:?}; shift 2 ;;
        --agents) agents=${2:?}; shift 2 ;;
        --apply) apply=true; shift ;;
        *) echo "usage: $0 [--repo owner/name] [--agents a,b] [--apply]" >&2; exit 2 ;;
    esac
done

repo_args=()
[[ -n $repo ]] && repo_args=(-R "$repo")

label() {  # name colour description
    local cmd=(gh label create "$1" --color "$2" --description "$3" --force "${repo_args[@]}")
    if $apply; then
        "${cmd[@]}" >/dev/null && echo "ok: $1"
    else
        printf '%q ' "${cmd[@]}"
        echo
    fi
}

IFS=, read -ra names <<<"$agents"
colours=(5319e7 0e8a16 1d76db b60205 fbca04 006b75)
i=0
for a in "${names[@]}"; do
    a=${a// /}
    [[ $a =~ ^[a-z][a-z0-9_-]{0,31}$ ]] || { echo "bad agent name: $a" >&2; exit 2; }
    label "author:$a" "${colours[i % ${#colours[@]}]}" "Opened by the $a agent"
    i=$((i + 1))
done
label second-read-requested fbca04 "Waiting for the other agent's second read"
label changes-requested d93f0b "Second reader asked for changes; the author is on it"
label second-read-approved 0e8a16 "Second read approved; the author may merge if nothing else blocks"
label owner-review b60205 "Waiting for the owner's review"
label owner-merge b60205 "Only the owner merges this (or says \"merge it\")"
label post-deploy-check c5def5 "Merged; the second reader re-runs the reproduction against production"

$apply || echo "(dry run: add --apply to create these labels)"
