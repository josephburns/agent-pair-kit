# Work queue

What the agents work on, most important first. **Only the owner adds, removes or reorders;** tell
either agent and it makes the change. A plan that isn't here isn't being worked on, whatever folder it
is in.

## Plans

| Order | Plan | ID |
|---|---|---|
| 1 | *[title](path/to/plan.md)* | *`short-id`* |

## Small jobs

One PR each, no plan needed. Taken between plan steps. The PR that does a job removes its row. Branch:
`job/<ID>`.

| Added | ID | Job |
|---|---|---|
| *2026-01-31* | *`job.short-name`* | *what to do, and how to tell it worked* |
