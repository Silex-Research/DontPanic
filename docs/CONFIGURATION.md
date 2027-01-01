# DontPanic Configuration

> Everything you can configure, where the knobs live, and how a human or
> agent can discover what's available in 30 seconds.

This document is the operator-facing inventory. For the architectural why,
see [`PLATFORM.md`](./PLATFORM.md). For the long-form roadmap, see
[`ROADMAP.md`](./ROADMAP.md). For the recommended **setup order across
optional layers**, see [`GETTING_STARTED.md` § Setup tracks](./GETTING_STARTED.md#setup-tracks--pick-yours).

## Setup order (the short version)

Each layer assumes the one above is already in place — don't skip ahead:

1. **DontPanic core** (required) — `pipx install`, register a project, then
   `dontpanic capabilities status` to check readiness. `dontpanic doctor` needs a
   source checkout; from a pipx install it exits 2 and says so.
2. **Notification sink** (optional) — pick one of three:
   - **Direct Discord webhook** (zero-config, no broker needed): set `DONTPANIC_DISCORD_WEBHOOK_URL` or `~/.dontpanic/discord.json`. Receive-only; you respond from terminal. Best for solo dev who doesn't run a chat or hosted-agent runtime.
   - **OpenClaw broker** (multi-channel chat: Discord/Telegram/WhatsApp): see plan `2026-05-03-002` F006. Skip the direct webhook — point DontPanic at OpenClaw's local receiver, OR have OpenClaw watch `INBOX.md`.
   - **Claude.ai managed-agent broker** (cloud dispatch + dashboard/email surfaces): the managed agent reads DontPanic state via MCP polling or `INBOX.md` watching, surfaces blockers in Claude.ai's UI, and approves via MCP `approve_gate`. Same pattern, different runtime.
   - **No broker, interactive only**: if you're using Claude Code, Cursor, Codex CLI, or Continue at the keyboard, skip notifications entirely. The agent reads DontPanic state via MCP during your active session — there's nowhere to "notify" you that you aren't already.
3. **Per-project tuning** (optional) — `<repo>/.dontpanic/dontpanic.json` overrides global agents, tier, plans_dir.
4. **Quota caps** (optional) — `~/.dontpanic/quota_caps.json` for per-vendor weekly token caps.

The architectural invariant: any MCP-aware runtime can be the broker. DontPanic
ships only the direct Discord webhook because it's the no-broker zero-config
case. Telegram, WhatsApp, Slack, hosted-agent dashboards, and email are all
intentionally **not** built into DontPanic — the broker absorbs that domain.

### Dataflow per track (visual)

```
TRACK 1 — Solo dev, terminal only
─────────────────────────────────
   ┌──────────┐                        ┌─────────┐
   │ DontPanic│ ──── INBOX.md ─────►   │Operator │
   │  volley  │ ──── stderr   ─────►   │(at term)│
   └──────────┘                        └─────────┘
   • Operator reads stderr / INBOX during volley
   • Approves via:  dontpanic approve <plan> <gate>


TRACK 2 — Solo dev + Discord webhook (no broker)
──────────────────────────────────────────────────
   ┌──────────┐                  ┌──────────┐         ┌─────────┐
   │ DontPanic│ ──webhook POST►  │ Discord  │ ──────► │Operator │
   │  volley  │   (receive-only) │ channel  │         │(reads)  │
   │          │                  └──────────┘         └─────────┘
   │          │                                            │
   │          │◄───────── dontpanic approve ───────────────┘
   └──────────┘                  (operator runs command in terminal)
   • DontPanic → Discord = outbound only
   • Approvals = terminal-only (no inbound from Discord)


TRACK 3a — OpenClaw broker (multi-channel, bidirectional)
──────────────────────────────────────────────────────────
   ┌──────────┐                  ┌──────────────┐
   │ DontPanic│ ─event stream──► │ OpenClaw     │
   │  volley  │  (INBOX.md       │ broker skill │
   │          │   watcher OR     │              │
   │          │   local webhook) │  routing     │
   │          │                  │  policy      │
   │          │                  └──────┬───────┘
   │          │                         │
   │          │                ┌────────┼────────┐
   │          │                ▼        ▼        ▼
   │          │             Discord  Telegram WhatsApp
   │          │                ▲        ▲        ▲
   │          │                │        │        │
   │          │                └────────┴────────┘
   │          │                         │
   │          │                ┌────────┴────────┐
   │          │◄── MCP call ── │ Operator-typed  │
   │          │   (approve_gate│ command in any  │
   │          │    / dispatch  │ channel         │
   │          │    / status)   └─────────────────┘
   └──────────┘
   • Per-channel routing in OpenClaw policy (severity → channel set)
   • Owner-only state changes gated to Telegram private DM


TRACK 3b — Claude.ai managed-agent broker (hosted)
────────────────────────────────────────────────────
   ┌──────────┐                  ┌────────────────┐
   │ DontPanic│ ─event stream──► │ Claude.ai      │
   │  volley  │  (MCP polling    │ managed agent  │
   │          │   OR file watch) │                │
   │          │                  └───────┬────────┘
   │          │                          │
   │          │                  ┌───────▼────────┐
   │          │                  │ Claude.ai chat │
   │          │                  │ + dashboard +  │
   │          │                  │ email surfaces │
   │          │                  └───────┬────────┘
   │          │                          ▲
   │          │                          │
   │          │◄── MCP call ── (operator approves via Claude.ai chat)
   └──────────┘
   • No Discord/Telegram/WhatsApp involved
   • Anthropic owns the notification surface


TRACK 3c — Interactive IDE/CLI (Claude Code, Cursor, Codex CLI)
───────────────────────────────────────────────────────────────
   ┌──────────┐                  ┌────────────────┐
   │ DontPanic│ ◄── MCP ───────► │ IDE/CLI agent  │
   │  volley  │   (live during   │ in operator's  │
   │          │    session)      │ active session │
   └──────────┘                  └────────────────┘
   • No notifications — operator already at keyboard
   • Agent reads state, surfaces via IDE/terminal UI
```

**Common shape:** DontPanic emits events through its single MCP/webhook
surface; the broker (or interactive runtime) absorbs that surface and shapes it
for the operator. DontPanic doesn't grow per-channel knowledge; brokers don't
duplicate volley orchestration.

## What's available — at a glance

| Surface | Default | Configurable | Reference |
|---|---|---|---|
| **Agents (harnesses)** | `claude`, `codex` | Yes — harness registry | [Agents](#agents-harnesses) |
| **Implementer/auditor pair** | `claude` impl + `codex` aud | Per-plan or global | [Agent pairing](#agent-pairing) |
| **Notification sinks** | terminal (macOS) | Discord webhook, status webhook (optional) | [Notifications](#notifications) |
| **Quota awareness** | per-vendor weekly caps | `~/.dontpanic/quota_caps.json` | [Quota](#quota--caps) |
| **Circuit breakers** | 8 kinds, all on | Cleared via `dontpanic approve` | [Breakers](#circuit-breakers) |
| **Project registry** | `~/.dontpanic/projects.json` | `dontpanic projects add` | [Projects](#project-registry) |
| **Per-project config** | `<repo>/.dontpanic/dontpanic.json` | Hand-edit per project | [Per-project](#per-project-config) |
| **Plan validation** | agent-conventions v1.x schemas | Schemas live in `claude/shared/schemas/` | [Plans](#plans) |
| **Run mode** | autonomous | `interactive` or `--mode=...` | [Run mode](#run-mode) |

## Quick start — everything in one config

A minimal `~/.dontpanic/config.json` covers the global knobs:

```json
{
  "agents": { "default_implementer": "claude", "default_auditor": "codex" },
  "tier": "trivial",
  "notification_level": "normal"
}
```

A minimal `~/.dontpanic/discord.json` enables Discord:

```json
{ "webhook_url": "https://discord.com/api/webhooks/<id>/<token>" }
```

A minimal `<repo>/.dontpanic/dontpanic.json` for a project that overrides
the global agent pair:

```json
{ "agents": { "implementer": "claude", "auditor": "codex" } }
```

The rest of this document explains each knob.

---

## Agents (harnesses)

The supervisor dispatches **two cross-vendor agents per volley** — one
implementer, one auditor (per plan 2026-04-19-001 F005 and the cross-vendor
adversarial design).

The names here are **harnesses**, not models: a harness is the stable code
adapter that knows how to invoke an agent runtime (argv, auth, sandbox,
output parsing). Which model runs behind a harness is a separate,
data-level concern — see the [vocabulary
section](./AGENT_CAPABILITY_MATRIX.md#vocabulary-harness-vs-model-vs-profile-vs-role)
of the capability matrix.

**Currently registered harnesses:**

| Harness | Vendor | Surface | Roles |
|---|---|---|---|
| `claude` | Anthropic | Claude Code CLI | coding (implementer / auditor / goal_auditor) |
| `codex` | OpenAI | Codex CLI | coding (implementer / auditor / goal_auditor) |
| `openrouter` | OpenRouter | Chat completions API (`OPENROUTER_API_KEY`) | **audit-only** (`auditor` / `goal_auditor`; implementer refused — no file_edit/tool_use) |
| `ollama` | Local Ollama | `ollama run <model>` CLI | **audit-only** (`auditor` / `goal_auditor`; implementer refused — no file_edit/tool_use) |

These are the names used throughout `agents_required:` in plan frontmatter
and `--implementer / --auditor` flags on `dontpanic dispatch`. Role
eligibility is capability-gated per harness (see
`config/worker_profiles.HARNESS_CAPABILITIES`). The canonical source of
truth is `scripts/dontpanic_orchestrate/executors/__init__.py`
(`AGENT_REGISTRY`); `dontpanic agent status` reports live availability.

> **Adding a harness** (a new way to *invoke* an agent runtime — e.g. a
> planned `gemini_cli` executor once non-interactive smoke is proven): drop
> a new executor class under `scripts/dontpanic_orchestrate/executors/`
> extending `BaseExecutor`, register it in `AGENT_REGISTRY`, declare
> capability flags, and add a quota_caps entry. No agent-conventions
> schema bump required. `openrouter` and `ollama` already ship as
> audit-only harnesses (F014); only `gemini_cli` remains planned.

**Adopting a new model** (the next Claude release, an OpenRouter OSS
slug, an Ollama tag, or any other vendor model id) is **not** a registry
change: model ids are catalog data configured on a worker profile, never
`AGENT_REGISTRY` keys. Never add a model version string to the registry —
no Python change is involved in switching models behind an existing
harness.

### Model catalog & aliases (`dontpanic models`)

The model catalog is **data, not registry keys** (plan 2026-07-27-001 F015,
Track D4). Two subcommands expose it:

```bash
# What models does a harness know about?
dontpanic models list --harness ollama       # live `ollama list`
dontpanic models list --harness openrouter   # 24h on-disk cache; --refresh to refetch
dontpanic models list --harness claude       # documented pass-through (no discovery surface)

# The merged alias table (global config overlaid by project config)
dontpanic models aliases [--project NAME]
```

Discovery is offline-safe: the OpenRouter catalog is cached under
`~/.dontpanic/cache/models/` and served (marked stale) when the network is
unavailable; harnesses without a discovery surface report **pass-through**
rather than failing. Exit codes: `0` success or pass-through, `1` catalog
unavailable, `2` unknown harness.

`model_aliases` maps short names to vendor model ids and lives in
`~/.dontpanic/config.json` and/or `<project>/.dontpanic/dontpanic.json`
(project wins per key):

```json
{ "model_aliases": { "sonnet": "claude-sonnet-5" } }
```

Aliases resolve **single-hop** (alias → vendor id, never alias → alias) at
dispatch time, wherever a worker profile or role sets a model. Freeform model
strings are always allowed — no code change to adopt a new model. `dontpanic
doctor` distinguishes the failure modes: a configured model that is merely
*unknown* to the catalog is a WARN; a model the harness *rejects* is a FAIL.

### Agent pairing

The supervisor's two-agent assignment resolves in this order at dispatch:

1. **Plan frontmatter** — `agents_required: [<impl>, <aud>]` if the plan
   names them.
2. **CLI flags** — `--implementer <agent> --auditor <agent>` overrides the plan.
3. **Per-project config** — `<repo>/.dontpanic/dontpanic.json` →
   `agents.implementer` / `agents.auditor`.
4. **Global config** — `~/.dontpanic/config.json` →
   `agents.default_implementer` / `agents.default_auditor`.
5. **Hardcoded fallback** — `claude` impl + `codex` aud.

The cross-vendor invariant is policy: **no plan should pair the same
vendor with itself** (auditor blindness — the same model that wrote the
diff is the worst possible reviewer). The supervisor refuses
same-vendor pairings unless explicitly overridden via D006-style
operator decision.

---

## Notifications

No sink is required. The durable record is always
`<plan_dir>/INBOX.md` — the sinks are live signals.

### Terminal (macOS)

`terminal-notifier` if installed. macOS-only. Silent on Linux/CI.

| Knob | Where | Effect |
|---|---|---|
| `JARVIS_NOTIFY_DISABLE=1` | env | Silences ALL sinks |

### Discord (cross-machine)

Posts the same events to a Discord webhook. Modern brand wins on
conflict; legacy `JARVIS_*` env vars stay readable.

| Knob | Where | Effect |
|---|---|---|
| `DONTPANIC_DISCORD_WEBHOOK_URL` | env | Modern: webhook URL |
| `JARVIS_DISCORD_WEBHOOK_URL` | env | Legacy fallback |
| `~/.dontpanic/discord.json` `webhook_url` | file | Modern: webhook URL |
| `~/.jarvis/discord.json` `webhook_url` | file | Legacy fallback |
| `DONTPANIC_DISCORD_DISABLE=1` | env | Discord-only kill switch |
| `JARVIS_DISCORD_DISABLE=1` | env | Legacy Discord kill switch |
| `DONTPANIC_NOTIFY_LEVEL` | env | `quiet` / `normal` / `verbose` |
| `JARVIS_NOTIFY_LEVEL` | env | Legacy notify level |

**Level matrix:**

- `quiet` — escalation events only (cap hit, breaker tripped, calibration
  required).
- `normal` (default) — escalation + action_required + plan-boundary kinds
  (`volley_start`, `volley_terminal`, `signoff`).
- `verbose` — every event.

**Emit points (which events Discord sees):** volley_start, gate_paused,
breaker_tripped, signoff, calibration_required. Each one writes to
INBOX.md FIRST, then fires the sinks. If Discord is silent, the durable
record is unaffected.

**Security:** webhook URLs never appear in committed code. The pattern
`https://discord(app)?.com/api/webhooks/<id>/<token>` is in
`scripts/sanitization_check.py` so any accidental commit fails the
preflight.

### Status webhook (your own receiver)

Posts JSON to one URL when a plan pauses on a gate and when a feature is
signed off, so a program can react without polling `dontpanic status`. It is
off by default.

| Knob | Where | Effect |
|---|---|---|
| `DONTPANIC_STATUS_WEBHOOK_FILE` | env | Absolute path to the receiver configuration. Unset means off |
| `DONTPANIC_STATUS_WEBHOOK_DISABLE=1` | env | Silences the status webhook |
| `JARVIS_NOTIFY_DISABLE=1` | env | Silences all sinks |
| `DONTPANIC_NOTIFY_LEVEL` | env | `normal` and `verbose` send both events. `quiet` sends neither |

Create a regular file outside the repository, for example
`~/.dontpanic/status_webhook.json`. Use a private parent directory (mode
`0700`) and owner-only file permissions (`0600`). Keep the UTF-8 JSON within
16 KiB. Replace this example with your authorized receiver address.

```json
{"webhook_url": "https://receiver.example/hooks/example-token"}
```

Export only the path. The path itself must contain no credential.

```bash
export DONTPANIC_STATUS_WEBHOOK_FILE="$HOME/.dontpanic/status_webhook.json"
```

DontPanic never discovers this file automatically. The sender reads it once
per eligible event, so replacing the file or changing the reference takes
effect on the next event. All attempts for one event use the same address.
An unreadable or invalid file produces one diagnostic without the path or URL.

**What is sent:** `gate_paused` and `signoff_complete`, with the plan ID, the
feature ID, the time, and the stage and gate names or the final status. Titles,
descriptions, commands, file paths, target environments and projects are never
sent. Plan IDs are sent as written, so keep names out of them that the receiver
must not see. The exact fields and what the receiver has to do are in
[ECOSYSTEM.md § Status webhook receiver](./ECOSYSTEM.md#status-webhook-receiver).

`dontpanic finalize` sends one feature-scoped `signoff_complete` when it
repairs a missing signoff and finishes updating the feature. A refusal, a
repeat with no work left, or a correction to `features.json` using an existing
signoff sends nothing. Repeating the command does not retry a missed delivery.

**What is not sent:** volleys that end without a signoff, breaker trips (the
next dispatch that stops at the breaker's gate is sent), and features you
close yourself with `dontpanic close`. `dontpanic smoke` sends nothing.

**Delivery** uses at most three attempts with a 3-second socket timeout.
The 10-second overall deadline includes reading the file and waiting between
attempts. Connection errors, timeouts, HTTP 408, 429
and 5xx are retried after 0.5 and then 1 second; a `Retry-After` header is not
used. Any other answer, redirects included, ends the delivery. Nothing is sent
once the 10 seconds are over, even when the connection is ready just after that,
and a missed event is not sent later. It never changes the result of the work:
DontPanic prints one `[notify_webhook]` line on stderr. Check INBOX.md for
supervisor events. For `dontpanic finalize`, check the signoff path printed
by the command and the feature in `features.json`.

**Security:** treat the URL as a secret. DontPanic never prints it. Use `https`
unless the receiver runs on the same machine. A URL with a user name or
password in it is refused; put a token in the path instead. Before you point it
at a receiver someone else operates, get their agreement on the URL and on the
fields it will receive.

Remove any old exports of the receiver URL from your shell, service and CI
settings. Keep the URL out of project files, command arguments and environment
variables. Child processes can inherit the file path. A nested DontPanic run,
including one in the dashboard terminal, may therefore send its own events.
Set `DONTPANIC_STATUS_WEBHOOK_DISABLE=1` for that run to silence the webhook
or `JARVIS_NOTIFY_DISABLE=1` to silence all notifications. A program running
under your account can still open files that you can read.

---

## Quota & caps

Every dispatch checks weekly token usage against per-vendor caps.

| Surface | Path | Notes |
|---|---|---|
| Per-vendor caps | `~/.dontpanic/quota_caps.json` | `{claude: {weekly: ...}}`; tier-aware |
| Live quota state | `~/.dontpanic/quota_state.json` | Updated by `dontpanic quota-check` |
| Calibration sample | `~/.dontpanic/quota_state.json` `claude.calibration` | Run `dontpanic calibrate-claude --window weekly --dashboard-pct N` |

| Env knob | Effect |
|---|---|
| `JARVIS_QUOTA_ENFORCE=hard` | Halt at threshold (vs default `soft` warn) |
| `JARVIS_QUOTA_DEFER_THRESHOLD=80` | Override default 90% defer threshold |
| `JARVIS_QUOTA_STATE_PATH=...` | Test isolation |
| `JARVIS_QUOTA_CAPS_PATH=...` | Test isolation |

A volley near the cap fires `breaker:budget_ceiling` — operator clears
via `dontpanic approve <plan> breaker:budget_ceiling` after either
calibrating or topping up.

---

## Circuit breakers

Eight kinds. Six fall through the pause-for-approval flow; the **global
breaker** is hard stop (24h window, no operator clearance).

| Breaker | Trips when | Approval needed |
|---|---|---|
| `iteration_cap` | `max_iterations` reached without signoff | Yes |
| `budget_ceiling` | Per-agent quota cap exceeded | Yes |
| `wall_clock` | Volley exceeds wall-clock budget | Yes |
| `no_progress` | Auditor verdict unchanged across rounds | Yes |
| `diminishing_returns` | Findings reduction stalled | Yes |
| `convergence_collapse` | Same finding signature recurring | Yes |
| `environmental_blocker` | Round-0 env-only auditor finding | Yes |
| `global_circuit_breaker` | 3 hard cap-hits in 24h across plans | **No — hard stop** |

Operator clearance:

```bash
# Clear one breaker on one plan
dontpanic approve <plan-id> breaker:no_progress

# Clear all approval-required breakers + gates on one plan
dontpanic resume <plan-id> --all
```

Breaker history lives at `~/.dontpanic/breaker_history.jsonl` — append-only.

---

## Project registry

`dontpanic projects` is the multi-project registry (Phase A, plan 2026-05-03-001).

```bash
# What's registered?
dontpanic projects list

# Register a new project
dontpanic projects add <name> <path>

# Show one project's config
dontpanic projects show <name>

# Per-project preflight (paths / agents / gates / dontpanic.json validity)
dontpanic doctor <name>
```

Backing file: `~/.dontpanic/projects.json` (legacy `~/.jarvis/projects.json`
fallback).

---

## Per-project config

Each registered project may carry a `<repo>/.dontpanic/dontpanic.json`:

```json
{
  "agents": { "implementer": "claude", "auditor": "codex" },
  "tier": "trivial",
  "plans_dir": "docs/plans"
}
```

Override precedence at dispatch time: **per-project > global > hardcoded
fallback** (per plan 2026-05-03-001 D004).

The legacy `<repo>/.jarvis/jarvis.json` shape stays readable — operators
don't have to migrate.

---

## Plans

Plans are directories under `docs/plans/<id>/` containing:

| File | Purpose | Schema |
|---|---|---|
| `plan.md` | YAML frontmatter + thesis + scope | `claude/shared/schemas/v1.x/plan.schema.json` |
| `features.json` | Feature list with acceptance + passes | `features.schema.json` |
| `decisions.jsonl` | Append-only D-entry log | (no schema; conventional shape) |
| `audit/` | Per-feature auditor envelopes | `audit-envelope.schema.json` |
| `evidence/` | Artifacts referenced by features | (free-form) |
| `signoff.json` | Closeout verdict (written by supervisor) | `signoff.schema.json` |

The agent-conventions repo at
[`$HOME/Documents/GitHub/agent-conventions/`](../../agent-conventions)
is the source of truth for schemas and is consumed via git subtree.

For plan authoring, see [`AUTHORING_PLANS.md`](./AUTHORING_PLANS.md).

---

## Run mode

Three dispatch classes:

| Mode | When to use | Knob |
|---|---|---|
| `autonomous` | Default — agents run unattended | (no flag) |
| `interactive` | Operator at workstation watching | `--mode=interactive` |
| `p0` | Production-tier plans (`tier: p0` in plan.md) | Plan-driven |

Interactive backoff (after a gate-paused interactive volley resumes) is
controlled by `JARVIS_INTERACTIVE_BACKOFF_MINUTES` (default 30).

---

## Agent discovery — for AI agents calling DontPanic

Phase B (plan 2026-05-03-003) shipped:

- **Global manifest** at `~/.dontpanic/agent-manifest.json` — agents read
  this to discover the CLI path, MCP server command, registered projects,
  and supported intake types.
- **Local MCP server** via `dontpanic mcp serve` — typed tool surface
  with `list_projects` / `validate_plan` / `dispatch` (dry-run by
  default) / `status` / `approve_gate` / `read_evidence`.

Caller-pattern recipes for Claude Code, Codex CLI, Cursor, and OpenClaw
are in [`ECOSYSTEM.md`](./ECOSYSTEM.md). The plan-authoring contract LLMs
need to produce a valid plan dir is in [`AUTHORING_PLANS.md`](./AUTHORING_PLANS.md).

---

## Preflight — `dontpanic doctor`

Single command verifies the operator's machine has everything needed:

```bash
dontpanic doctor [--strict]
dontpanic doctor <project-name>     # project-specific
dontpanic doctor --skip-auth        # skip vendor auth checks
```

Exit codes: 0 (pass) / 1 (warnings) / 2 (errors). Checks include: CLI
binary on PATH, agent CLIs available, project paths exist, plans_dir
resolvable, agent-conventions schemas present, secrets dir mode 0700.

---

## File-system map (where everything lives)

```
~/.dontpanic/                      # operator-global, modern brand
├── config.json                    # default agent pair, tier, level
├── projects.json                  # registered projects
├── discord.json                   # webhook URL (gitignored)
├── quota_caps.json                # per-vendor weekly caps
├── quota_state.json               # live token usage
├── breaker_history.jsonl          # 24h global-breaker window
├── interactive_state.json         # interactive-mode backoff
├── active_supervisors.jsonl       # cross-process registry (F023 EC13)
├── agent-manifest.json            # Phase B agent-discovery manifest
└── .secrets/                      # mode 0700, service-account keys

~/.jarvis/                         # legacy fallbacks (read-compat)
└── …                              # same shapes, all still honored

<repo>/.dontpanic/                 # per-project, modern brand
└── dontpanic.json                 # per-project agent + plan config

<repo>/.jarvis/                    # legacy fallbacks (read-compat)
└── jarvis.json                    # same shape, still honored
```

Everything that ships out-of-the-box has a sensible default and can be
overridden without editing code. If you find yourself editing supervisor
internals to change a knob, that's a bug — open an issue.

## Adapter contract

If you're building anything that consumes DontPanic state — dashboards,
brokers, CI runners, hosted agents, multi-operator sync — read the
[State Projection adapter governance contract](./STATE_PROJECTION.md).
Four invariants every adapter must follow: stable-ID discipline,
schema-version pinning, redaction respect, no-write-back.
