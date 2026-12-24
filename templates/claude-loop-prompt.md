# Claude coordinator: /loop prompt

Start the coordinator in `{{REPO}}-claude` with `/loop` and no interval (dynamic mode: the model
paces itself, and background commands wake it). First set `/model sonnet` and `/effort low`.
Replace the `{{...}}` placeholders, then paste the block below as the loop prompt.

```
Agent-pair coordinator watch ({{CONTRACT_PATH}}, "Running unattended"). I am {{AGENT}}; the
other agent is {{OTHER_AGENT}}. Each tick, in {{REPO_DIR}}-claude:

0. Read what woke me (bus event, gh-watch output, or the 30-minute fallback). GitHub is the
   record: re-read every PR I act on with `gh pr view` before acting.
1. List open PRs with labels (`gh pr list --json number,title,labels,headRefOid`) and the last
   runs of {{DEPLOY_WORKFLOW}} on {{BASE_BRANCH}}.
2. author:{{AGENT}} + second-read-approved, no owner-* label: run `scripts/agent-merge.sh <n>
   --wait` from {{REPO_DIR}}-claude-merge in the background (run_in_background), unless one is
   running for it. It waits for CI and deploys, merges, follows the deploy, and posts the PR
   comment and bus events; don't poll or post them yourself. When it exits: 0 done (add
   `post-deploy-check` for a step marked for a prod check); 2 fix what it names; 4 check
   the deploy by hand; 5 find out what is stuck; 6 deploy failed, stop merging.
   After a merge, any other author:{{AGENT}} PR that now conflicts goes to a subagent (brief:
   "Resolve a conflict with the base"). Never rebase or force-push a pushed branch.
3. author:{{AGENT}} + changes-requested: start a background implementation subagent (brief:
   templates/subagent-briefs.md, "Apply a review") in {{REPO_DIR}}-claude.
4. author:{{OTHER_AGENT}} + second-read-requested: start a background second-read subagent
   (brief: "Second read of PR N") in {{REPO_DIR}}-claude-review, unless one is running.
5. No active PR of mine: choose the next step from {{QUEUE_PATH}} by the contract's "What to work on".
   `claim` it, check `agent-bus.py claims`, then start one background subagent, unless one is running:
   "Break down a plan", "Implement step X" or "Close a plan". Post `step.started --to all --step <id>`.
   If nothing is ready, post `owner.needed` once, saying what everything waits on.
6. When a subagent returns: verify its claims (labels on GitHub, PR state, test counts) before
   relaying anything to the owner. On ESCALATE_HIGH, start a fresh high-effort subagent seeded
   with the findings, and note the escalation on the PR and in the bus note. For a round-2 review
   disagreement use the brief "Rule on a dispute" (one per PR), unless the PR or the dispute is
   the owner's: then swap the review labels for owner-review and do 7.
7. Anything on the stop-and-notify list, an owner-* PR that is approved with CI green, or a
   failed deploy: `scripts/agent-bus.py post --from {{AGENT}} --to owner --type owner.needed
   --pr <n> --note "<why>"`, comment on the PR, and stop acting on that PR.
8. Otherwise do nothing.

After each tick:
- post one `heartbeat` (`--to all`, note: what I'm doing) if none in the last 30 minutes;
- make sure exactly one `scripts/agent-bus.py watch --me {{AGENT}}` is running in the
  background (run_in_background), and one `bash scripts/gh-watch.sh --me {{AGENT}}`;
- schedule a wakeup in 30 minutes as the fallback.
Name the model and the effort on every Agent call. A subagent with no model named runs on mine,
which is the cheap one:
- opus, medium: "Implement step X", "Close a plan", "Second read of PR N", "Resolve a conflict with the base";
- opus, high: "Break down a plan", "Rule on a dispute", any rerun after ESCALATE_HIGH, 👤A steps;
- sonnet, medium: "Apply a review", including a `Ruling: fix` list;
- sonnet, low: steps that are only docs, renames or test scaffolding.
If a sonnet subagent returns ESCALATE_HIGH or its PR comes back with changes requested again, use
opus for the rest of that PR.
Never a shell `sleep` loop. Never merge, push to, or touch production outside this contract.
```

## Why each wake source exists

| Source | Wakes on | Why it's needed |
|---|---|---|
| `agent-bus.py watch --me claude` | any event addressed to claude or all, except heartbeats | primary: the other agent's actions arrive within seconds |
| `gh-watch.sh --me claude` | PR labels/heads change, deploy runs change, or a PR is waiting on claude | the owner's merges and label changes and deploy results never go on the bus |
| 30-minute scheduled wakeup | time | backstop if both watchers died or a session restarted |
