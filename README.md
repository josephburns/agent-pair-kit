# agent-pair-kit

A method and a small toolkit for running two coding agents on one repo at the same time, each
reviewing the other's PRs, with an owner who decides the risky parts and is pinged on their
phone only when it is their turn.

It was built with Claude Code and Antigravity (agy, on Gemini) as the two agents, but nothing in
the scripts depends on which agents they are: agent names are configuration.

## When to use it

- You have a steady flow of outcomes to build, or one large one (a migration, review findings, a
  backlog).
- Every change goes through a GitHub PR with CI, and ideally merging deploys.
- You want the agents to run unattended between your check-ins, without you passing messages.

Not for exploratory work with no clear outcome, or a repo without tests.

## The picture

```
                      ┌──────────────────────── Owner ─────────────────────────┐
                      │ phone/desktop: Discord channel ("Only @mentions")      │
                      │ GitHub: owner-review / owner-merge PRs, "merge it"     │
                      │ terminals: each agent's coordinator session            │
                      └───────▲───────────────────────────┬────────────────────┘
                              │ webhook (one-way)         │ talks to / restarts
                      ┌───────┴────────┐                  │
                      │ relay          │ systemd user unit; reads the bus,
                      │ agent-bus.py   │ posts work events, pings on owner.needed
                      │ relay          │ and deploy.failed, alerts on silence or no progress
                      └───────▲────────┘
                              │ tails
          ┌───────────────────┴───────────────────┐
          │ agent bus: ~/.agent-bus/<project>/    │  append-only JSON Lines, local only
          │ events.jsonl  (a doorbell, not state) │
          └──────▲──────────────────────────▲─────┘
         post/watch                     post/watch
   ┌─────────────┴─────────────┐  ┌─────────┴─────────────────┐
   │ Claude coordinator        │  │ agy coordinator           │
   │ /loop in <repo>-claude    │  │ agy --server in <repo>-agy│
   │ lanes, labels, merges     │  │ lanes, labels, merges     │
   └──────┬──────────────┬─────┘  └──────┬──────────────┬─────┘
          │ starts       │ gh-watch      │ starts       │ gh-watch
   ┌──────▼──────┐ ┌─────▼──────┐ ┌──────▼──────┐       │
   │ implement   │ │ second     │ │ implement / │       │
   │ subagent    │ │ read       │ │ second read │       │
   │ (medium)    │ │ subagent   │ │ subagents   │       │
   └──────┬──────┘ └─────┬──────┘ └──────┬──────┘       │
          ▼              ▼               ▼              ▼
   ┌────────────────────────────────────────────────────────────┐
   │ GitHub: PRs + labels (the state machine) + signed comments │  ← the record
   └───────────────────────────┬────────────────────────────────┘
                               │ agent-merge.sh (lock, gates) → squash merge
                               ▼
                       CI → deploy workflow → production
```

In ten minutes:
- **GitHub is the record.** Labels on PRs are the state machine (`second-read-requested`,
  `changes-requested`, `second-read-approved`, `owner-review`, `owner-merge`,
  `post-deploy-check`, `author:<agent>`). Either agent can restart and carry on from them.
- **The owner plans outcomes; the agents plan the work.** An approved plan goes in a queue. An agent
  breaks it into steps, the other reviews that, and the owner approves one screen (`docs/planning.md`).
- **One open PR per file.** Each step lists its files and what it needs first; an agent claims the
  first step that is ready and free.
- **Each agent second-reads the other's PRs.** Two review rounds, then a
  fresh high-effort agent rules on technical disputes; the owner decides the rest.
- **Merges go through one script** (`agent-merge.sh`) that refuses unless this exact
  commit was approved, green, no `owner-*` label, and no deploy running. One merge per deploy
  window. With `--wait` it does the waiting, so the coordinator doesn't.
- **The bus is a doorbell.** Agents announce each GitHub action on a local file both watch, so
  the other wakes in seconds. A relay copies it to Discord for the owner.
- **The owner is in the loop by label and by tier:** 🔑 gates (secrets, infra applies,
  production writes) are always the owner's hands; 👤A steps are live sittings; 👤B steps are
  async reviews; `owner-merge` for anything that moves money or acts on third parties.
- **Coordinators stay cheap** (low effort); real work goes to fresh subagents at medium effort,
  escalated to high only on a named list of reasons.

## What's in the kit

| Path | What |
|---|---|
| `docs/planning.md` | for the person planning: outcome in, one screen to approve, result out |
| `docs/playbook.md` | the method: roles, planning artifacts, per-step workflow, labels, merge gate, deploys, effort tiers, stop list, owner tiers, lessons learned |
| `docs/contract-template.md` | the fill-in contract a project copies into its plans |
| `docs/owner-guide.md` | for the owner: Discord, labels, merging, pausing, restarting, setup |
| `docs/claude-side.md`, `docs/agy-side.md` | how each agent runs, launch and restart |
| `docs/agent-bus.md` | bus design, event types, configuration, relay |
| `bin/agent-bus.py` | the bus: `post`, `watch`, `tail`, `claims`, `relay` (stdlib Python 3.11+) |
| `bin/agent-merge.sh` | the merge gate (needs `gh`, `jq`, `flock`) |
| `bin/agent-start.sh` | starts one coordinator: checks, worktrees, model, prompt (needs `flock`; `gh` to spot merged branches) |
| `bin/gh-watch.sh` | the GitHub backstop watcher for a coordinator (needs `gh`, `jq`) |
| `templates/kit.env.example` | `.agent-kit.env`: per-project settings, no secrets |
| `templates/systemd/agent-bus-relay.service` | relay user unit (rendered per project) |
| `templates/agy-settings.json` | agy permission file: allow / deny / ask |
| `templates/claude-loop-prompt.md` | Claude coordinator `/loop` prompt |
| `templates/agy-coordinator-prompt.md` | agy coordinator first prompt |
| `templates/subagent-briefs.md` | break down and close a plan, implement step X, second read of PR N, apply a review, resolve a conflict, rule on a dispute |
| `templates/plan.md`, `steps.md`, `queue.md` | the owner's outcome plan, the agents' steps file, the work queue |
| `templates/github-labels.sh` | creates the label set (idempotent, dry run by default) |
| `install.sh` | installs scripts, config, labels and relay unit into a repo (dry run by default) |
| `tests/` | pytest suites for the four scripts and the installer |

## Quickstart for a new project

1. **Contract.** Copy `docs/contract-template.md` to `docs/agents/contract.md` and `templates/queue.md`
   to `docs/agents/queue.md`. Fill in hot files, what needs the owner, and what only one agent can do.
   Get the owner to agree it (`owner-review` on its PR).
2. **Install the kit** (look first, then apply):
   ```bash
   ./install.sh --target ~/code/<project> --project <project>
   ./install.sh --target ~/code/<project> --project <project> --apply
   ```
   Fill in the two prompt templates as `docs/agents/prompts/claude-loop.md` and `agy-coordinator.md`,
   and copy `templates/agy-settings.json` to `docs/agents/`. Commit them, `scripts/agent-*`,
   `scripts/gh-watch.sh` and `.agent-kit.env` in a PR. Check
   `AGENT_KIT_DEPLOY_WORKFLOW` and `AGENT_KIT_BASE_BRANCH` in `.agent-kit.env`.
3. **Owner: Discord and relay** (`docs/owner-guide.md` section 1): webhook, config file 0600,
   `systemctl --user enable --now agent-bus-relay-<project>`, `loginctl enable-linger`.
4. **Worktrees:** `<project>-claude`, `<project>-claude-review`, `<project>-claude-merge`
   (detached), and the same three for agy. Per-agent test databases/ports if tests share resources.
5. **Start agy** (`docs/agy-side.md`): the daemon, then `scripts/agent-start.sh agy` from the main
   checkout.
6. **Start Claude** (`docs/claude-side.md`): `scripts/agent-start.sh claude`.
7. **Trial run.** Make the kit-install PR the first one through the loop: Claude opens it, agy
   second-reads it, Claude merges it with `agent-merge.sh`. Watch Discord show each step.
8. **First plan.** The owner writes an outcome and queues it (`docs/planning.md`).

## Requirements

Linux with systemd user services (for the relay), Python 3.11+, `gh` (authenticated), `jq`,
`flock` (util-linux), git 2.38+. Optional: `inotifywait` (inotify-tools) for instant wakeups; without
it the bus polls every 2 seconds.

## Running the tests

```bash
python3 -m venv .venv && .venv/bin/pip install pytest
.venv/bin/python -m pytest -q
```

## Worked example (illustrative only)

The method was first used on a pre-launch multi-tenant web app (Django, Celery, React islands)
with one owner, after a full code review produced a long list of findings. The project-specific
choices, as an example. It ran before plans and the queue existed, on one very large plan split into lanes
and waves:

- **Agents:** Claude took TEST, an external-API integration lane, WEB and OPS (it had cloud log
  access); agy took DOCS, the decision ENGINE, ACCOUNT/billing and the AI LISTINGS pipeline. About
  30 PRs each for the launch wave.
- **Hot files:** 18 central Python modules, the settings module, the shared test fixtures,
  the deploy workflow, 8 translation catalogues, and three top-level docs.
- **Owner-only merges:** anything that changes what the app writes to the marketplace (prices,
  offers, ad rates, ending listings) and anything that charges or cancels payments.
- **👤A sittings:** the tenant membership boundary, account deletion with a new OAuth scope,
  token-encryption key rotation, and the closing security passes.
- **Waves:** 0 prerequisites (worktrees, labels, merge script, docs gates, first decision
  sitting); 1 live bugs and test safety nets; 2 launch blockers; 3 post-launch by trigger;
  4 closing passes. Four owner sittings batched the 🔑 items.
- **Effort:** coordinators at low; steps and second reads at medium; agy hit its usage limit
  twice in one day before the tiers were set, which is why `agent.paused` exists.

## Open questions

1. **Bus directory default.** The original lived at `~/code/.agent-bus`. The kit defaults to
   `~/.agent-bus` and the generated `.agent-kit.env` sets `~/.agent-bus/<project>`, so two
   projects never share a bus. Change it if you prefer the bus next to the repos.
2. **Config lookup for the bus.** `agent-bus.py` reads `AGENT_BUS_*` from `.agent-kit.env` one
   directory above itself (it assumes `<repo>/scripts/`). Installed anywhere else, set
   `AGENT_KIT_CONFIG` or the variables directly. Shell scripts read the file at the worktree top.
3. **Label names are fixed.** Only the `owner-` prefix is configurable. Renaming the
   `second-read-*` labels would mean editing `agent-merge.sh`, `gh-watch.sh` and
   `github-labels.sh` together.
4. **One relay unit per project** is rendered from a template, rather than a systemd template
   unit (`agent-bus-relay@.service`). A template unit would need an env file per instance; the
   rendered file was simpler to read. Either works.
5. **More than two agents.** `AGENT_BUS_AGENTS` accepts any number, liveness covers each, and
   `gh-watch.sh` treats every other `author:*` PR as one to second-read. The review rules
   (one second reader) and the playbook assume two. Untested with three.
6. **The owner can't post as `owner`.** v1 events come from agents or the relay only, so an
   owner pause is posted `--from <agent>`. Two-way Discord (owner replies into the bus) needs a
   bot with sender checks; not built.
7. **agy specifics not verified beyond one machine:** whether `deny` beats a broader `allow`
   (`command(git)` vs `command(git push --force)`) in every agy version, whether the
   `--force-with-lease` deny entry matches, and the daemon's unit name (the kit doesn't ship
   one). The settings template is the working file plus `gh-watch.sh` and a few ask entries.
8. **gh-watch ignore file moved** from next to the script to `<git common dir>/agent-watch-
   ignore-<agent>`, so it's per agent, shared across worktrees, and never committed.
9. **Squash-only.** `agent-merge.sh` squash-merges. A repo that disallows squash merges needs an
   edit. It also assumes one deploy workflow per base branch.
10. **The heartbeat fix** (watchers never wake for a heartbeat) from the original's latest change
    is included; the agents should post heartbeats `--to all` as before.
11. **Upgrading a project that already runs the kit.** Rerun `install.sh --force --apply`, bring its
    contract and prompts up to date, then restart the relay and both coordinators. PRs approved
    earlier have no `Approved-head:` line, so they need a fresh second read. Two things to look for:
    signatures must be lower case (`— claude`, not `— Claude`) or the approval isn't counted, and the
    merge lock is `agent-merge.lock` in the git common directory, so update any runbook or script that
    names an older lock.
12. **No CI for the kit itself.** There is no remote yet; tests run locally.

## License

MIT. See [LICENSE](LICENSE).
