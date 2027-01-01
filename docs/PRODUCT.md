# DontPanic — In Plain English

> The safety layer between “the agent says it’s done” and “you merge it.”

DontPanic turns well-developed software plans into reviewed, tested,
commit-ready patches. Operate it directly or delegate administration to an
optional operator agent that keeps an authorized plan moving autonomously.

You start with a goal:

- "Build this feature."
- "Catch Android up to the iOS app."
- "Diagnose why this production system is broken."
- "Turn this PRD into implementation work."
- "Audit this platform and fix the gaps."

DontPanic does not immediately let an agent start coding.

You or your planning agent investigates the request and authors the plan.
The plan names the outcome, acceptance criteria, scope, environment, required
proof, and execution limits. DontPanic validates and locks that contract;
it does not provide a general natural-language brief-to-plan service.

There are narrower planning capabilities: `dontpanic config inventory
--setup-plan --format json` emits a setup/update plan skeleton from incomplete
configuration. The internal design-review loop can also revise an existing
feature decomposition when supplied a planner executor; the current `plan lock`
CLI invokes it with an auditor only. Neither is a general research-and-drafting
entry point for a new product request.

Only after the human approves the plan does DontPanic dispatch agents.

That approval can authorize continued implementation, correction, review, and
verification across the plan. An operator such as Grok Bot can manage those
steps without routine human intervention, returning for reserved decisions or
blockers it cannot resolve within the authorization. Grok Bot is optional;
other CLI/MCP callers can serve the same role. See
[autonomous operation](./AGENT_QUICKSTART.md#autonomous-operation).

One agent implements. Another (different vendor) audits. DontPanic tracks
findings, evidence, tests, gates, decisions, and signoff.

The point is simple:

> AI agents can write code. DontPanic makes the work trustworthy enough to
> ship.

The ten-word positioning:

> **OpenClaw helps agents do things across your digital life. DontPanic
> helps agents ship software safely.**

---

## What DontPanic Is

DontPanic is **the verified software-delivery layer** — the tool that
turns approved plans into reviewed, tested, commit-ready patches by
running plan-locked, cross-vendor adversarial agent volleys with human
gates and evidence trails.

DontPanic is **not** a personal-agent runtime. It does not own messaging
channels, mobile presence, chat surfaces, plugin marketplaces, or a
hosted control plane. Mature systems already solve those problems —
[OpenClaw](https://github.com/openclaw/openclaw),
[Claude Code](https://claude.com/claude-code),
[Codex CLI](https://github.com/openai/codex),
Cursor, Claude-managed agents — and DontPanic is designed to be **called
by** those systems, not to replace them. See
[`ECOSYSTEM.md`](./ECOSYSTEM.md) for the caller-pattern recipes.

DontPanic is the layer that coordinates plans, agents, memory, skills,
gates, evidence, and commits across many projects.

It can manage:

- one repo or many repos
- new projects created by DontPanic
- existing messy projects
- mobile apps
- web apps
- backend systems
- production incidents
- cross-platform parity work
- platform audits
- feature development
- root-cause investigations

Install DontPanic once. Register projects. Author and authorize the plan.
DontPanic dispatches, verifies, audits, and packages evidence. Operate the
workflow yourself or delegate its administration to an operator agent.

---

## Who Uses DontPanic

1. **A developer** — wants AI help, but does not want to blindly trust
   whatever Claude, Codex, Cursor, or another agent says is done.
2. **A founder or product-builder** — has product ideas, PRDs, bugs, and
   half-built systems; needs them turned into real implementation plans
   and verified patches.
3. **An AI coding agent** — Claude Code, Codex CLI, Cursor,
   OpenClaw-hosted skills, Clawdbot-style agents, or custom
   Claude-managed agents need a clear way to discover DontPanic, install
   it, configure it, and call it. DontPanic exposes a CLI plus (Phase B)
   a thin MCP surface; the agent's runtime owns chat / scheduling /
   reach.
4. **A remote operator** — triggers DontPanic from Claude, ChatGPT,
   OpenClaw, Clawdbot, or another managed-agent surface through that
   system's existing remote infrastructure. DontPanic ships no custom
   daemon — the caller's runtime carries the remote burden.
5. **Future non-technical users** — a UI may make this accessible to
   non-technical users later. That is not the first product.

---

## The Core Workflow

**1. Register a project**

```
dontpanic projects add spindine ~/GitHub/SpinDineSwift
```

**2. Author a plan directory**

Phase C intake (`dontpanic intake prd|issue|…`) is being built, and no
command runs it yet. DontPanic does not turn a brief into a draft plan
today. A new operator authors `docs/plans/<id>/` (or copies
`examples/plans/hello-dontpanic`) and locks it:

```
dontpanic plan lock docs/plans/<plan-id>/
```

See [`AUTHORING_PLANS.md`](./AUTHORING_PLANS.md) and the README
60-second start. Messy PRD / issue text stays with the operator.

**3. Sufficiency is checked at the plan lock**

`dontpanic plan lock` is the gate. If the plan is not complete enough,
lock refuses. The [intake check](#what-sufficient-enough-means) that asks
for missing facts before a plan exists is built as a library and has no
command yet. It will come before the lock, not replace it.

**4. Human approves**

No implementation starts until the human approves the plan.

**5. Agents execute**

- primary agent implements
- auditor agent (different vendor) reviews
- DontPanic records evidence
- gates pause when human approval is needed
- signoff happens only when acceptance is met

---

## Why This Matters

**Normal AI coding flow:**

> Ask agent → agent edits → agent says done → you hope it is right.

**DontPanic flow:**

> You or your agent researches and plans → human authorization → implementer →
> auditor → tests → evidence → signoff → commit-ready patch.

That is the difference.

DontPanic does not assume agents are reliable. It assumes agents are useful
but need structure.

---

## What Makes DontPanic Different

**Plan-first.** Agents do not start with vibes. Work is locked into a
plan with acceptance criteria.

**Operator-driven.** Your planning agent can investigate an unclear request
before writing the contract. Once authorized, an operator can manage the plan
through implementation, review, correction, and verification.

**Multi-agent verification.** One model does not grade itself. An
implementer and auditor work against the same contract.

**Local-first.** DontPanic runs where your repos live. It uses the tools
you already have.

**Project-aware.** Each repo can have its own tests, protected paths,
agents, gates, standards, and deployment rules.

**Evidence-backed.** Every decision, finding, audit, test result, and
signoff is saved.

**Adapter-aware.** DontPanic can use external tools as evidence sources
when they fit the contract. The planned Printing Press adapter work
credits [CLI Printing Press](https://github.com/mvanhorn/cli-printing-press)
and the [Printing Press Library](https://github.com/mvanhorn/printing-press-library)
for the agent-native CLI/MCP pattern: compact structured output, dry-run
flows, typed exits, local caches, and generated service adapters. DontPanic
does not own that project; it owns the allowlist, provenance, redaction,
evidence normalization, and signoff rules around any adapter it uses.

**Governed recursion.** If work needs a child plan, DontPanic bounds it
with depth limits, cycle checks, child charters, return conditions, and
human re-entry.

---

## Important Product Principle

**DontPanic should not fake certainty.**

If a user gives it:

> "Build the creator hub."

DontPanic should not immediately code.

It should ask:

- What is the creator hub?
- Who uses it?
- What is MVP?
- What is out of scope?
- What product references exist?
- What tests or QA evidence are required?
- Is this new functionality or parity with another app?
- Is there production data involved?

The human or planning agent researches and drafts the plan. If information is
missing, the caller resolves it before `dontpanic plan lock`.

That is the product discipline.

---

## What "Sufficient Enough" Means

DontPanic can start planning when the request states these eight things:

- **project**: the project or repository the work belongs to
- **desired outcome**: what is true for the user or operator when the work is done
- **target surface**: the app, screen, API, command or system that changes
- **constraints**: limits the work must respect, such as time, technology, privacy or cost, or that there are none
- **acceptance criteria**: checks that tell done from not done
- **risk level**: how bad a mistake would be, and whether production data, money or security is involved
- **evidence needed**: the proof required before sign-off, such as tests, screenshots or logs
- **what is out of scope**: what this work must not include

Each type of request needs a few more.

**For a PRD, sufficient also means:**

- **user / persona**: who will use it
- **problem**: what goes wrong or is not possible for that user today
- **desired behavior**: what the user can do and how the product responds
- **MVP or parity claim**: what the first release includes, or which product it must match
- **acceptance examples**: at least one concrete situation with its expected result
- **UX references if user-facing**: designs, screens or products to follow
- **rollout constraints**: who gets it and when, or that there are no restrictions

**For a production issue, sufficient also means:**

- **symptom**: what actually happens
- **expected behavior**: what should happen instead
- **environment**: where it happens: production, staging or local, with version or device if known
- **logs / examples**: an error message, a log excerpt or an example that shows it
- **blast radius**: who and what is affected
- **urgency**: how soon it must be fixed
- **permission to inspect relevant data / logs**: which data and logs may be read, or that none may be

**For a feature request, sufficient also means:**

- **users**: who will use it
- **user journey**: the steps the user takes from start to result
- **a test for each requested behavior**: every requested behavior, each with what to do and what must happen
- **limits**: what the feature allows and refuses, such as sizes, counts or permissions, or that there are none
- **dependencies**: the services, data or other work it relies on, or that there are none

**For parity work, sufficient also means:**

- **source platform**: the platform to match
- **target platform**: the platform that must catch up
- **parity dimensions**: what must match, such as features, data, layout or performance
- **acceptable differences**: what may differ, or that nothing may
- **priority flows**: the user flows to match first
- **QA evidence**: the proof to collect from both platforms for each flow

### How the intake check uses this list

`intake/sufficiency.py` gives the request and its list to a read-only model, the
one that audits your plans. No command calls it yet. The result is one of three:

- **Ready.** Every item is stated. Planning can start. Nothing is locked,
  approved or run; `dontpanic plan lock` still audits the finished plan.
- **Questions.** One for each item that is missing, contradictory or not shown.
- **Stopped.** With the reason, and the items that are still open.

**The model cannot fill in facts.** An item counts as stated only if the model
quotes the request, the project facts, the evidence or your answers, and the
quote is really there. You see the sentence it came from. This proves that the
words exist, not that the model read them correctly, so check the sentences.
Guesses from project discovery and sources that could not be read never count.
If two statements disagree, you are asked which one is right, whatever you answered
before.

**Each disagreement is a question of its own.** Two documents, and even the same two
sentences, can disagree about several things: whether logs may be read, and whether they
hold personal data. The question says which one it is about, and only your answer to it
settles it. It stays the same question until then, however the model words it later. If a
document says more than that, you see it beside the question as "Not decided here". Your
answer neither accepts nor rejects it.

**Planning does not start on a guess.** Such a question is settled when you pick a side in
the form it asks for and say nothing else: "1 is right.", "Both are right." or "Neither is
right." Any other answer leaves it open, and you are asked again, because a remark could
take the choice back or narrow it down.

- The fact is what the side you picked states, not your choice by itself. A source that
  could not be read states nothing, so you cannot pick it.
- If neither side is right, state what holds instead. You can reuse the documents’ words.
  Once the model cites your replacement for this disagreement, the checker keeps your full
  answer. The model can also point to independent evidence for that same disagreement.
- A decision about a specific subject takes precedence over a choice between documents.
- When one answer accepts a sentence and another rejects it, you get a separate
  question for each such sentence in the same round. This also applies to passages
  cited separately from a rejected document. Answering one leaves the others open.
- To keep a sentence, reply "1 is right." or repeat it. You can also state what
  holds in full. For a reply in your own words, the model must identify a
  confirmation or a replacement for that specific sentence. A confirmation keeps
  the original rule. A replacement needs a citation to your answer. If the model
  leaves the decision open, the checker asks again within the remaining budget.
- Rejecting an entire document can discard restrictions it contains. If you need to keep
  only some of its rules, choose "Neither is right." and include them in your replacement.

You can change your mind, also in the answer to another question. For each decision the
model has to say whether anything you said later takes it back; if so, you are asked again.
It can misjudge that, so to be sure, answer the question itself again.

**It stops instead of asking forever.** Every model call is counted, including
failed ones. There is no next call when:

- the model's token or spend limit is reached, or one more call could pass it
- the caller did not reserve what one call can use at most
- no such limit is set, or the model does not report what it uses. Local Ollama
  models report nothing today, so they are refused rather than counted as free
- all rounds are used (4 unless set otherwise)
- a question was asked twice and is still open, however it was worded, or
  nothing new was added. "Which one is right" and "what holds instead" are two questions
- the last call failed

If the plan itself is insufficient, `dontpanic plan lock` refuses. You or the
planning agent can resolve the missing information with:

- clarification questions, or
- a research plan, or
- a root-cause investigation plan.

---

## Revised Product Summary

DontPanic coordinates implementation, independent review, and evidence for
approved software plans across multiple projects.

You or an operator agent supplies the plan and manages progress. DontPanic
dispatches workers, audits their work, collects evidence, and pauses at
configured gates. Production reliability depends on the acceptance criteria,
independent review, actual proof, and release decisions in that workflow.

It does not replace developers.

It makes AI coding agents safe enough to use on serious software.

---

## See Also

- [`ECOSYSTEM.md`](./ECOSYSTEM.md) — DontPanic's place in the agent
  ecosystem: who calls DontPanic (OpenClaw, Claude Code, Codex CLI,
  Cursor, Claude-managed agents, MCP clients), what DontPanic is *not*
  trying to be, and a concrete OpenClaw-as-caller integration recipe.
- [`PLATFORM.md`](./PLATFORM.md) — the architectural thesis (5 layers,
  stakeholders, design consequences).
- [`ROADMAP.md`](./ROADMAP.md) — the phased build plan that turns the
  current substrate into the global tool described here.
- [`CONFIGURATION.md`](./CONFIGURATION.md) — every operator-facing knob
  in one place: agents/models, notification sinks, quota caps, breakers,
  per-project config, and agent-discovery surfaces.
