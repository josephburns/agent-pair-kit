# agy side: how the Antigravity agent runs

## 1. Shape

```
systemd --user: agy server run                ← the DAEMON (survives client restarts)
terminal in <repo>-agy:
  agy --server --add-dir <repo> --add-dir <bus dir> --add-dir <repo>-agy-review \
      --add-dir <repo>-agy-merge --effort low --settings <settings.json>
   └─ COORDINATOR conversation (choosing steps, watching, labels, merges, notices)
       ├─ background: scripts/agent-bus.py watch --me agy   and   scripts/gh-watch.sh --me agy
       ├─ subagent conversation per task: "implement step X"  (Neon Medium), in <repo>-agy
       ├─ subagent conversation per task: "second read of PR N" (Neon Medium), in <repo>-agy-review
       └─ background: scripts/agent-merge.sh <n> --wait, per approved PR, from <repo>-agy-merge
```

Only the coordinator runs `watch`. Subagents `post` their own events, or the coordinator posts
for them.

## 2. The daemon

Run the agy daemon as a user service so it survives terminal and client restarts. Check it:

```bash
systemctl --user status <your agy server unit>    # or: pgrep -af "agy .*server run"
```

If your agy install doesn't ship a unit, `agy server run` in a tmux pane works too.

## 3. Launching the coordinator

```bash
<repo>/scripts/agent-start.sh agy        # --note "start with B.3" adds a one-off instruction
```

It checks the daemon and the relay, moves the worktrees to the base branch (never touching unfinished
work), and runs the command below with the filled-in prompt. By hand:

```bash
cd <repo>-agy
agy --server \
    --add-dir <repo> \
    --add-dir <bus dir> \
    --add-dir <repo>-agy-review \
    --add-dir <repo>-agy-merge \
    --effort low \
    --settings <path>/agy-settings.json
```

- `--add-dir <repo>`: the worktree's `.git`, virtualenv and env file resolve into the main
  checkout.
- `--add-dir <bus dir>`: the bus (`AGENT_BUS_DIR`) sits outside every repo.
- `--add-dir <repo>-agy-review` and `-agy-merge`: a worktree per role, as on the Claude side
  (`claude-side.md` section 2), so a merge or a review never disturbs an edit in progress. Keep the
  merge worktree detached at `origin/<base>`.
- `--effort low`: the coordinator only reads labels and starts subagents.
- `--settings`: the permission file (section 5).

Then paste the coordinator prompt from `templates/agy-coordinator-prompt.md`.

**Settings and `--add-dir` are read only at launch.** After any change to the settings file, the
allowed directories, or the contract's tooling, Ctrl-C the client, relaunch it, and paste the
prompt with "Re-read the contract first."

## 4. Subagents and effort

- A fresh subagent conversation per task: implement step X, apply a review, or second-read PR N.
  Briefs: `templates/subagent-briefs.md` (the same as Claude's).
- **Neon Medium** by default. **Neon High** only upfront for breaking down a plan, for 👤A steps or when the owner asks, or
  after a subagent returns `ESCALATE_HIGH`, which includes ruling on a round-2 dispute.
- Name the model on every subagent call, never `inherit`: the coordinator's is the low-effort one.
- The coordinator verifies the subagent's labels and claims on GitHub before relaying them.

## 5. Permissions (settings file)

`templates/agy-settings.json` is the starting point. It has three lists:

- **allow:** `git`, `gh`, the project's test/lint/build commands (`.venv/bin/pytest`,
  `.venv/bin/ruff`, `.venv/bin/python`, `npm test`, `npx tsc`, `npx vitest`, …), `notify-send`,
  `agy usage`, `scripts/agent-merge.sh`, `scripts/gh-watch.sh`, and `scripts/agent-bus.py` in
  every invocation form the agent uses (bare, `python3`, `python3 -I`, `.venv/bin/python`). A
  form missing from the list stalls the loop on a prompt nobody answers.
- **deny:** force-push, `git reset --hard`, `rm -rf`. Nothing in the method needs a force-push: a
  pushed branch is updated by merging the base into it.
- **ask:** `psql`, `ssh`, and cloud/infra CLIs: anything that reaches production waits for the
  owner.

Edit paths and commands for the project. Keep the file outside the repo, or in the repo without
secrets; it holds none.

## 6. Watching

- `scripts/agent-bus.py watch --me agy` in the background: wakes on events for agy or all.
- `scripts/gh-watch.sh --me agy` in the background: the GitHub backstop, for owner merges,
  label changes and deploys. At least one GitHub check every 30 minutes.
- `scripts/agent-merge.sh <n> --wait` in the background for each approved PR of its own. Its exit
  codes are in `claude-side.md` section 4.
- A `heartbeat` each tick (`--to all`), so the relay's liveness check stays quiet.

## 7. Quota

Check `agy usage --json` each tick. At the contract's thresholds (for example 15% of the weekly
or 10% of the 5-hour limit left): commit, push the branch, comment on the PR where the step
stands, post `agent.paused --until <reset time>`, and stop. When it comes back, any event from it
counts as resumed; `agent.resumed` makes it explicit.

## 8. Restart checklist

1. Daemon up? (`systemctl --user status …`)
2. `<repo>/scripts/agent-start.sh agy`. By hand: the command in section 3, then paste the coordinator
   prompt with "Re-read the contract first."
3. Check its first heartbeat appears (`scripts/agent-bus.py tail -n 5`).
