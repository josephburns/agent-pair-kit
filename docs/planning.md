# Planning: you write outcomes, the agents write steps

You plan what should be true. The agents work out the steps, the order, and who does what, then show
you one screen to approve. This page is for the person planning.

## The flow

```
   you                        the agents                            you
   ───                        ──────────                            ───
   write the outcome ──►      break it into steps,        ──►       approve one screen,
   queue it                   the other agent reviews               answer the questions
                                                                          │
   read the result   ◄──      check "done when",          ◄──       they build, step by step
                              archive the plan
```

1. **Write the outcome.** What should be true, why, how you'll know it's done, and any limits. Any
   format: `templates/plan.md` is a starting point. You can also talk it through with an agent and
   have it write the plan.
2. **Queue it.** Tell either agent "do this next", or "after X". It adds the plan to the queue file.
   Queuing is the go-ahead; until then a plan is only an idea.
3. **Approve the breakdown.** An agent writes a steps file next to the plan and the other agent
   reviews it. You get a PR that opens with one screen: what you get and in what order, where you're
   needed, questions, risks, and anything left out. Say what to change, or "merge it".
4. **They build it.** You hear from them only at the steps that need you.
5. **They close it out.** They check each "done when", tell you the result, and archive the plan with
   its steps file.

**Small jobs** skip all that: "add to the queue: the footer year is wrong". One PR, no steps file.

## What a breakdown looks like to you

> **Sellers can pause their store: breakdown**
>
> **What you get, in order**
> 1. A paused store stops sending offers and changing prices. *(nothing to see yet)*
> 2. A Pause button in Settings, and a banner while paused.
> 3. An email if a store is still paused after 30 days.
>
> **Where you're needed:** you merge step 1, because it changes what we send to the marketplace.
>
> **Questions**
> - Should paused stores still be billed? We recommend yes: the data keeps updating.
>
> **Risks:** a price change already on its way when the seller pauses still goes through.
>
> **Not included:** pausing single listings. The plan calls it a later idea.

The steps file under it holds the rest: files, dependencies, tests. You don't need to read it.

## Changing your mind

- **Order:** tell either agent. Work already started finishes first, unless you say to stop.
- **The outcome:** edit the plan, or say what changed. The agents update the steps and come back to
  you if the screen you approved is no longer right.
- **They found something:** agents may split or add steps inside the outcome you approved. Anything
  that changes the outcome, adds a step that needs you, or drops part of the plan comes back to you.

## Folders

The kit needs one file, the queue; plans can live anywhere it can link to. The layout it assumes,
because it works well:

```
plans/backlog/     ideas and plans not started
plans/active/      queued and being built, each with its <plan>.steps.md
plans/completed/   done, with the steps file and results
```

Agents move a plan from `backlog/` to `active/` in its breakdown PR, and to `completed/` when they close
it. Your own checklists and notes can share `active/`: agents only work from the queue.

## When a plan is very large

Around 40 steps or more, two agents choosing steps one at a time can start to block each other. The
breakdown can then add **lanes**: groups of files, each belonging to one agent, with their steps in order.
That is the agents' decision. It appears in the steps file, not on your screen.
