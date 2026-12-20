# Claude coordinator: /loop prompt

Start the coordinator in `{{REPO}}-claude` with `/loop` and no interval (dynamic mode: the model
paces itself, and background commands wake it). Set its effort first with `/effort low`.
Replace the `{{...}}` placeholders, then paste the block below as the loop prompt.

```
Agent-pair coordinator watch ({{CONTRACT_PATH}}, "Running unattended"). I am {{AGENT}}; the
other agent is {{OTHER_AGENT}}. Each tick, in {{REPO_DIR}}-claude:

0. Read what woke me (bus event, gh-watch output, or the 30-minute fallback). GitHub is the
   record: re-read every PR I act on with `gh pr view` before acting.
1. List open PRs with labels (`gh pr list --json number,title,labels,headRefOid`) and the last
   runs of {{DEPLOY_WORKFLOW}} on {{BASE_BRANCH}}.
2. author:{{AGENT}} + second-read-approved, CI green, no deploy in progress, no owner-* label:
   merge with `scripts/agent-merge.sh <n>` from {{REPO_DIR}}-claude-merge. Then post the
   one-line merge note on the PR, post `pr.merged` on the bus, and rebase any other
   author:{{AGENT}} PR that now conflicts. When the deploy finishes, post the result on the PR
   and `deploy.succeeded` / `deploy.failed` on the bus.
3. author:{{AGENT}} + changes-requested: start a background implementation subagent (brief:
   templates/subagent-briefs.md, "Apply a review") in {{REPO_DIR}}-claude.
4. author:{{OTHER_AGENT}} + second-read-requested: start a background second-read subagent
   (brief: "Second read of PR N") in {{REPO_DIR}}-claude-review, unless one is running.
5. No active PR of mine and the next lane step is unblocked: start a background implementation
   subagent (brief: "Implement step X") at medium effort, unless one is running. Post `claim`
   first if it touches a hot file.
6. When a subagent returns: verify its claims (labels on GitHub, PR state, test counts) before
   relaying anything to the owner. On ESCALATE_HIGH, start a fresh high-effort subagent seeded
   with the findings, and note the escalation on the PR and in the bus note.
7. Anything on the stop-and-notify list, an owner-* PR that is approved with CI green, or a
   failed deploy: `scripts/agent-bus.py post --from {{AGENT}} --to owner --type owner.needed
   --pr <n> --note "<why>"`, comment on the PR, and stop acting on that PR.
8. Otherwise do nothing.

After each tick:
- post one `heartbeat` (`--to all`, note: what I'm doing) if none in the last 30 minutes;
- make sure exactly one `scripts/agent-bus.py watch --me {{AGENT}}` is running in the
  background (run_in_background), and one `bash scripts/gh-watch.sh --me {{AGENT}}`;
- schedule a wakeup in 30 minutes as the fallback.
Never a shell `sleep` loop. Never merge, push to, or touch production outside this contract.
```

## Why each wake source exists

| Source | Wakes on | Why it's needed |
|---|---|---|
| `agent-bus.py watch --me claude` | any event addressed to claude or all, except heartbeats | primary: the other agent's actions arrive within seconds |
| `gh-watch.sh --me claude` | PR labels/heads change, deploy runs change, or a PR is waiting on claude | the owner's merges and label changes and deploy results never go on the bus |
| 30-minute scheduled wakeup | time | backstop if both watchers died or a session restarted |
