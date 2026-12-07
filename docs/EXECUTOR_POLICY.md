# Executor policy (v0)

What happens when an implementer run fails, which backup may take over, and who
may audit the result.

See the effective view for a project with:

```bash
dontpanic roles show --project <name-or-path>          # text
dontpanic roles show --project <name-or-path> --json   # key: executor_policy
```

The view reads configuration. A plan's `agents_required` is not reflected in it.

## Roles

Roles stay in the existing `roles` block (a harness or worker-profile name, or
`{"name": ..., "model": ...}`).

| Role | Default | Model |
|---|---|---|
| `implementer` | `gemini` | harness default (`gemini-4-neon`) |
| `auditor` | `claude` | harness default |
| `goal_auditor` | inherits the configured `auditor` | harness default |

## Backup chains

Only the implementer falls back. Chains are walked in order.

| Primary | Backups, in order |
|---|---|
| `gemini` | `claude`, `codex` |
| `claude` | `codex`, `gemini` |
| `codex` | `claude`, `gemini` |

With the default roles, a Gemini failure skips `claude` (it is the auditor) and
goes to `codex`.

## Failure classes

| Class | Same-model retries | Next step | Lane closed | Operator action |
|---|---|---|---|---|
| `spend_cap` | 0 | reroute | yes | yes |
| `credits_depleted` | 0 | reroute | yes | yes |
| `daily_quota` | 0 | reroute | yes | no |
| `rate_limit` | 1 | reroute | no | no |
| `capacity` | 0 | reroute | no | no |
| `auth_failure` | 0 | stop | yes | yes |
| `auth_preflight_refused` | 0 | stop | yes | yes |
| `missing_binary` | 0 | reroute | no | no |
| `missing_key` | 0 | reroute | no | no |
| `model_rejected` | 0 | reroute | no | no |
| `timeout` | 0 | reroute | no | no |
| `empty_output` | 0 | reroute | no | no |
| `turn_limit` | 0 | stop | no | no |
| `bad_input` | 0 | stop | no | no |
| `unusable_response` | 0 | stop | no | no |
| `error` | 0 | stop | no | no |

- `spend_cap` is an exhausted spending budget, **including when it arrives as
  HTTP 429**. It is never retried and never waits. `daily_quota` is closed until
  the quota resets. DontPanic never buys credits.
- `spend_cap`, `credits_depleted` and `daily_quota` are checked before
  `rate_limit`. URLs are ignored for these three. "You exceeded your current
  quota" on its own stays `rate_limit`.
- `rate_limit` waits for `Retry-After` (at most 30 seconds), else 1.5 seconds.
- Plan names: `rate_limited` is `rate_limit`, `outage` is `capacity`,
  `auth_failed` is `auth_failure`, `unknown` is `error`.
- `error` (unclassified) stops for triage. It does not fall back.
- A finished model reply stays with the primary, even if the CLI logged a
  transient failure on the way.
- "Lane closed" and "operator action" are recorded on the audit envelope for the
  caller. v0 does not persist lane state, schedule resets or send notifications.

**Worktree rule.** Once any attempt (primary or backup) may have changed the
worktree, or its state is unknown after a process ran, nothing further runs.
This applies to `claude` and `codex` implementers too.

## Independence

A backup is skipped when its model family:

1. matches the failed primary's;
2. matches the auditor's or the goal auditor's (an unknown auditor family blocks
   every backup);
3. is unknown;
4. already contributed to this feature.

It is also skipped when it cannot hold the implementer role, is unavailable, or
is over its quota gate. If nothing remains, the dispatch is refused and the
primary cause is kept.

Contributor exclusion is deliberate and can exhaust a chain: after `codex` lands
work in one round, a still-failing `gemini` cannot reroute to `codex` again.

`DONTPANIC_ALLOW_SAME_VENDOR_FALLBACK` is **deprecated and has no effect**.

### Actual producers

Each implementer run appends to `audit/producers-<feature_id>.jsonl`: harness,
model and family of whoever produced the work. Implementer envelopes carry the
same data under `producer`.

- Once fallback work is in a feature, an auditor from any contributing family
  cannot clear findings or sign off, in that round or any later one.
- Incomplete evidence (an unreadable row, an unknown family, a missing ledger)
  also holds the audit. Map the model in `families` **before** dispatch; rows
  already written keep their recorded family.
- The goal audit requires a family that is known and absent from every
  producer in the plan. `DONTPANIC_GOAL_AUDITOR_ALLOW_SAME_VENDOR` cannot clear
  this. It still applies to plans with no producer evidence.
- Known limit: if the supervisor crashes after work lands but before the ledger
  is appended, that work has no row.

## Model families

| Family | Built-in model patterns |
|---|---|
| `anthropic` | `claude*`, `anthropic/*` |
| `google` | `gemini*`, `google/*` |
| `openai` | `gpt-*`, `openai/*`, `codex*`, `o1`, `o3`, `o4` (and `o1-*` etc.) |
| `xai` | `grok*`, `x-ai/*` |

With no model set, `claude` is `anthropic`, `gemini` is `google` and `codex` is
`openai`. An explicit model that matches nothing is **unknown**; it does not
inherit its harness's family. Bare CLI aliases such as `opus` or `sonnet` are
unknown until mapped (with `model_aliases` or `families`). `families` adds
patterns but cannot remap a built-in one. A family mapping grants no
capabilities.

## Configuration

Add `executor_policy` to `~/.dontpanic/config.json` or
`<project>/.dontpanic/dontpanic.json`, or pass `executor_policy=` to
`dispatch_volley` / `dispatch_single_agent`.

```json
{
  "executor_policy": {
    "chains": { "gemini": ["codex", { "name": "claude", "model": "claude-sonnet-5" }] },
    "families": { "opus": "anthropic" },
    "default_limits": { "retry": { "rate_limit": 1 }, "retry_after_cap_seconds": 30 },
    "models": { "gemini-4-neon": { "token_limit": 200000, "spend_limit_usd": 100 } }
  }
}
```

- Layers: built-in defaults, then global, project, per call. A chain replaces
  the whole list for its key (`[]` disables fallback). `families` merges per
  pattern. Limits merge field by field.
- Chain keys and entries are harness or worker-profile names.
- `retry.rate_limit` accepts 0 to 5 and `retry.capacity` 0 to 3. Billing and auth
  classes accept only 0; a larger value is rejected.
- **`token_limit` and `spend_limit_usd` are informational, not enforced** in v0.
  The existing vendor quota gate still applies. Budget admission is later work.
- An invalid block refuses dispatch and goal audit, naming the layer and field.
  The rest of the config file, including role pins, still loads.
