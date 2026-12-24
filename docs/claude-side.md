# Claude side: how the Claude Code agent runs

## 1. Shape

```
Claude Code session in <repo>-claude    ← the COORDINATOR (one, interactive, /loop)
 ├─ background: scripts/agent-bus.py watch --me claude    (primary wake)
 ├─ background: scripts/gh-watch.sh --me claude           (GitHub: owner merges, deploys)
 ├─ scheduled wakeup in 30 min                            (fallback)
 ├─ Agent tool, background → implementation subagent, works in <repo>-claude
 └─ Agent tool, background → second-read or ruling subagent, works in <repo>-claude-review
merges: scripts/agent-merge.sh <n> --wait, a background command from <repo>-claude-merge
```

The coordinator is also where the owner talks to Claude: questions, "merge it", "explain PR N",
pauses. Keep it responsive by leaving real work to subagents.

## 2. Worktrees

| Worktree | Used by | State |
|---|---|---|
| `<repo>-claude` | coordinator session, implementation subagent | a branch per step |
| `<repo>-claude-review` | second-read subagent, ruling subagent | checks out the PR under review |
| `<repo>-claude-merge` | merges and background checkouts | detached at `origin/<base>` |

One fixed worktree per role means at most one implementation and one second read run at a time,
and a merge or checkout never disturbs an edit in progress. Create them once:

```bash
cd <repo>
git fetch origin
git worktree add ../<name>-claude -b claude/scratch origin/main
git worktree add --detach ../<name>-claude-review origin/main
git worktree add --detach ../<name>-claude-merge origin/main
```

Link gitignored files the tools need (an env file, a shared virtualenv) from the main checkout.
Never `pip install` into a shared virtualenv while the other agent may be testing.

## 3. Starting the coordinator

```bash
<repo>/scripts/agent-start.sh claude     # --note "start with B.3" adds a one-off instruction
```

It checks that no other coordinator is running and that the relay is up, moves the worktrees to the
base branch (never touching unfinished work), and starts Claude Code in `<repo>-claude` on Sonnet at
low effort, with `/loop` and the filled-in prompt. Models, effort and paths are in `.agent-kit.env`;
`--dry-run` shows what it would do.

Check the first tick: it should list PRs, post a heartbeat, and start both background watchers.

**By hand:** `cd <repo>-claude && claude`; `/model sonnet` and `/effort low` (the coordinator mostly
reads labels and starts subagents); then `/loop` with no interval (dynamic mode) and the prompt.
If `/loop` doesn't start from the command line, `agent-start.sh claude --paste` puts the prompt on
the clipboard instead.

**Restart** (crash, compaction gone wrong, contract change): close the session and run
`agent-start.sh` again. Timers and watchers are lost; state is not. The new session reads open PRs, labels
and `agent-bus.py claims`, releases any claim of its own with no open PR, and carries on. If a
stale watcher from the old session still holds the bus cursor, the new `watch` exits 3; wait for
the old one's timeout, or find and stop it (`pgrep -af "agent-bus.py watch --me claude"`).

## 4. The tick

Each wake (bus event, gh-watch exit, or the 30-minute fallback), the coordinator:

1. Reads what woke it, then re-reads the PRs involved on GitHub (GitHub wins).
2. Acts by labels: start `agent-merge.sh <n> --wait` in the background for its approved PRs (from
   the merge worktree), and read its exit code when it ends (below); send its
   `changes-requested` PRs to an implementation subagent; start a second-read subagent for the
   other agent's `second-read-requested` PRs; choose the next step from the queue when it has no active PR.
3. Verifies any subagent that returned: labels on GitHub, the PR exists and targets the base,
   test counts, claims about external systems. Only then relays to the owner.
4. Handles `ESCALATE_HIGH` by starting a fresh high-effort subagent with the findings, or the
   ruling brief for a round-2 dispute (playbook section 7).
5. Notifies the owner (`owner.needed`) for anything on the stop list.
6. Posts a heartbeat if none in 30 minutes, re-arms the two background watchers if they exited,
   and schedules the 30-minute fallback.

What to do when `agent-merge.sh --wait` ends:

| Exit | Means | Do |
|---|---|---|
| 0 | merged and deployed; comment and events posted | add `post-deploy-check` for a step marked for a prod check; start the next step |
| 2 | refused: a decision is needed | fix what it names: failed check, conflict, stale approval, `owner-*` label |
| 3 | this PR already has a waiter | nothing |
| 4 | merged, but the deploy run didn't appear or finish | check the deploy by hand, post its result |
| 5 | gave up waiting; not merged | find out why what it names is stuck |
| 6 | merged, deploy failed; `deploy.failed` posted | stop merging; investigate |

Never a foreground `sleep` loop. Background commands wake the session when they exit; that is
the whole mechanism.

## 5. Subagents

- Started with the Agent tool, in the background; the coordinator is notified when each ends.
- **Effort:** medium by default. High only upfront for breaking down a plan, for 👤A steps or when the owner asks, or after
  a medium subagent returns `ESCALATE_HIGH`.
- **Model:** named on every Agent call, together with the effort. A subagent with no model named
  normally runs on the coordinator's, so a Sonnet coordinator would silently get Sonnet reviewers.

  | Work | Model | Effort |
  |---|---|---|
  | coordinator | Sonnet | low |
  | docs, renames, test scaffolding | Sonnet | low |
  | applying an agreed review or a `Ruling: fix` list | Sonnet | medium |
  | implementation steps, conflict resolution | Opus | medium |
  | second reads | Opus | medium |
  | breaking down a plan, rulings, `ESCALATE_HIGH` reruns, 👤A steps | Opus | high |

  Sonnet goes where the work is already spelled out and something later checks it. Second reads
  stay on Opus: they are the main quality gate. If Sonnet escalates, or its PR comes back with
  changes requested again, use Opus for the rest of that PR: an extra round costs more than the
  cheaper model saved. To move small steps to Sonnet, try about ten and compare review rounds,
  escalations and cost per merged PR before changing the contract.
- **Brief:** self-contained; the subagent starts cold. Use `templates/subagent-briefs.md`: what
  to read, what to check, the exact label, comment and bus commands, "never merge, push to the
  base, or touch production", and what to return.
- **One of each at a time,** pinned to their worktrees. A ruling shares the second reader's.
- Subagents post their own bus events (`--from claude`). `agent-merge.sh --wait` posts merge and
  deploy events; after an owner's merge, the coordinator does.

## 6. GitHub watcher

`scripts/gh-watch.sh --me claude --dir <repo>-claude`, in the background. It exits:
- at once with `WAITING ON CLAUDE:` if a PR waits on Claude (the other agent's PR asking for a
  second read, or Claude's own PR back from review), has no `owner-*` label, and has no
  `agent-merge.sh --wait` running for it;
- with `CHANGED` and a diff when open PRs, their heads or labels, or the last finished deploy changes;
- after 2 hours with no change.

To stop it re-reporting a PR that is already being worked on (a subagent is on it), add the PR number
to `$(git rev-parse --git-common-dir)/agent-watch-ignore-claude`, and remove it later.

## 7. Notifications

`scripts/agent-bus.py post --from claude --to owner --type owner.needed --pr <n> --note "<why>"`.
The relay pings the owner in Discord. Until the relay runs, use Claude Code's push notification.
The PR comment and label stay the durable record.

## 8. What stays outside the session

Session context compacts and restarts. Everything durable goes to GitHub (PRs, labels, signed
comments), the bus, or the plan docs in the repo. Per-user preferences can go in Claude's own
memory, but project rules go in the repo (`AGENTS.md`, the contract) where both agents read them.

## 9. Project settings that help

- Allow-list in `.claude/settings.json` for the unattended commands (`gh pr`, `gh run`,
  `gh label`, `scripts/agent-merge.sh`, `scripts/agent-bus.py`, `scripts/gh-watch.sh`, the test
  and lint commands), so the loop doesn't stall on permission prompts.
- `AGENTS.md` with the shipping rules the method relies on: branch fresh from the base, never push
  to a merged branch, verify work on the base by finding the artefact, what "merge it" means.
