# Playbook: two coding agents on one repo, under an owner

This is the method. The contract template (`contract-template.md`) turns it into rules for one
project; the side guides (`claude-side.md`, `agy-side.md`) say how each agent runs; the owner
guide (`owner-guide.md`) says what the owner sees and does.

It was worked out over a few hundred PRs on a production web app with one owner and two agents
(Claude Code and Antigravity). Each rule in "Lessons learned" below cost something once.

## 1. When it fits

- A body of work big enough to split: a review's findings, a migration, a backlog. Tens of PRs,
  not three.
- A repo where every change goes through a PR and CI, ideally with a deploy on merge.
- An owner who wants to stay in charge of risky changes but not pass messages between agents.

It does not fit exploratory work with no agreed list of steps, or a repo without tests: the
second read leans on running them.

## 2. Roles

| Role | Who | Does | Never does |
|---|---|---|---|
| **Owner** | the human | decides open questions; reviews and merges `owner-*` PRs; performs 🔑 steps (secrets, infra applies, live third-party config, production writes); joins 👤A sittings | pass messages between agents |
| **Coordinator** (one per agent) | a long-lived agent session | holds lane state; watches the bus and GitHub; sets labels; merges through the merge script; starts subagents; verifies their claims; notifies the owner | write the code itself (beyond trivial label or doc fixes) |
| **Implementation subagent** | a fresh agent per step | implements one step in its own worktree, opens the PR, sets labels, posts bus events | merge, touch production, read secrets |
| **Second-read subagent** | a fresh agent per review | reviews the other agent's PR, runs its tests, posts one signed review, sets labels | merge, push to the PR branch |

Each agent is the other's reviewer. Nothing merges on one agent's word.

## 3. Planning artifacts

Write these into the repo before the agents start (for example `docs/plans/active/`). A plan that
lives only in a session is lost when the session compacts or restarts.

1. **Tracker.** The list of findings or work items, each with an ID, a severity, and the
   **steps** that close it. A step is one PR. Each step names its "Needs" (steps that must be on
   the base branch first). The tracker is the record of what is done.
2. **Contract.** The project's copy of `contract-template.md`: ground rules, lanes, hot files,
   owner tiers, labels, merge gate, stop list, effort tiers. It says *who* and *how*.
3. **Lanes.** A lane owns a set of files (paths or globs) and a list of steps. One agent works one
   lane at a time, so two open PRs never edit the same file. A step that crosses lanes is done by
   the lane that owns most of it; it takes the other lane's file only while that lane has no open
   PR on it. Balance work per agent, not per lane: an agent's lanes run one after another, so its
   total is its critical path.
4. **Hot files.** Files many steps touch (settings, shared fixtures, the deploy workflow, central
   service modules, translation catalogues, top-level docs). Only one open PR at a time may edit
   a hot file, across all lanes. Check `gh pr list` and `agent-bus.py claims` before starting a
   step that touches one; post a `claim` on the bus if the PR isn't open yet.
5. **Waves.** Priorities, not barriers. Wave 0 is prerequisites (worktrees, labels, merge script,
   the bus, the owner's first decisions). Then live bugs and safety nets; then blockers for the
   next milestone; then work by trigger; then closing passes. An agent that finishes its lanes in
   one wave moves on to its next wave.
6. **Owner sittings.** The 🔑 items, batched so one sitting with the owner unblocks several steps.

## 4. Workflow for one step

1. **Branch** fresh in the subagent's worktree: `git fetch origin && git checkout -b
   <lane>/<step> origin/<base>`. Check open PRs and claims for the step's hot files.
2. **Implement.** Code, its test, and the docs it changes, in one PR. Lint and tests pass locally.
   A 👤A step starts with the owner agreeing the approach, and the owner sees the diff before the
   PR opens.
3. **Squash against the merge base** (`git reset --soft $(git merge-base HEAD origin/<base>)`),
   then check `git diff --stat origin/<base>...HEAD` lists only the files you meant.
4. **Open the PR.** The title names the step, with 👤A/👤B when tiered. The body names the
   findings and how it was tested, and ends with the agent's signature. Labels: `author:<agent>`,
   `second-read-requested`, and `owner-review`/`owner-merge` where they apply. Post `pr.opened`
   and `review.requested` on the bus.
5. **Second read** by the other agent: the diff against the tracker step, the tests run, one
   signed review, a label. An approval names the commit that was read (`Approved-head:`, section 8).
6. **Apply the review.** Re-check the PR is still open, push fixes as new commits, reply per
   finding, swap `changes-requested` for `second-read-requested`.
7. **Merge** with `agent-merge.sh <pr> --wait` in the background as soon as the PR is approved. It
   waits for CI and the previous deploy itself. `owner-*` PRs wait for the owner.
8. **Watch the deploy.** `--wait` does it, and posts the result on the PR and the bus. For a
   Critical/High step, add
   `post-deploy-check`; the second reader re-runs the original reproduction against production,
   read-only, then removes the label.
9. **Status.** The step's status goes into the day's status PR.

## 5. Labels: the state machine

GitHub labels are the shared state. Both agents usually act as the same GitHub user, so GitHub
reviews can't approve (every review shows as "commented"); the labels carry the decision.

| Label | Added by | Removed by | Means |
|---|---|---|---|
| `author:<agent>` | author, on opening | never | who wrote it |
| `second-read-requested` | author, on opening and after pushing review fixes | reviewer, when adding either label below | the other agent's turn |
| `changes-requested` | reviewer | author, when pushing fixes | the author's turn |
| `second-read-approved` | reviewer | author, if a later push changes logic (then re-request) | ready to merge if nothing else blocks |
| `owner-review` | author, for 👤A/👤B; the reviewer's side when a dispute is the owner's to settle (section 7) | owner | the owner's turn to read |
| `owner-merge` | author, for 👤A/👤B and money PRs | owner, by merging or saying "merge it" | only the owner merges |
| `post-deploy-check` | author, after merging a Critical/High step once deploy is green | second reader, after the read-only production re-check | verification owed |

Transitions:

```
open ──► second-read-requested ──► changes-requested ──► second-read-requested ──► ...
                     │                                 (max 2 rounds, then one ruling)
                     ▼
            second-read-approved ──(owner-* label?)──► owner merges / "merge it"
                     │ no
                     ▼
            agent-merge.sh --wait ──► deploy ──► (Critical/High) post-deploy-check ──► done
```

- **Update a pushed branch by merging the base into it, never by rebasing.** A rebase needs a
  force-push, which the agents may not do; the squash merge drops the extra commit anyway.
- A clean update (`gh pr update-branch <n>`) keeps `second-read-approved`; the merge script
  proves it was clean. Any conflict resolved by hand re-requests the second read.
- Any `owner-*` label stops every agent merge, whatever else is on the PR.

## 6. One active PR per agent

An agent has at most one PR that is not yet `second-read-approved`. An approved PR that waits
only on the owner does not block the agent's next step, but it keeps its hot files and its
migration slot until it merges. One open migration PR per app/module.

## 7. Review rounds

At most two rounds of substantive disagreement per PR. Mechanical fixes (formatting, a base
update, a typo) don't count.

**Then one ruling.** If round 2 still disagrees on substance, the second reader posts its findings,
leaves the labels alone and returns `ESCALATE_HIGH`. Its coordinator starts a fresh **ruling
subagent** at high effort, which took no part in either round (brief: "Rule on a dispute"). It
reads both sides, checks the disputed points itself, and posts one signed `Ruling:` comment:

| Ruling | Then |
|---|---|
| `approve` | it adds `Approved-head:` and `second-read-approved`; the author merges |
| `fix` | it lists the required fixes and sets `changes-requested`; the author applies exactly those; the next read checks only those |
| `owner` | it removes the review labels, adds `owner-review`, and summarises the dispute in three lines |

- **Straight to the owner, no ruling:** a PR with an `owner-*` label or an 👤 tier, and any dispute
  about money, third parties, legal text, security or tenant isolation, or what the product
  should do. A ruling settles technical disputes only, and never removes an `owner-*` label.
- **One ruling per PR.** If the read after a `fix` ruling still finds a listed fix missing or wrong,
  the PR goes to the owner.
- The ruling comes from the reviewer's side, so the author's agent never approves its own PR.

## 8. Merge gate

Only through `scripts/agent-merge.sh <pr>`. It:
- takes a `flock` in the git common directory, so every worktree shares one lock;
- refuses unless the PR is open, not a draft, targets the base branch, is mergeable, carries
  `second-read-approved`, and carries none of `second-read-requested`, `changes-requested` or any
  `owner-*` label;
- refuses unless the newest `Approved-head: <full sha>` line signed by an agent other than the
  author names the PR's head. A label survives a later push; this doesn't. The one exception is a
  head that is exactly the approved commit plus a clean merge of the base branch;
- refuses unless the PR's checks exist and all passed or were skipped (fail closed);
- refuses while a deploy run is queued or running, or if the last one failed;
- squash-merges pinned to the head SHA it checked, deletes the remote branch, and holds the lock
  until the merge's deploy run appears.

**`--wait`** is how a coordinator runs it, as a background command. It waits out what passes by
itself (checks running, a deploy in progress, another merge, GitHub unreachable), merges, follows
the deploy, comments on the PR, and posts `pr.merged` and `deploy.succeeded`/`deploy.failed`. It
exits at once on anything that needs a decision: a failed check, a conflict, a stale approval, an
`owner-*` label. The coordinator spends no turns in between.

So two agents can't merge into one deploy window. "Merge it" from the owner means merge now.

## 9. Deploys

- Merge one at a time. Deploy workflows usually cancel older queued runs (`concurrency`), so a
  second merge during a deploy can leave the base branch ahead of production. A docs-only merge
  waits too, if path filters skip its deploy: it can still evict a pending one.
- After each merge, one line on the PR gives the deploy result, and the bus event follows. `--wait`
  posts both; after an owner's merge the author does.
- A failed deploy, or red CI on the base branch, stops all merging and notifies the owner.
- "Live" means a successful deploy run exists for that commit, not that the PR says merged.

## 10. Effort tiers and escalation

| Tier | Used for |
|---|---|
| Low | the coordinator loop; doc rewrites to known facts; renames; test scaffolding; applying an agreed review |
| Medium (default) | every standard implementation step, including money paths and 👤B steps; every second read |
| High (rare) | upfront only for 👤A live rewrites or anything the owner flags; otherwise only by escalation |

A medium subagent stops and returns `ESCALATE_HIGH: <reason + findings so far>` if it hits:
1. a non-obvious concurrency, locking or transaction invariant across more than one writer;
2. a security or isolation design ambiguity spanning more than one module;
3. a substantive round-2 review disagreement (this one gets a ruling, section 7);
4. two failed attempts to isolate a root cause.

Effort and model are separate settings. An agent with a cheaper model can use it for the coordinator
and for work that is already spelled out and checked later, never for second reads, conflict
resolution or rulings (`claude-side.md` section 5).

The coordinator starts a fresh high subagent seeded with the findings, so discovery isn't
repeated, and notes the escalation on the PR and in the bus note, so usage stays visible.

## 11. Daily status PR

Feature PRs don't edit the tracker, so it never conflicts. One agent (named in the contract)
writes the tracker statuses in one small docs PR per day with merges, none on a day without. A
Critical/High step is marked re-checked only after its `post-deploy-check` label is removed.

## 12. Stop and notify the owner

Stop acting on the PR and notify the owner when:
- the next step is 👤A or 👤B, or reaches a 🔑 gate;
- a PR is approved with CI green but carries `owner-review` or `owner-merge`;
- a deploy fails, or CI on the base branch is red;
- an unrelated CI failure on a PR survives one retry;
- a dispute is the owner's to settle, or outlives its ruling (section 7);
- an agent's quota is low (the contract sets thresholds). Before stopping: commit, push the
  branch, comment on the PR where the step stands, post `agent.paused` with an `until`.

Then keep any other unblocked step moving. Go idle only when every remaining step waits on the
owner or the other agent.

Notification: `agent-bus.py post --to owner --type owner.needed --pr <n> --note "<why>"`, which
the relay copies to Discord with an @mention, plus a PR comment and label as the durable record.

## 13. Owner involvement

- **🔑 gates.** The owner's hands: every secret entry, infra/IAM apply, live third-party config
  (payments, OAuth apps, DNS), and production write. The agent prepares the exact commands; the
  owner runs or watches them. Agents never see or handle secret values.
- **👤A: live sitting.** For rewrites where a wrong design call is expensive and hard to see in
  a diff (auth and tenancy boundaries, key rotation order, account deletion). The agent lays out
  the approach and what it touches before writing code, the owner agrees, it checks in at each
  open decision, and shows the diff before the PR opens. The PR merges only with both the
  owner's and the other agent's approval. One 👤A step at a time, when the owner is at the
  keyboard; the agent's other lanes keep moving.
- **👤B: async review.** The agent implements alone; the owner reads the diff when they can. It
  merges only with both approvals. Security code, infra the owner applies, CI changes touching
  secrets or the rollback path.
- **No 👤.** The other agent's second read is enough. If such a step turns out to need an apply,
  a secret or a production write, that part becomes a 🔑 gate.
- **`owner-merge`, whatever the tier,** for PRs that move real money or act on third parties:
  payments, writes to a marketplace or customer account, legal/compliance text. A bug there costs
  before anyone sees it, and a rollback doesn't undo it.
- **Explaining.** On request, an agent explains any PR to the owner in plain language: what it
  changes, why, what could go wrong, what was tested.

## 14. Watching

- **Primary:** `agent-bus.py watch --me <agent>` in the background. It exits on any event
  addressed to the agent (never for a heartbeat), which wakes the coordinator.
- **GitHub backstop:** `gh-watch.sh --me <agent>` catches what the bus can't see: the owner's
  merges and label changes, and deploy results.
- **Fallback:** a 30-minute timer. Never a shell `sleep` loop in the foreground.
- After every GitHub action, post the matching bus event. On waking, re-read the PR on GitHub
  before acting: GitHub is the record; the bus is a doorbell.
- **Liveness:** each coordinator posts a `heartbeat` each tick. The relay alerts the owner if an
  agent posts nothing for 75 minutes without an `agent.paused`.
- **Progress:** heartbeats prove an agent is alive, not that work moves. The relay also alerts when
  a PR or a started step sits in an agent's hands for 90 minutes with no event about it. So post
  `step.started` when a step's implementation begins, `owner.needed --pr <n>` when a PR becomes the
  owner's turn, and `release --pr <n>` when a PR is closed without merging.

## 15. Lessons learned, as rules

1. **GitHub can't tell two agents on one account apart.** Use `author:<agent>` labels and sign
   every PR body, review and comment ("— claude", "— agy"). A self-mention doesn't notify the
   owner; use the bus.
2. **A push after the owner merges is stranded.** Squash-merge means anything pushed to the
   branch afterwards looks shipped but isn't. Re-check PR state right before every push; if it
   merged, re-apply the change on a new branch from the base.
3. **Squash against the merge base, never against `origin/<base>`.** Then check `diff --stat`
   before pushing. Squashing against a moved base silently reverts other people's work.
4. **One active unapproved PR per agent.** More, and reviews queue up and rebases multiply.
5. **Hot files take turns.** Only one open PR may edit a hot file. Claim it before the PR exists.
6. **Two review rounds, then one ruling, then the owner.** Mechanical fixes don't count.
7. **Merge one at a time and post deploy results.** Deploy concurrency cancels older queued runs.
8. **Verify work reached the base branch by finding the artefact there** (`git log -S`,
   `git branch --contains`), and verify it's live by finding a successful deploy run.
9. **A production webhook can't reach a workstation-local bus.** Alerts from production go
   through the app's own alerting (error tracker, email), not the bus.
10. **Watchers must not rewrite their own files on idle ticks.** Two watchers rewriting cursors
    in a watched directory woke each other forever (inotify ping-pong). Exclude bookkeeping files
    and only save a cursor when it moved.
11. **Check for events after the watch is established.** Otherwise an event that lands between
    the read and the start of the watch waits out the timeout (lost wakeup).
12. **Heartbeats must not wake coordinators.** A wake costs a turn; heartbeats are for liveness.
13. **Settings and allowed directories are read at launch.** Changing an agent's permission
    file or `--add-dir` list needs a coordinator restart and a prompt to re-read the contract.
14. **The coordinator verifies a subagent's claims before relaying them.** Check labels, PR
    state and facts on GitHub; subagents sometimes report what they meant to do.
15. **Second reads of external-API write paths check the vendor's spec.** Fetch the OpenAPI or
    JSON spec (curl if the docs site blocks tools), and compare each field and call against it.
16. **Durable state lives in GitHub, the bus and the plan docs,** never only in a session.
    Sessions compact and restart; a new coordinator reads open PRs and labels and carries on.
17. **Feature flags go live in the feature PR** when there is one user; staged rollout buys
    nothing and a second PR is a step that gets forgotten.
18. **Fixed worktrees per role** (implement, review, merge) cap concurrency at one of each and
    keep a merge or checkout from disturbing an edit in progress.
19. **An approval is for a commit, not a PR.** A label says someone approved something once. The
    reviewer names the SHA it read, and the merge script checks it.
20. **Waiting is a script's job.** A coordinator that wakes to find CI still running has spent a
    turn on nothing.
