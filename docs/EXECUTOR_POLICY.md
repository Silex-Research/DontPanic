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

## Fail-closed defaults

- **No retry unless proven transient.** A 429, quota, billing, cap or
  limit-style failure, or output that cannot be read (non-JSON or broken stdout,
  an unknown shape), is a non-retryable `spend_cap`, or `credits_depleted` /
  `daily_quota` when it says so. The one exception is `rate_limit`: a fully
  readable, explicit throttle (see [429 retries](#429-retries)). Unreadable
  output, after a timeout too, is never `rate_limit`.
- **Structured provider errors** (`error` / `errors` fields, with or without
  `is_error`, and Codex `error` items) keep a class they name: an explicit 503 /
  overload is `capacity` and a rejected model is `model_rejected`. One that names
  nothing specific is `spend_cap`. `rate_limit`, `capacity` and `model_rejected`
  are read only from stderr and from the fixed diagnostic fields of an error that
  ended the run: `code`, `status`, `type`, `message`, `reason`, nested `error`, a
  `Retry-After` field or header that holds a number of seconds, and the `result`
  of a Claude run flagged `is_error`. Only `error`, `message` and `reason` are
  read as text. `code`, `status`, `type` and `subtype` count only when they hold
  just an HTTP status code or one symbolic name (`rate_limit_error`); a sentence
  or a number like `503.5` there is ignored, and so is a delay that is negative or
  in another unit. An object whose `subtype` is not a symbolic name still fails the
  run when it reports an error, but nothing in it is evidence, whatever else it says.
  A delay (`Retry-After: 7`, `retry after 7.5 seconds`, a field or OpenRouter's HTTP
  `Retry-After` header) counts only when all of it reads as seconds: `-.7`, `7 us`,
  `7,5`, `7 files`, `7s + 500ms` and numbers over 12 digits name no delay, and neither
  does another name that contains this one (`previous_retry_after: 7`). In text the
  rest of the line belongs to the value, up to a clause that is clearly something else:
  a status (`HTTP 503`, `503 overloaded`), a throttle (`429 requests per minute`), a
  labeled value (`limit 60`), another delay, or words without any amount (`7, slow
  down`). Such a clause needs a mark before it, but no blank (`7s;HTTP 503`), and it is
  read to its end first: a 503 with a margin (`7s, jitter 503 (error -4 ms)`) is no
  status, however long or deeply nested the margin is. Any other number, unit or `plus`
  makes the delay one that names no seconds, whatever the wording: `7s, jitter 503/504
  ms`. A clause, a bracket, a quoted text and a JSON document behind the delay are each
  taken as a whole, and so is one that the value begins with (`(7s, ...; Retry-After:
  3s)`). A bracket in quotes opens and closes nothing, and one too many cuts no piece short.
  A piece with an unexplained number belongs to the delay, and nothing in it is evidence:
  `7s, jitter {"min": 503, "max": 504}`, `7s, jitter 503 (error margin-4ms)`. Another delay
  in a bracket (`(Retry-After: 3s)`) neither ends the value around it nor counts itself; one
  that is not valid as written (`Retry-After: ½`) is an unexplained number. One that states
  an error (`7 {"code": 503}`) is not part of the value. A number is explained by a status, a
  count of requests or tokens, a label that begins its clause (`limit 60`), or a known kind
  of name (`gpt-4o`, `org-12`), never by a word glued to it. An amount of time or of retries
  (`after 3 retries`, `try again in 10 s`) is explained only by an error in front of it in the
  same text, not by one behind it or in another field. Words in front of a bracket, a quoted
  text or an array claim what is in it (`{"jitter": ["resets in 4 ms"]}`). Valid
  or not, the value is never a status code or a class: `Retry-After: 503 ms` and
  `Retry-After: 7, 503` are not a 503, but `Retry-After: 7; HTTP 503` is. Any other field,
  at any depth and inside JSON text too, on one line or several, is not evidence: not a
  reply, tool output or a failed tool call. What rules a retry out is searched for in the
  whole output, ignored values included, so a cap message beside the error still wins.
- **Errors beat replies.** A reported error also fails a run that returned a
  reply or exited 0, unless it was a Codex `error` event or item and a later
  `turn.completed` shows that the run recovered. A failed tool call alone does
  not fail a run. An item that is both an error and something else never counts
  as recovered.
- **Repeated JSON keys** hide no error: every value is checked. Conflicting
  replies count as no reply, and a failure with a repeated key is never
  `rate_limit`. Every JSON document is checked on its own, also each line of JSON
  lines, in a code fence, and inside another string.
- **Usage numbers.** A token count, cost or duration that is not a plausible
  number is recorded as 0 (or left empty), never as the provider's text.
- **No provider or model text is stored or printed**, on failure or success.
  Envelopes, ledgers, INBOX events, transcripts, timeout evidence and the
  terminal get only enums, the exit code, a byte length and a short SHA-256
  fingerprint. A failure reads
  `<harness> failed: class=<class> exit=<code> len=<n> sha256=<hex>`. A
  successful reply is stored as its decision record (status, verdict, finding
  counts and severities, length, fingerprint); finding text and commands are
  stored as `withheld` with a length and fingerprint. The reply itself stays in
  memory for the run.
- **Model allowlist.** A model id is stored as it is only when it is in
  `model_family.TRUSTED_MODELS`, or is one of those ids followed by exactly one
  of `-YYYYMMDD`, `-YYYY-MM-DD`, `-preview` or `-latest`. Any other name is
  stored as `unrecognized`. The family is resolved from the original first, so
  independence checks still work for an unlisted model. A design-review ledger
  whose reviewer is `unrecognized` is not reused, and a reviewer run that names
  several models, or another one than was asked for, is `unrecognized`. Add new base ids to the set as
  configs adopt them.
- **Worktree guard before every launch** (primary, retry after its backoff, each
  backup), always against the snapshot taken when the dispatch began. It is
  checked again at the spawn boundary, after any adapter setup. Changed or
  unknown refuses.
- **Backup identity.** Every launched backup must name its model, whatever its
  harness, its status and the state of the tree. One that reports no model, or an
  excluded, unknown or contradictory family, is refused: it is not retried and
  the walk stops. Every model it reports is checked, including each value of a
  repeated JSON key. For `codex` the model comes from the event stream or from
  the CLI's session record (`turn_context` under `$CODEX_HOME/sessions`).
- **Usage view:** only the role holder and chain entries can be eligible.

## Failure classes

| Class | Same-model retries | Next step | Lane closed | Operator action |
|---|---|---|---|---|
| `spend_cap` | 0 | reroute | yes | yes |
| `credits_depleted` | 0 | reroute | yes | yes |
| `daily_quota` | 0 | reroute | yes | no |
| `rate_limit` | 1 with `Retry-After`, else up to 3 | reroute | no | no |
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
  `rate_limit`. URLs are ignored. "You exceeded your current quota" or a bare
  429 is `spend_cap`.
- `capacity` and `model_rejected` apply only to readable failures with no limit
  wording. `error` also requires that no error field was reported. A rejected
  credential still stops.
- Plan names: `rate_limited` is `rate_limit`, `outage` is `capacity`,
  `auth_failed` is `auth_failure`, `unknown` is `error`.
- `error` (unclassified) stops for triage. It does not fall back.
- A finished model reply stays with the primary, even if the CLI logged a
  transient failure on the way.
- "Lane closed" and "operator action" are recorded on the audit envelope for the
  caller. v0 does not persist lane state, schedule resets or send notifications.

### 429 retries

A 429 is `rate_limit` only when everything could be read and a per-minute / RPM /
TPM or "rate limit" message is stated as an error.

Any of this wording anywhere in the output rules it out, with or without
`Retry-After`:

- money: billing, spend, budget, credit, payment, balance, funds, cap, a currency
  amount, or a hard or account-level limit;
- an allowance: quota, usage limit, upgrade, subscription;
- a window of an hour or longer (hourly, daily, weekly, monthly, yearly);
- access: authentication, credentials, denied, forbidden, permission, or an
  expired, suspended, disabled or restricted account.

Such a failure, or one that is ambiguous or unreadable, is `spend_cap` (or the
more specific class, including `auth_failure`): one call, no wait, no retry.

- **With `Retry-After`** stated by the error itself, never by reply text: 1 retry
  after that delay, at most 30 seconds.
- **Without it:** up to 3 retries after 1.5, 3 and 6 seconds, each plus up to 25%
  jitter and never above 30 seconds.

If it is still throttled, the chain is walked: another family takes over, never
the primary's, an auditor's or a recorded contributor's. With none eligible the
dispatch is refused (`chain_exhausted`, or `same_vendor_as_auditor` when only
auditor exclusions were left) with `primary_reason=rate_limit`, and the lane stays
open. Each retry is classified again, so a cap found on one stops the backoff.

**Worktree rule.** After any failed attempt (primary or backup), nothing further
runs unless the worktree is known to be unchanged. This includes failures
returned before a process started (`missing_binary`, `missing_key`, a refused
auth preflight), raised errors and timeouts. A dispatch with no worktree
directory has an unknown state, so it does not fall back. This applies to
`claude` and `codex` implementers too.

Classification reads the full error output, in memory only.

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

## Provider usage and routing

```bash
dontpanic usage [--project <name-or-path>] [--lane <name>] [--json]
```

Read-only. It exits 0 when usage is unknown, and 2 for an unresolvable project
or an invalid policy. `roles show` prints the same view (`--json` key:
`executor_policy.usage`).

### Providers

| Provider | Measured by | Dispatched by DontPanic |
|---|---|---|
| `claude` | `percent_used` | yes |
| `codex` | `percent_used` | yes |
| `gemini` | `spend_usd_month` / `monthly_cap_usd` (default 100 USD) | yes |
| `local` | `percent_used` | only `ollama`, under the gate below |
| `grokbot` | `percent_used` | never: supplied externally, display only |

### Status file

Default `~/silex/runner/usage.json` (`~` is expanded when read). Change it with
`usage.status_file`, or the `DONTPANIC_USAGE_FILE` environment variable, which
wins. Another program writes it; DontPanic only reads it, reads no keys and makes
no network call.

```json
{
  "schema_version": 1,
  "updated_at": "2026-12-07T21:00:00Z",
  "providers": {
    "claude": { "percent_used": 42.0 },
    "codex": { "percent_used": 71.5, "updated_at": "2026-12-07T20:59:00Z" },
    "gemini": { "spend_usd_month": 63.2 },
    "local": { "percent_used": 0 },
    "grokbot": { "percent_used": 12 }
  }
}
```

- A provider's `updated_at` wins over the top-level one. Timestamps need a
  timezone. Extra keys are ignored.
- **`unknown`:** missing, unreadable, oversized (over 1 MiB) or malformed file,
  wrong `schema_version`, missing provider, bad timestamp, or a value that is not
  a finite non-negative number.
- **`stale`:** older than `usage.staleness_seconds` (default 900), or more than
  300 seconds in the future.
- Neither is ever read as 0%. Both rank behind measured providers, and a stale
  percent is shown but not acted on.

### Usage and routing table

Thresholds are per provider (`providers.<name>.thresholds`) and must satisfy
`prefer_next <= no_new_work <= pause`.

| Usage | Level | Routing view | Dispatch in v0 |
|---|---|---|---|
| below 70% | `normal` | preferred | preferred backup |
| 70% or more | `prefer_next` | behind `normal` families | primary swapped for a `normal` backup; ordered after `normal` backups |
| 85% or more | `no_new_work` | not eligible | not called |
| 90% or more | `paused` | not eligible | not called, no same-model retry |
| no trusted number | `unknown` / `stale` | behind measured families | not blocked |

At `no_new_work` or `paused`:

- **Implementer primary:** not called. The chain is walked with every
  independence, capability and quota check. The record has `primary_attempts=0`
  and `primary_reason=usage_<level>`. With no eligible backup the dispatch is
  refused with that reason.
- **Implementer backup:** skipped, recorded on the hop as `usage_<level>`.
- **Auditor and goal auditor:** never reassigned. The volley stops with
  `stopped_quota`, a single-agent dispatch raises the quota error, and the goal
  and sufficiency audits are refused. The advisory design review reports
  `blocked` without dispatching.

Backups are ordered by usage level, then family preference, then chain order.

**Primary swap.** Usage buckets are `normal`, then `prefer_next`, then
`unknown` / `stale`. Before calling a primary that is not blocked, the
implementer takes a backup from a strictly better bucket if one passes every
independence, capability, availability and quota check (`primary_attempts=0`,
`primary_reason=usage_<primary level>`). If none qualifies, the primary runs.
This includes an `unknown` or `stale` primary when a backup has a trusted
number. If every provider is unknown, nothing changes. The existing vendor quota
gate still applies.

### Preferences

`preferences.roles.<role>` and `preferences.lanes.<lane>.<role>` are ordered
model families (`anthropic`, `openai`, `google`, `xai`, `local`, or your own). A
lane list wins over the role list. Dispatch takes the lane from the `lane=`
argument of `dispatch_volley` / `dispatch_single_agent`, else `DONTPANIC_LANE`. Families the list does not name keep their
configured order after it. A preferred family with no role holder or chain
entry is shown as `not in chain` and is never eligible. The routing view does
not apply the independence checks; dispatch does.

### Local model

Configure `providers.local` (`kind`: `ollama` or `openai_compatible`;
`allowed_roles`: default `auditor` and `goal_auditor`). It is allowed only when
all of these hold:

1. `gate_profile` is `strict` (default `standard`);
2. the role is in `allowed_roles`;
3. the harness has the role's capabilities. `ollama` has no `file_edit` or
   `tool_use`, so it is never the implementer.

Once `providers.local` is configured, an `ollama` role dispatch that fails this
gate is refused. Without it, existing explicit `ollama` pins work as before.
`openai_compatible` is display only: there is no executor for it.

### Usage configuration

```json
{
  "executor_policy": {
    "gate_profile": "strict",
    "usage": { "status_file": "~/silex/runner/usage.json", "staleness_seconds": 900 },
    "providers": {
      "claude": { "thresholds": { "prefer_next": 70, "no_new_work": 85, "pause": 90 } },
      "gemini": { "monthly_cap_usd": 100 },
      "local": { "kind": "ollama", "allowed_roles": ["auditor", "goal_auditor"] }
    },
    "preferences": {
      "roles": { "implementer": ["google", "openai", "anthropic"] },
      "lanes": { "docs": { "auditor": ["local", "anthropic"] } }
    }
  }
}
```

`providers` merge field by field across layers. A preference list replaces the
one below it. A project layer can change thresholds and the status-file path.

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
  the whole list for its key (`[]` disables fallback; the primary is still
  classified and retried). `families` merges per
  pattern. Limits merge field by field.
- Chain keys and entries are harness or worker-profile names.
- `retry.rate_limit` accepts 0 to 5 and `retry.capacity` 0 to 3. Billing and auth
  classes accept only 0; a larger value is rejected. A configured
  `retry.rate_limit` applies with and without `Retry-After`, but never allows more
  than 3 retries without it.
- **`token_limit` and `spend_limit_usd` are informational, not enforced** in v0.
  The existing vendor quota gate still applies. Budget admission is later work.
- An invalid block refuses dispatch and goal audit, naming the layer and field.
  The rest of the config file, including role pins, still loads.
