# 🧭 How Event Finder was built: spec-driven development with parallel agents

This folder is the build record of this repository. It is here so you can learn the method, not only read the result.
In one working session a developer took a written product spec to a tested, traced and deployed app with a LangGraph
agent. They wrote no code by hand. They wrote a spec, gave short prompts, and checked evidence. A coding agent
(Claude Code) planned the work and handed small tasks to parallel sub-agents.

| File | What it is | Read it to learn |
|---|---|---|
| [ideation.md](ideation.md) | The product spec, written **before** any code | What a spec an agent can build from looks like |
| [prompts.md](prompts.md) | Every prompt the developer typed, and every brief the coordinator gave a sub-agent | How to steer, and how to write a brief |
| [progress.md](progress.md) | The live tracker: agents, file ownership, status, findings, verification | How to keep parallel work honest |
| [../agent-design.md](../agent-design.md) | The design contract for the agent, written before its code | Contract first for the hard parts |

## The method in one picture

```mermaid
flowchart LR
    Spec["1 · Spec<br/>ideation.md"] --> Plan["2 · Plan<br/>small tasks, one owner per file"]
    Ref["Reference project<br/>practices to copy"] --> Plan
    Plan --> Briefs["3 · Briefs<br/>goal, files, contract, done-when"]
    Briefs --> Agents["4 · Parallel agents<br/>4 at a time"]
    Agents --> Gates{"5 · Evidence gates<br/>tests, scenarios, evals,<br/>simulated users, traces"}
    Gates -->|fail| Briefs
    Gates -->|pass| Tracker["6 · Tracker<br/>progress.md"]
    Tracker --> Ship["7 · Ship<br/>secret scan, CI, licence"]
```

## Step by step

### 1 · Write the spec first

[ideation.md](ideation.md) came before any code. It covers:

- the product idea and a **first use case**, told as a story: a newcomer in Brooklyn finds a park walk, connects with
  another newcomer, and agrees on a time;
- the **rules** that must always hold: private profiles, mutual connections before invites, organizer-only
  confirmation, no dating features;
- a data model, a flow diagram and **phases** (1 seeded discovery, 2 social workflow, 3 assistant);
- how the assistant should behave: it reads only what the user may see, it cites listings, and it never acts
  without confirmation.

A good spec is testable. Each rule in it became a store check, a scenario or an eval case, so "done" is a fact you
can check, not an opinion. The scenarios even record which phase of the spec each one proves
(`scenarios/catalog.py`).

### 2 · Name the practices to copy, not the code

The first prompt points at a reference project, [Kartify](https://github.com/abhikanap/Kartify), and asks for its
*habits*: structured logging, MLflow tracing, scenario tests, documentation. The agents read it to learn
conventions such as one trace per user action, published scenario results and a doc built from code. They did not
copy its domain code.

### 3 · Record every change from the spec

The spec proposed Next.js and TypeScript. The build uses Python, Streamlit and SQLite, so learners read one language.
The change is written down at the top of the [README](../../README.md), in [progress.md](progress.md) and in
[architecture.md](../architecture.md). A spec you quietly ignore is no longer a spec.

### 4 · Plan small tasks with one owner per file

The coordinator split the work into tasks that take minutes, not hours. Each task owns a clear set of files, so four
agents can run at once without editing the same file. When an agent finished, the next task started right away
(prompt 3 in [prompts.md](prompts.md)). The **Agents** table in [progress.md](progress.md) shows the ownership.

### 5 · Write briefs, not wishes

Each sub-agent got a brief: there are 28 in [prompts.md](prompts.md), Part 2. The good ones share a shape:

```text
GOAL        one sentence: what exists when you are done
READ FIRST  the spec section, the files and contracts this task depends on
YOU OWN     the files you may create or edit (nothing else)
CONTRACT    names, signatures, data shapes other agents rely on
RULES       what must stay true (privacy, no network, no secrets, style)
DONE WHEN   exact commands that must pass: pytest ..., scenarios ..., eval --strict
REPORT      what to send back: files changed, results, open issues
```

### 6 · Contract first for the hard parts

For the agentic layer (round 3) the coordinator first wrote [agent-design.md](../agent-design.md): the graph's
nodes and edges, the state, the tool permissions, the guards and the confirm (human-in-the-loop) rule. Four agents
then built the tools, the graph, the UI page and the evals against that contract at the same time.
`docs/build_agent_doc.py` checks the docs against the compiled graph, so the contract cannot drift silently.

### 7 · Keep a tracker that everyone updates

[progress.md](progress.md) was asked for in prompt 2. It holds what is running, what is pending, what each agent
reported, and a timestamped log. It is the shared memory between agents and the developer, and it is why you can
read this build afterwards.

### 8 · Accept evidence, not claims

Nothing counted as done until a command proved it:

| Gate | Result at publication |
|---|---|
| pytest | 415 passed |
| Scripted scenarios (spec use cases, end to end) | 17/17 |
| Assistant eval, gated (`--strict`) | passed |
| Agent scenarios | 18/18, no human-in-the-loop violations |
| Agent eval | 38/38, every gate 1.0 |
| LangWatch simulated users with an LLM judge | 6/6 |
| MLflow | one trace per user action, with feedback scores |
| Headless browser check of every page | 8/8 |

The gates found real bugs that a demo click-through would have missed:

- a tracing call that silently logged nothing;
- "this Saturday" returning past events;
- the router sending follow-up questions to the wrong node.

The simulated users went from 3/6 to 6/6 through fixes to the agent, **without** changing the judge's criteria.
Fix the system, not the test.

### 9 · Ship like it is public

Before publishing:

1. gitleaks over the files and the history;
2. a `.gitignore` audit (runtime DBs, logs and `.venv` stay out);
3. CI on every push;
4. an MIT licence;
5. removal of local paths and course names.

The prompts in [prompts.md](prompts.md) went through the same scrub.

## What to take away

- **The spec is the steering wheel.** Short prompts work because the spec carries the detail.
- **Parallelism needs boundaries.** One owner per file, plus written contracts, lets several agents work at once.
- **Every claim needs a command.** If an agent says "done", the brief should already name the command that proves it.
- **Observability is part of the build.** Traces and logs made the bugs visible, from day one.
- **Write it down as you go.** The tracker and the prompts are what make the work teachable.

## Exercises

1. **Read before you run.** Pick one rule in [ideation.md](ideation.md) and find the code, test and scenario that
   enforce it.
2. **Write a brief.** Choose a feature the spec does not cover yet, for example a waitlist for full meetups. Write a brief for it with the
   template above, including the DONE WHEN commands.
3. **Change the spec, then the code.** Add one rule to the spec, such as a maximum meetup size. Ask an agent to put it
   in place and add a scenario. Check that the gates catch an implementation that breaks the rule.
4. **Break it on purpose.** Run the agent eval with failure injection (see [evaluation.md](../evaluation.md)) and
   follow the fallback in MLflow.
5. **Compare.** Read a round-1 brief and a round-3 brief in [prompts.md](prompts.md). What did the coordinator learn
   to state more precisely?
