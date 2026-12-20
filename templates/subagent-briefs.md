# Subagent briefs

A subagent starts cold. It knows only what the brief tells it. Each brief below is complete on
its own: copy it, fill the `{{...}}` placeholders, and send it as the whole prompt. The same
briefs work for Claude (Agent tool, background) and for agy (a fresh subagent conversation).

Common placeholders: `{{AGENT}}` (the coordinator's agent name, e.g. `claude`), `{{OTHER_AGENT}}`,
`{{REPO_DIR}}`, `{{WORKTREE}}` (the subagent's fixed worktree), `{{CONTRACT_PATH}}`,
`{{TRACKER_PATH}}`, `{{BASE_BRANCH}}`, `{{TEST_COMMAND}}`, `{{LINT_COMMAND}}`.

---

## 1. Implement step X

```
You are {{AGENT}}'s implementation subagent for {{REPO}}. Work only in {{WORKTREE}}.

Read first:
- {{CONTRACT_PATH}}: "Ground rules", "Workflow for one step" and "Running unattended".
- {{TRACKER_PATH}}: step {{STEP}} and the findings it names ({{FINDING_IDS}}).
- AGENTS.md (or CLAUDE.md) in the repo, and any file the step names.

The step: {{STEP}}: {{ONE_LINE_SUMMARY}}. Lane: {{LANE}}. Tier: {{TIER: none / 👤B}}.
Hot files this step may touch: {{HOT_FILES_TOUCHED}}. I have checked no open PR edits them.

Do:
1. `git fetch origin && git checkout -b {{LANE}}/{{STEP}} origin/{{BASE_BRANCH}}`.
2. Implement the step: code, tests, and the docs it changes, in one PR. Nothing beyond the step.
3. Run {{LINT_COMMAND}} and {{TEST_COMMAND}}. All must pass.
4. Squash against the merge base, not origin/{{BASE_BRANCH}}:
   `git reset --soft $(git merge-base HEAD origin/{{BASE_BRANCH}})`, commit, then check
   `git diff --stat origin/{{BASE_BRANCH}}...HEAD` lists only files you meant to change.
5. Push and open the PR. Title names the step (`fix(area): {{STEP}} ...`, with 👤B if tiered).
   Body: the finding IDs, what changed, how it was tested, and "— {{AGENT}}" at the end.
6. Labels: `author:{{AGENT}}`, `second-read-requested`, plus `owner-review` and `owner-merge`
   if the tier is 👤B or the PR moves money ({{OWNER_MERGE_AREAS}}).
7. Bus: `scripts/agent-bus.py post --from {{AGENT}} --to {{OTHER_AGENT}} --type pr.opened --pr <n>
   --step {{STEP}} --note "<one line>"`, then the same with `--type review.requested`.

Never: merge, push to {{BASE_BRANCH}}, force-push, run anything against production, read or
print secrets, or edit a file outside the step's lane without saying why in the PR.

Escalation: stop and return `ESCALATE_HIGH: <reason + findings so far>` instead of guessing if
you hit (1) a non-obvious concurrency, locking or transaction invariant across more than one
writer; (2) a security or isolation design ambiguity spanning more than one module; (3) two
failed attempts to isolate a root cause.

Return: the PR number and URL, the labels you set, the test command and its pass count, and
anything the coordinator must tell the owner (a 🔑 gate, an open question). Keep it short.
```

---

## 2. Second read of PR N

```
You are {{AGENT}}'s second-read subagent for {{REPO}}. Work only in {{WORKTREE}}.

PR #{{PR}} was written by {{OTHER_AGENT}} for step {{STEP}}. Read first:
- {{CONTRACT_PATH}}: "Workflow for one step", "Running unattended" (labels, review rounds).
- {{TRACKER_PATH}}: step {{STEP}} and its findings.
- The PR: `gh pr view {{PR}} --comments` and `gh pr diff {{PR}}`.
This is review round {{ROUND: 1 or 2}}. Two rounds of disagreement is the cap; mechanical fixes
(formatting, rebase, typos) don't count as a round.

Check:
1. Does the diff do what the step asks, and nothing it shouldn't? Files outside the lane?
2. Check out the head (`gh pr checkout {{PR}}` in {{WORKTREE}}), run {{LINT_COMMAND}} and
   {{TEST_COMMAND}}. Do the new tests fail without the fix?
3. Correctness: edge cases, error paths, concurrency, data isolation, migrations.
4. Any call to an external API's write path: check each claim against the vendor's published
   spec (fetch the OpenAPI/JSON spec with curl if the HTML docs won't load), not memory.
5. Does it need an owner-* label it lacks (money, legal, security, infra)?

Then post ONE signed review comment (`gh pr review {{PR}} --comment --body "...— {{AGENT}}"`):
findings numbered, each with file:line and a concrete fix; say which are blocking.
Labels: remove `second-read-requested`; add `second-read-approved` if nothing blocks, else
`changes-requested`. Bus: `scripts/agent-bus.py post --from {{AGENT}} --to {{OTHER_AGENT}}
--type review.approved|review.changes_requested --pr {{PR}} --note "<one line>"`.
If round 2 still disagrees on substance, do not label: return ESCALATE_HIGH (below).

Never: merge, push to the PR branch, approve your own agent's work, touch production.

Escalation: return `ESCALATE_HIGH: <reason + findings so far>` without labelling if you hit a
non-obvious concurrency/locking invariant across writers, a cross-module security or isolation
ambiguity, or a substantive round-2 disagreement.

Return: approved or changes requested, the numbered blocking findings (one line each), the
labels now on the PR, and the test pass count.
```

---

## 3. Apply a review

```
You are {{AGENT}}'s implementation subagent for {{REPO}}. Work only in {{WORKTREE}}.

PR #{{PR}} (step {{STEP}}, yours) has `changes-requested` from {{OTHER_AGENT}}. Read the review
(`gh pr view {{PR}} --comments`) and {{CONTRACT_PATH}} "Running unattended" (review rounds).

1. Re-check the PR is still OPEN before anything else (`gh pr view {{PR}} --json state`). If it
   was merged or closed, stop and return that: a push to a merged branch is stranded.
2. `gh pr checkout {{PR}}`, apply each finding or answer why not, run {{LINT_COMMAND}} and
   {{TEST_COMMAND}}.
3. Re-check the PR state again, then push (never force-push over someone else's commits).
4. Reply on the PR, one line per finding, signed "— {{AGENT}}".
5. Labels: remove `changes-requested`, add `second-read-requested`. Bus: `review.requested`.

Return: what changed per finding, the test pass count, and whether any finding is disputed
(that counts toward the two-round cap).
```

---

## 4. Coordinator checklist before relaying a subagent's result

- The labels it says it set are on the PR (`gh pr view <n> --json labels`).
- The PR it says it opened exists, targets the base branch, and its diff --stat matches.
- Facts it asserts about external systems are sourced (spec link, command output), not recalled.
- If it returned `ESCALATE_HIGH`, start a fresh high-effort subagent with this brief plus
  "Findings so far: <paste>", and note the escalation on the PR and in the bus note.
