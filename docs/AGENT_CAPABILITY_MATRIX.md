# Agent Capability Matrix

One page that answers "which agents can do what?" without reading Python
source. Everything here is derived from the runtime concepts in
`scripts/dontpanic_orchestrate/agent_surface.py` (capability booleans, worker
roles, `KNOWN_OPERATOR_AGENTS`), `executors.AGENT_REGISTRY` (the registered
executor list), and `scripts/dontpanic_orchestrate/invocation_context.py`
(the canonical agent-runtime universe, including operator surfaces such as
`opencode`).

The **live machine source of truth** is always:

```bash
dontpanic agent status           # human-readable classification
dontpanic agent status --json    # can_operate / can_be_dispatched / can_orchestrate
```

If this page and `agent status` ever disagree, `agent status` wins — and the
doc-drift guard (`doc_drift.py`, plan 2026-07-27-001 F002) fails the test
suite until this page is corrected.

## The three capability axes

DontPanic classifies every named agent on three **independent** booleans —
they are orthogonal axes, not a ladder:

| Axis | Meaning | Source of truth |
|---|---|---|
| `can_operate` | Can drive DontPanic by running its CLI commands: lock plans, approve gates, read guidance. Always true for any named agent. | Definition — any agent that can run the commands can operate |
| `can_be_dispatched` | Has a real executor registered in `executors.AGENT_REGISTRY`, so DontPanic can send it implement/audit work. | `AGENT_REGISTRY` membership |
| `can_orchestrate` | The harness can spawn sub-agents (e.g. Claude Code workflows). Reported only — DontPanic does not act on it. | `agent_surface.ORCHESTRATOR_CAPABLE_AGENTS` |

An agent with `can_operate=true` and `can_be_dispatched=false` is
**operator-only**: it should operate DontPanic, not configure itself as a
worker. `dontpanic agent register-worker` refuses such agents (exit code 3)
before writing any config.

## The matrix

| Agent | can_operate | can_be_dispatched | can_orchestrate | Notes |
|---|---|---|---|---|
| `claude` | yes | **yes** | yes | Claude Code CLI. Default auditor and goal auditor, and the implementer fallback; its harness can spawn sub-agents. |
| `codex` | yes | **yes** | no | Codex CLI. Dispatched only when chosen explicitly; not a default for any role. |
| `gemini` | yes | **yes** | no | Gemini CLI with API-key auth. Default implementer (`gemini-4-neon`); fails closed with the default `claude` auditor. Falls back to `claude` on transport failures only under the implementer fallback policy below. |
| `grok` | yes | no | no | Known operator-only runtime. Becomes a harness only when sandboxed tool-use is real (D002); the model id belongs in a model catalog, never in the registry. |
| `opencode` | yes | no | no | Operator / planning surface (D005). Runs the DontPanic CLI or MCP tools; see the [ECOSYSTEM caller table](./ECOSYSTEM.md#who-calls-dontpanic). |
| `cursor` | yes | no | no | Operator surface — IDE MCP client against `dontpanic mcp serve`. |
| `antigravity` | yes | no | no | Operator surface. |
| `aider` | yes | no | no | Operator surface. |
| `ollama` | yes | **yes** | no | Shipped as a capability-gated harness (F014): `ollama run <model>` chat dispatch, capabilities `non_interactive` only. May hold `auditor`/`goal_auditor`; **implementer is refused** (no file_edit/tool_use sandbox). Model tags are catalog data. |
| `openrouter` | yes | **yes** | no | Shipped as a capability-gated API harness (F014): chat completions with `OPENROUTER_API_KEY`, capabilities `non_interactive` only. May hold `auditor`/`goal_auditor`; **implementer is refused**. Model slugs are catalog data (D012). |

Any agent name **not** in this table still has `can_operate=true` and
`can_be_dispatched=false` — the classification is registry-driven, so an
unknown agent is operator-only by construction, never rejected from operating.

## Worker roles

Only agents with `can_be_dispatched=true` can hold a worker role. The three
role slots (`agent_surface.ROLES`) are:

| Role | What DontPanic sends it | Typical assignment today |
|---|---|---|
| `implementer` | Feature implementation from a locked plan | `gemini` (fallback to `claude` only with a different-vendor auditor or override) |
| `auditor` | Cross-vendor implementation audit of the implementer's work | `claude` |
| `goal_auditor` | Goal/experience audit: does the result serve the plan's stated goal? | `claude` |

Assigning a role to an operator-only agent (e.g. `roles.goal_auditor=grok`)
is refused — the role holder must be in the registry. Registration alone is
not enough either (F014): each harness declares capability flags, and the
role's requirements gate every path (legacy `roles.*` harness names, worker
profiles, `roles set`, and dispatch). Roles each registered harness may hold
at ship time:

| Harness | Declared capabilities | implementer | auditor | goal_auditor |
|---|---|---|---|---|
| `claude` | file_edit, tool_use, non_interactive | yes | yes | yes |
| `codex` | file_edit, tool_use, non_interactive | yes | yes | yes |
| `gemini` | file_edit, tool_use, non_interactive | yes | yes | yes |
| `ollama` | non_interactive | **refused** | yes | yes |
| `openrouter` | non_interactive | **refused** | yes | yes |

An audit-only harness earns the implementer slot only by proving a
`file_edit` + `tool_use` + `non_interactive` sandbox and updating its
declaration in `config.worker_profiles.HARNESS_CAPABILITIES` (mirrored on
the executor class). `dontpanic agent status` shows the effective per-role
assignment and each holder's classification.

## Default topology

```text
You
  ↓
OpenCode — operator and planning surface (runs the DontPanic CLI / MCP tools)
  ↓
DontPanic — plan lock, governance, volley, evidence, signoff
  ├── Gemini — implementer role (fails closed on default Claude auditor; falls back to Claude only with a different-vendor auditor or override)
  └── Claude — auditor and goal_auditor roles
  ↓
Human — approval, merge, deployment
```

Reading the topology against the matrix:

- **OpenCode** sits on the `can_operate` axis only: it plans, locks, and
  approves, and DontPanic never sends it work.
- **Gemini and Claude** carry `can_be_dispatched=true` and hold the default
  roles. Codex stays dispatchable when chosen explicitly. OpenRouter (needs
  `OPENROUTER_API_KEY`) and Ollama (needs the local `ollama` binary with a
  pulled model) are dispatchable audit-only harnesses — `auditor` /
  `goal_auditor` slots, `implementer` refused.
- **Implementer fallback policy:** with the default roles (implementer
  `gemini`, auditor `claude`), a Gemini failure **fails closed** and does not
  fall back to `claude`, so the same vendor never both writes and audits.
  Fallback from `gemini` to `claude` happens only when the configured auditor
  is a different vendor, judged by harness and model (for example `codex`), or
  when the operator sets `DONTPANIC_ALLOW_SAME_VENDOR_FALLBACK=1` in the process
  environment (the audit envelope records `same_vendor_override=true` and
  `same_vendor_audit=true`, and the audit cannot clear blocking findings or sign
  off without operator review). Fallback is also refused when the worktree
  changed or its state is unknown, on exit 41, and when the Gemini auth
  preflight refused.
- **Gemini auth:** a Python preflight computes the effective auth type twice
  before dispatch — once with the workspace `.gemini/settings.json` layer and
  once without it — and refuses unless both are `gemini-api-key`. Dispatch
  passes `--skip-trust` without injecting `GEMINI_CLI_TRUST_WORKSPACE`: with
  `--skip-trust` alone the CLI's first load is untrusted and ignores the
  workspace file, whereas a trusted folder (operator
  `GEMINI_CLI_TRUST_WORKSPACE`, `trustedFolders.json`, or folder-trust
  disabled) would apply it. The temporary system settings file DontPanic also
  passes is best-effort only, because installed Gemini CLI 0.72.0 loads a
  system settings file only when it is root-owned with root-owned,
  non-group/other-writable ancestors. A root-owned file at the CLI's system
  path is honored by the preflight.
- **The human gate** is unchanged in every variant: approval and merge stay
  with you.

**Worktree snapshot limits:** the worktree guard runs a full directory walk
twice per dispatch (before and after the subprocess), recording `HEAD` plus
`(path, size, st_mtime_ns)` for regular files and symlinks. Four blind spots
remain: (1) a same-size edit whose mtime is restored (`os.utime`) is not
detected; (2) `chmod` / mode-bit changes are not detected; (3) empty-directory
creation or deletion is not detected; and (4) `.git` internals other than
`HEAD` (index/staging, branches, config, hooks) are not detected — only `HEAD`
is read. These gaps are why the guard is described as "no detected change", not
proof of an untouched tree.

### External goal-audit attach

`dontpanic plan attach-goal-audit` is only for vendors **without** a
registered executor: external attach must never fabricate dispatched-shape
evidence for a dispatchable agent. Gemini now has an executor, so the attach
refuses it; use `dontpanic plan audit`. `dontpanic doctor --agent` reports
this.

## Vocabulary: harness vs model vs profile vs role

Track D of plan 2026-07-27-001 (phase D0) splits agent identity into **four
distinct concepts**: three storage layers, plus **role** as an assignment
overlay on top of them — so that new model versions never require a new
registry key:

```text
        ┌─ ROLE ASSIGNMENT (overlay, not a layer) ──────────────────┐
        │  implementer / auditor / goal_auditor                     │
        │  roles.<slot> → profile id; capability flags gate         │
        │  which roles a profile may hold                           │
        └───────────────────────────┬───────────────────────────────┘
                                    ▼

Layer 3  WORKER PROFILES  (operator config)     ← Buzz-like agent cards
         display_name + harness + model + allowed_roles + capability overrides

                    │ binds one of each ▼

Layer 2  MODEL CATALOG    (data + discovery)    ← high churn; never registry keys
         vendor ids | openrouter/… slugs | ollama tags | aliases (grok-latest → grok-4.5)

                                    ▼

Layer 1  HARNESS REGISTRY (code, stable, few)   ← today's AGENT_REGISTRY
         claude | codex | gemini | openrouter | ollama | …
         = how to invoke (argv, auth, sandbox, output parsing)
```

The four concepts, one by one:

1. **Harness** — the stable code adapter that knows how to invoke an agent
   runtime. `AGENT_REGISTRY` is the **harness adapter table**: its keys are
   harnesses (`claude`, `codex`, `gemini`, `openrouter`, `ollama` today), never
   model names. Dispatchability is earned by harness
   capabilities, not by what model runs behind the harness.
2. **Model** — data, not code: vendor model ids, `openrouter/…` slugs, Ollama
   tags, aliases. High churn; **a model id is a catalog entry, never a
   registry key**. Grok 4.5, the next Claude, or any OpenRouter OSS model
   arrive as catalog data — do not add model version strings to
   `AGENT_REGISTRY` (no Python change is involved in adopting a new model).
   Inspect the catalog with `dontpanic models list --harness <id>` and the
   alias table with `dontpanic models aliases` — see [Model catalog &
   aliases](./CONFIGURATION.md#model-catalog--aliases-dontpanic-models).
3. **Worker profile** — operator config binding a display name + harness +
   model + allowed roles (+ optional capability overrides). Profiles are the
   Buzz-style agent cards of D2 (`worker_profiles.<id>`, managed with
   `dontpanic workers add|set|list|show`); legacy config naming harnesses
   directly stays valid. Optionally (D5/C6, off by default), buzz.json
   `agent_bindings` maps a Buzz agent id or display name to a profile id so
   status surfaces (`dontpanic workers buzz-bindings`) can show
   **Buzz agent → profile → harness + model** without duplicating model
   selection outside the profile. Bindings are display-only: Buzz stays
   the membership/UX surface, DontPanic roles/profiles stay the dispatch
   authority — a binding never confers dispatch (a Buzz name that happens
   to equal a profile id dispatches via the profile table, never via the
   binding), an unbound agent gains nothing, and Buzz-initiated runs
   still require the confirm-gated caller
   (`examples/buzz-caller/README.md`).
4. **Role** — the slot a profile (or, today, a harness) holds:
   `implementer`, `auditor`, `goal_auditor` (see [Worker
   roles](#worker-roles)). **Capability flags gate which roles a
   harness/profile may hold** — `implementer` requires `file_edit` +
   `tool_use` + `non_interactive`; a read-only or interactive-only harness
   can at most hold audit-style roles.

**Legacy shorthand:** `roles.implementer: "claude"` in existing config names
a registry key directly. Under the Track D vocabulary, read it as shorthand
for *the default `claude_cli` worker profile* (harness `claude`, vendor
default model, all roles allowed). Legacy strings stay valid; profile ids
become an alternative, not a migration burden.

This page tracks the harness layer. Rows relax automatically as harnesses
land: the doc-drift guard reads `sorted(AGENT_REGISTRY.keys())` at test time,
so a newly registered harness makes honest wording *required*, not optional.

## Pointers

- [`README.md`](../README.md) — onboarding and the operator-vs-worker split
- [`docs/ECOSYSTEM.md`](./ECOSYSTEM.md) — who calls DontPanic (caller table, including OpenCode)
- `dontpanic agent brief` — the generated operating brief
- `dontpanic agent status --json` — machine-readable capability payload
