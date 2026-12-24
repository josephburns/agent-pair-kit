# {{Plan title}}: steps

Written by the agents from [the plan]({{PLAN_FILE}}). The plan says what and why; this file says how.
IDs start with `{{PLAN_ID}}`. A step is one PR.

## For the owner

*One screen, in plain words. Repeat it at the top of the PR.*

- **What you get, in order:**
- **Where you're needed:** *each owner step, and what it blocks*
- **Questions:** *each with a recommendation*
- **Risks:** *what could go wrong, and how it would be noticed*
- **Not included:** *anything in the plan that this leaves out, and why*

## Steps

| ID | Step | Needs | Files | Owner | Prod check |
|---|---|---|---|---|---|
| `{{PLAN_ID}}.1` | *what changes, in one line* | – | *paths or globs* | *none, 👤A, 👤B or `owner-merge`* | *none, or yes* |

There is no status column: a step is done when its PR has merged (contract, "What to work on").

### `{{PLAN_ID}}.1`: *name*

*What to build, how it is tested, and what makes it done. With a prod check: exactly what to look at.
Enough for an agent that has read only this file and the plan.*

## Owner steps

🔑 Things only the owner does. They have no PR, so they are ticked here.

| Done | ID | What | Blocks |
|---|---|---|---|
| ⬜ | `{{PLAN_ID}}.K1` | | |

## Done when, and how each is checked

| From the plan | Shown by | Result |
|---|---|---|
| | *a step's test, or a check in production* | |
