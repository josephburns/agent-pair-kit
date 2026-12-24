#!/usr/bin/env bash
# Install the agent-pair kit into a project repo (agent-pair-kit, README.md "Quickstart").
#
#   install.sh --target <repo dir> [--project <name>] [--repo owner/name]
#              [--agents claude,agy] [--force] [--no-labels] [--no-relay] [--apply]
#
# Dry run by default: prints every action. --apply does them:
#   1. copies bin/agent-bus.py, bin/agent-merge.sh, bin/agent-start.sh, bin/gh-watch.sh into
#      <repo>/scripts/
#      (an existing different file is kept unless --force);
#   2. writes <repo>/.agent-kit.env from templates/kit.env.example if it doesn't exist;
#   3. creates or updates the GitHub labels (templates/github-labels.sh);
#   4. installs ~/.config/systemd/user/agent-bus-relay-<project>.service (not enabled);
#   5. prints what is left for the owner (Discord config, enabling the relay, worktrees).
# It never reads or prints the Discord config: it only checks that the file exists and its mode.
set -euo pipefail

kit=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
target="" project="" repo="" agents="claude,agy" apply=false force=false labels=true relay=true

usage() {
    sed -n '2,15p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2
    exit 2
}
while [[ $# -gt 0 ]]; do
    case $1 in
        --target) target=${2:?}; shift 2 ;;
        --project) project=${2:?}; shift 2 ;;
        --repo) repo=${2:?}; shift 2 ;;
        --agents) agents=${2:?}; shift 2 ;;
        --apply) apply=true; shift ;;
        --force) force=true; shift ;;
        --no-labels) labels=false; shift ;;
        --no-relay) relay=false; shift ;;
        -h | --help) usage ;;
        *) echo "unknown argument: $1" >&2; usage ;;
    esac
done
[[ -n $target ]] || usage
target=$(cd "$target" && pwd) || { echo "no such directory: $target" >&2; exit 2; }
git -C "$target" rev-parse --is-inside-work-tree >/dev/null 2>&1 ||
    { echo "$target is not a git checkout" >&2; exit 2; }
[[ -n $project ]] || project=$(basename "$target")
[[ $project =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || { echo "bad project name: $project" >&2; exit 2; }
IFS=, read -ra agent_list <<<"$agents"
for a in "${agent_list[@]}"; do
    [[ $a =~ ^[a-z][a-z0-9_-]{0,31}$ && $a != owner && $a != relay && $a != all ]] ||
        { echo "bad agent name: $a" >&2; exit 2; }
done
if [[ -z $repo ]] && command -v gh >/dev/null; then
    repo=$(cd "$target" && gh repo view --json nameWithOwner -q .nameWithOwner 2>/dev/null) || repo=""
fi

say() { echo "$*"; }
act() {  # description, then the command
    local what=$1
    shift
    if $apply; then
        "$@"
        say "done: $what"
    else
        say "would: $what"
    fi
}

say "agent-pair kit: $kit"
say "target:  $target   project: $project   repo: ${repo:-unknown}   agents: $agents"
$apply || say "(dry run: nothing changes; add --apply)"
say ""

# --- 1. scripts --------------------------------------------------------------------------------
act "mkdir $target/scripts" mkdir -p "$target/scripts"
for f in agent-bus.py agent-merge.sh agent-start.sh gh-watch.sh; do
    dest="$target/scripts/$f"
    if [[ -e $dest ]] && ! cmp -s "$kit/bin/$f" "$dest"; then
        if $force; then
            act "overwrite scripts/$f (--force)" install -m 0755 "$kit/bin/$f" "$dest"
        else
            say "skip: scripts/$f exists and differs (diff it, or rerun with --force)"
        fi
    elif [[ -e $dest ]]; then
        say "ok: scripts/$f is up to date"
    else
        act "copy scripts/$f" install -m 0755 "$kit/bin/$f" "$dest"
    fi
done

# --- 2. .agent-kit.env ---------------------------------------------------------------------------
render_env() {
    sed -e "s|^AGENT_KIT_REPO=.*|AGENT_KIT_REPO=$repo|" \
        -e "s|^AGENT_BUS_REPO=.*|AGENT_BUS_REPO=$repo|" \
        -e "s|^AGENT_BUS_AGENTS=.*|AGENT_BUS_AGENTS=$agents|" \
        -e "s|myproject|$project|g" \
        "$kit/templates/kit.env.example" >"$target/.agent-kit.env"
}
if [[ -e $target/.agent-kit.env ]]; then
    say "ok: .agent-kit.env exists (left as is)"
else
    act "write .agent-kit.env (bus dir ~/.agent-bus/$project; commit it, it holds no secrets)" \
        render_env
fi

for f in .agent-kit.env scripts/{agent-bus.py,agent-merge.sh,agent-start.sh,gh-watch.sh}; do
    # A tracked file is never reported, whatever .gitignore says.
    if git -C "$target" check-ignore -q "$f"; then
        say "warning: git ignores $f, so it won't be committed; add '!$f' to .gitignore"
    fi
done

# --- 3. labels -----------------------------------------------------------------------------------
if $labels; then
    if [[ -z $repo ]]; then
        say "skip: labels (no repo known; pass --repo owner/name)"
    elif $apply; then
        "$kit/templates/github-labels.sh" --repo "$repo" --agents "$agents" --apply
    else
        say "would: create or update labels on $repo:"
        "$kit/templates/github-labels.sh" --repo "$repo" --agents "$agents" | sed 's/^/    /'
    fi
fi

# --- 4. relay unit -------------------------------------------------------------------------------
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
unit="agent-bus-relay-$project.service"
render_unit() {
    mkdir -p "$unit_dir"
    sed -e "s|{{PROJECT}}|$project|g" -e "s|{{REPO_DIR}}|$target|g" \
        "$kit/templates/systemd/agent-bus-relay.service" >"$unit_dir/$unit"
    if command -v systemctl >/dev/null; then systemctl --user daemon-reload || true; fi
}
if $relay; then
    if [[ -e $unit_dir/$unit ]] && ! $force; then
        say "ok: $unit_dir/$unit exists (rerun with --force to rewrite it)"
    else
        act "install $unit_dir/$unit (runs $target/scripts/agent-bus.py relay; not enabled)" \
            render_unit
    fi
fi

# --- 5. what's left ------------------------------------------------------------------------------
discord="$HOME/.config/agent-bus/$project-discord.json"
if [[ -e $target/.agent-kit.env ]]; then
    line=$(grep -E '^AGENT_BUS_DISCORD=' "$target/.agent-kit.env" | tail -1 || true)
    [[ -n $line ]] && discord=${line#AGENT_BUS_DISCORD=} && discord=${discord/#\~/$HOME}
fi
say ""
say "Left for the owner:"
if [[ -e $discord ]]; then
    mode=$(stat -c %a "$discord" 2>/dev/null || echo "?")
    if [[ $mode == 600 || $mode == 400 ]]; then
        say "  - Discord config: present at $discord (mode $mode)"
    else
        say "  - Discord config: present at $discord but mode $mode; run: chmod 600 $discord"
    fi
else
    say "  - Discord config: create $discord yourself (docs/owner-guide.md section 1)"
fi
say "  - systemctl --user enable --now ${unit%.service}"
say "  - loginctl enable-linger \"\$USER\"   (once per machine)"
say "  - worktrees: git -C $target worktree add ../$(basename "$target")-<agent> ... (docs/claude-side.md)"
say "  - contract: copy $kit/docs/contract-template.md into the repo's plans and fill it in"
say "  - prompts: fill in $kit/templates/*-prompt.md as docs/agents/prompts/claude-loop.md and"
say "    agy-coordinator.md; then start each agent with scripts/agent-start.sh"
say "  - agy settings: copy $kit/templates/agy-settings.json to docs/agents/ and adjust (docs/agy-side.md)"
