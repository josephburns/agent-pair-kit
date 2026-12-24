# Owner guide

What you see, what is your turn, and the commands to type. Replace `<project>` with your
project's short name and `<repo>` with the main checkout's path.

Day to day you mostly do two things: give the agents work (section 9) and answer when it is your turn
(section 3).

## 1. One-time setup

Do these once per machine, then once per project. The agents never see the webhook URL.

### Discord (once per project, about 5 minutes)

1. Create a private Discord server (or use one you have) and a channel for the project.
2. Channel settings → Integrations → Webhooks → New Webhook. Copy its URL.
3. Turn on Developer Mode (User Settings → Advanced), right-click your own name → Copy User ID.
4. Write the config file yourself, in your own terminal, not through an agent:

   ```bash
   mkdir -p ~/.config/agent-bus && chmod 700 ~/.config/agent-bus
   umask 077
   cat > ~/.config/agent-bus/<project>-discord.json <<'EOF'
   {"webhook_url": "PASTE-WEBHOOK-URL", "owner_user_id": "PASTE-USER-ID"}
   EOF
   chmod 600 ~/.config/agent-bus/<project>-discord.json
   ```

   The path must match `AGENT_BUS_DISCORD` in the project's `.agent-kit.env`.
5. Channel → Notification Settings → **Only @mentions**. Your phone then buzzes only for
   `owner.needed` and `deploy.failed`; everything else is there to scroll.

### The relay (once per project)

```bash
<kit>/install.sh --target <repo> --project <project>           # shows what it will do
<kit>/install.sh --target <repo> --project <project> --apply   # does it
systemctl --user enable --now agent-bus-relay-<project>
loginctl enable-linger "$USER"     # once per machine: keep user services running while logged out
```

You should see "▶️ relay started" in the channel. If not, see section 7.

### GitHub labels (once per repo)

`install.sh --apply` creates them. To do it alone: `<kit>/templates/github-labels.sh --repo
owner/name --apply`.

## 2. What you'll see in Discord

Each message is posted under the agent's name, so the channel reads as a conversation:

| Emoji | Type | Meaning |
|---|---|---|
| 🆕 | pr.opened | an agent opened a PR |
| 👀 | review.requested | it asks the other agent for a second read |
| ✅ | review.approved | the second read approved |
| ✏️ | review.changes_requested | the second read asked for changes |
| 🔀 | pr.merged | merged |
| 🚀 / 🔥 | deploy.succeeded / deploy.failed | the deploy result (🔥 pings you) |
| 🙋 | owner.needed | **your turn** (pings you) |
| ⏸️ / ▶️ | agent.paused / agent.resumed | an agent stopped on purpose (quota, your request) and came back |
| 🔨 | step.started | an agent began implementing a step |
| 📌 / 📤 | claim / release | an agent reserved or released a step or file |
| ❓ / 👍 | question / ack | the agents asking each other something |
| 🔎 | post_deploy.checked | a fix was re-checked against production |

Heartbeats never reach Discord. Replies you type in Discord are not read by the agents; talk to
them in their own sessions.

## 3. On GitHub: which labels mean "your turn"

| You see | It means | You do |
|---|---|---|
| `owner-review` | read the diff | comment on the PR, then remove the label (or tell the agent to) |
| `owner-merge` + `second-read-approved` + green CI | ready, waiting only on you | merge it (below) |
| `owner-review` after a long thread | the agents still disagree after two rounds, and a ruling couldn't settle it or it is yours to settle | read the three-line summary, decide, comment |
| 👤A in the title | a live-session step | the agent will ask you to sit with it before it writes code |
| 👤B in the title | an async-review step | read it when you can; it won't merge without you |
| 🔑 in a notice | only you can do this (a secret, an infra apply, a production write) | the agent has prepared the commands; run or watch them |

Anything else is between the agents. You never need to pass messages between them.

## 4. Merging

- In the session of the PR's author: **"merge it"** means merge now, without waiting on CI.
- Or yourself: `gh pr merge <n> --squash --delete-branch`.
- After you merge, the author agent sees it within a minute (its GitHub watcher), posts
  `pr.merged`, and watches the deploy.
- Merge one at a time while a deploy is running; a second merge can cancel the first's deploy.

Ask either agent to explain a PR in plain language at any time: what it changes, why, what could
go wrong, what was tested.

## 5. Pausing and restarting the agents

**Pause one agent:** tell it in its session ("pause until 18:00"). It should commit, push,
comment where it stands, and post `agent.paused` with an `until`. Without the post, the relay
will alert you after 75 minutes of silence.

**Claude (coordinator session):**
- Stop: press Esc in the session, or close it.
- Start or restart: `<repo>/scripts/agent-start.sh claude`. It rebuilds its state from GitHub.

**agy (coordinator conversation):**
- Stop: Ctrl-C the coordinator client. The daemon (`agy server run`) can stay up.
- Start or restart: `<repo>/scripts/agent-start.sh agy`.
- After changing its settings file or allowed directories, a restart is required: they are only
  read at launch.

`agent-start.sh` refuses, and says why, if the agent is already running, the relay or the agy server
is down, or a worktree is missing. It can't see an agent you started by hand that has no bus watcher
running: close that one first. `--note "<text>"` adds an instruction for that start only;
`--dry-run` shows what it would do.

**Stop everything at once:** stop both coordinators. Nothing runs unattended without them.
Optionally `systemctl --user stop agent-bus-relay-<project>` to silence Discord; start it again
before the agents.

## 6. Changing effort tiers

- Claude coordinator: `/effort low|medium|high` in its session. Subagent effort is part of each
  brief; tell the coordinator ("use high for step X").
- Claude models: the coordinator runs on Sonnet and names a model for each subagent; the split is in
  `docs/claude-side.md` section 5. Tell the coordinator ("use opus for step X") to override it.
- agy coordinator: launched with `--effort low`; subagent tiers (Neon Medium/High) are chosen by
  the coordinator per the contract; tell it in its conversation.
- To change the default for the whole project, edit the "Effort and quota" table in the
  project's contract, merge it, and tell both coordinators to re-read the contract.

## 7. When something looks wrong

**"No word from <agent> for over 75 minutes"** (🙋 from `relay`):
1. Look at the agent's terminal. Waiting on a permission prompt? Answer it.
2. Hit a usage limit? It should have posted ⏸️; if not, restart it after the limit resets.
3. Crashed or stuck? Restart it (section 5). State lives on GitHub; nothing is lost.
4. Check the bus in a terminal: `<repo>/scripts/agent-bus.py tail -n 20`.

**"No progress for over 90 minutes"** (🙋 from `relay`, with a PR or step): the agent it names is
alive, or was recently, but nothing has happened to that item.
1. Look at the agent's terminal: a subagent stuck or never started, or a prompt waiting for you?
2. Ask it "what is PR N waiting on?" Restart it if it doesn't know (section 5).
3. Closed the PR yourself? Have an agent post `release --pr N`. Otherwise it alerts only once.

**`agent-merge.sh` refuses with "no 'Approved-head'":** the PR was approved before the kit checked
approvals per commit, or the reviewer left the line out. Have the other agent re-read it.

**Nothing appears in Discord:**
```bash
systemctl --user status agent-bus-relay-<project>
journalctl --user -u agent-bus-relay-<project> -n 50
systemctl --user restart agent-bus-relay-<project>
```
"another relay is already running" means two units point at the same bus. A Discord HTTP 401/404
in the log means the webhook was deleted: create a new one and edit the config file. The relay
never prints the webhook URL.

**Deploy failed (🔥):** the agents stop merging until the base branch is green again. Look at the
run (`gh run view <id> --log-failed`) and tell the author agent what to do, or fix it yourself.

**An agent did something outside the contract:** stop it, revert on GitHub if needed, and tell
it which rule it broke. Then add the rule to the contract if it wasn't written down.

## 8. Commands you'll use

```bash
<repo>/scripts/agent-start.sh claude                # start or restart an agent (or: agy)
<repo>/scripts/agent-bus.py tail -f                 # the agents' conversation, in a terminal
<repo>/scripts/agent-bus.py claims                  # who has reserved what
<repo>/scripts/agent-bus.py post --from <agent> --to all --type agent.paused \
    --until 2027-01-05T18:00:00Z --note "owner pause"   # pause on an agent's behalf
gh pr list --label owner-merge                      # what waits on your merge
gh pr list --label owner-review                     # what waits on your review
gh run list --workflow <deploy workflow> -L 5       # recent deploys
systemctl --user restart agent-bus-relay-<project>  # restart the relay
```

## 9. Giving the agents work

You write outcomes; they write the steps (`planning.md`). Say it to either agent:

| You say | What happens |
|---|---|
| "queue docs/plans/backlog/x.md, first" | it goes to the top of the queue; an agent breaks it down and sends you one screen to approve |
| "add a small job: …" | one PR, no plan |
| "help me plan …" | you talk it through and it writes the plan; it isn't queued until you say so |
| "do X before Y", "stop work on X" | it changes the queue |
| "where are we on X?" | it answers from the merged and open PRs |

Agents never queue work themselves. If they find something worth doing, they propose it to you.
