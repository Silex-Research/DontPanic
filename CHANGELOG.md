# DontPanic Changelog

Public, product-facing changelog for DontPanic.

This file records changes that an operator or external user would notice: new
or renamed CLI commands and flags, dashboard / operator-console behavior,
README and onboarding flow shifts, capability manifests, public schemas,
public metadata (repo description, social preview, discoverability assets),
and other surfaces a fresh DontPanic user can see without reading source.

## Relationship to `claude/shared/CHANGELOG.md`

`claude/shared/CHANGELOG.md` is the **agent-conventions subtree** changelog. It
tracks `claude/shared/**` — the schemas, conventions, and Pydantic mirrors
that DontPanic shares with its `agent-conventions` upstream. Entries there
describe what a plan-authoring agent or schema-aware tool would notice.

This root file is the **DontPanic product** changelog. It tracks the
DontPanic CLI, supervisor, dashboard, README, onboarding flow, capability
manifests, and any other surface a DontPanic operator or external user touches
directly.

Some changes belong in both files: an agent-conventions schema bump that the
DontPanic CLI immediately starts enforcing produces a `claude/shared/CHANGELOG.md`
entry for the schema delta AND a root entry for the operator-visible CLI
behavior change. Most changes belong in exactly one: a pure schema/Pydantic
edit goes only to `claude/shared/CHANGELOG.md`; a CLI flag rename or dashboard
relabel goes only here. Internal supervisor refactors, test fixtures, evidence
files, and plan-ledger updates usually belong in neither.

See `docs/RELEASE_IMPACT.md` for the full path/surface pattern table that
determines which changelog (if any) a change requires.

## Relationship to `docs/upgrade/releases.json`

This file is the **prose, human** record of operator-visible change. Its machine
counterpart is the **upgrade release manifest**,
[`docs/upgrade/releases.json`](docs/upgrade/releases.json) — the structured
contract `dontpanic doctor --upgrade` reads to tell an upgrading instance which
operator actions are required vs advisory, with exact copyable commands and a
live satisfaction probe. A release that lands an operator action (a backfill,
migration, or config write) belongs in BOTH: a prose entry here and a manifest
entry there. See [`docs/upgrade/README.md`](docs/upgrade/README.md) for the
manifest authoring guide and the baseline scope. An advisory, warn-only drift
lint flags operator-visible dated sections below that lack a matching manifest
entry.

## Format

Entries are reverse-chronological. Each entry is a single release or
behavioral surface change with the date, a short summary, and a
`Surfaces affected:` line listing the operator-visible surfaces it touched.

```
## YYYY-MM-DD — short title

### Added | Changed | Removed | Fixed
- bullet describing the change

Surfaces affected: <comma-separated list — see docs/RELEASE_IMPACT.md>
```

## Unreleased

### Added

- `dontpanic projects add NAME PATH --onboard` now sets a project up through one
  preview. It detects languages, test and build commands, Firebase environments
  and governance files, and shows environments, gates, protected paths, the
  agent registry and the allowed plans directory together, each marked
  `detected`, `suggested`, `chosen` or `confirmed`. `--set KEY=VALUE` (or the
  same at the prompt) changes a setting. A Firebase project whose environment is
  unclear is asked about, never guessed.
- The supervisor's verification evidence now records how long the command ran
  (`duration_s`), and the auditor sees it. A plan's `verification` block may set
  an optional `budget_s`: a run that takes longer gets a warning in the evidence
  and still passes or fails on its exit code alone.
- `DONTPANIC_DOCTOR_VALIDATOR_TIMEOUT` sets how many seconds `dontpanic doctor`
  lets the plan validator run. The default is still 30; raise it on a machine
  busy enough that starting a process takes longer than that.

### Changed

- `projects add --onboard` writes nothing until you confirm, at the prompt or
  with `--yes`. Without a terminal and without `--yes` it prints the preview,
  writes nothing and exits 2; scripts that relied on the old immediate write
  need `--yes`.
- Running `--onboard` again no longer needs `--force`, keeps every confirmed
  setting and the whole registry entry, and does not install a pre-commit hook
  that was left out before. `--force` is needed only to move a registered name
  to another path.
- Choosing the agent a role already has keeps the model pinned for it. When a
  choice changes the agent or model that a role with a pinned model runs with,
  the `--onboard` preview says so before anything is written, however much else
  it has to report.
- `--onboard` writes nothing when the project, a pinned model or a registry value
  it would replace changed while the prompt was open. It shows the new preview,
  which names the registry values it would replace, and exits 2.
- `--onboard` stops before writing when the project config, the global config
  or the projects registry does not load, or when `plans_dir` is outside the
  project or not a directory. The message names the setting and the kind of
  problem, never a value from the file. `AGENTS.md`, `CLAUDE.md` and config files
  that link outside the project are not read and not changed.
- `--onboard` also stops when the DontPanic markers in `AGENTS.md` or `CLAUDE.md`
  are incomplete or doubled, and names the line. `dontpanic doctor` says how to
  repair such a file by hand.
- A project whose config already has a `default_target_env` keeps the
  environments it has: `--onboard` points out a Firebase environment that is
  missing, and adds it only when you choose it with `--set env.TIER=PROJECT`.
  The same holds when the repository is too large to scan completely.
- `projects add` no longer adds a line to the invocation ledger for a dry run,
  a command line it refuses, or `--onboard` until you confirm.

### Fixed

- `--onboard` no longer loses the `AGENTS.md` block when `CLAUDE.md` and
  `AGENTS.md` are the same file, or copies the default implementer over the one
  in your global config.
- `--onboard` no longer cuts short a project config, `environments.json`,
  `AGENTS.md` or `CLAUDE.md` when writing it fails, for example on a full disk.
  The file stays as it was, and the message names it and says what to do. Your own
  pre-commit hook also stays in place when DontPanic's cannot be written, and
  setup says how to add it later.
- `projects add` no longer erases the other projects when the projects registry
  does not load. It leaves the file as it is and exits 2. The registry is also kept
  when saving it fails, for example on a full disk or because `--notes` was typed
  in another encoding.
- Every command that reads a projects registry that does not load now names the
  field and the kind of problem, never a value from the file.
- `projects add` no longer repeats what the registry holds as the path of a name
  that is already registered when that is not a directory. It says so instead.
- `--onboard` no longer deletes text you wrote in `AGENTS.md` or `CLAUDE.md` below
  a managed block whose end marker is missing.
- The project detector no longer hangs on a named pipe called like a manifest,
  and does not open a manifest that links outside the project or is larger than
  5 MB.
- The operating brief, and so the block in `AGENTS.md`, names the DontPanic home
  as `~/.dontpanic`, `~/.jarvis` or `$DONTPANIC_HOME` instead of your absolute
  home path. `dontpanic doctor` reports blocks written before this as stale; the
  command it prints rewrites them.
- Every `dontpanic` subcommand now runs, or refuses with a clear message, from
  an installed wheel outside a source checkout. The quota tracker and the doctor
  that `quota-caps init`, `calibrate-claude`, `what-now` and `showcase` import
  moved into the package, as `dontpanic_orchestrate.quota_check` and
  `dontpanic_orchestrate.dontpanic_doctor`, and nothing in the wheel edits
  `sys.path` any more. They are also installed as the commands
  `dontpanic-quota-check`, `dontpanic-doctor` and `jarvis-doctor`. In a checkout
  `python3 scripts/quota_check.py`, `scripts/dontpanic_doctor.py` and
  `scripts/jarvis_doctor.py` still run, but importing those top-level names no
  longer gives you the code. `doctor --channel` reads the packaged
  capability manifests. `showcase regen` without a checkout asks for `--config`
  and `DONTPANIC_SHOWCASE_HOME` instead of writing into the Python
  installation, and `calibrate-claude` names a refresh command that exists in
  the installation (`python -m dontpanic_orchestrate.quota_check`).
  `dontpanic smoke` runs outside a git repository instead of reporting a
  supervisor defect, and the wheel ships the files that `smoke --trials` and
  `--scenario` read. `dontpanic doctor` still needs a source checkout, apart
  from `--channel`.
- Finalizing one feature of a multi-feature plan no longer fails
  `signoff_stale` after another feature's volley rewrote the plan-level
  signoff. Each volley now also records its signoff (and, for child plans, the
  charter-compliance side-car) under `audit/feature-signoffs/`, and
  `dontpanic finalize` selects the finalized feature's own evidence. A plan
  whose plan-level signoff belongs only to other features gets that feature's
  evidence repaired without paid calls and without touching the plan-level
  signoff.
- The `pre_merge` human stop is now per feature, and one approval credits
  exactly one feature. When several features are paused on `pre_merge`,
  `dontpanic approve <plan> pre_merge` refuses until you name one with
  `--feature <id>` (also on `resume --gate`, the MCP `approve_gate` tool as
  `feature_id`, and refused by the gate bridge, which cannot name a feature);
  `resume --all` clears none of them. Approving F001 leaves the stop pending
  for F002, and `dontpanic finalize` only accepts the feature's own approval,
  never the plan-wide `cleared_gates` entry. A plan whose gate state was
  written before staged gates (no `gate_events`, `completed_stages`,
  `pending_stage` or `completed_stage_features`) and cleared `pre_merge`
  upfront still resumes and finalizes every feature without a new stop; any
  newer gate state gets no plan-wide `pre_merge` authority. `pre_impl` stays
  plan-wide.
- Warning: a truly legacy gate state (written before staged gates) that
  cleared `pre_merge` upfront still authorizes `pre_merge` for every feature
  of that plan, by design (D004/D009).
- A feature's `pre_merge` completion counts only when `gate_events` holds a
  matching approval event for that feature; a `completed_stage_features` entry
  without one is ignored (the stop pauses and `finalize` refuses). Both the
  entry and its event are bound to the plan (`features.json` `task_id`) and to
  the feature's revision (sha256 of its `features.json` record, without the
  `passes` / evidence fields `finalize` writes). A gate state copied from
  another plan, or an approval whose feature record was edited afterwards, no
  longer counts: the stop re-arms and `finalize` refuses. `what-now`
  reads the per-feature state and its approve command always names the
  feature (`--feature <id>`).
- Plan-drift detection now covers the per-feature `pre_merge` record and the
  legacy-resume marker, so adding a feature to `completed_stage_features` by
  hand mid-run pauses the run (and `finalize` refuses) just as clearing a
  gate by hand already did.
- The plan-review lint no longer counts acceptance cross-references such as
  "in (2)-(6)", "see (4)" or "per (1)" as extra criteria, so a
  seven-criterion feature is no longer blocked as having ten. Criteria are the
  longest run of `(n)` markers counting up by one (a split child that starts
  at `(3)` still splits). When another marker does not read as a
  cross-reference (a skipped number, or a leading "See (9)" style reference),
  the count never drops below the plain one-per-marker count. "Step (n)" and
  "Item (n)" label criteria; they are not read as cross-references.
- The `--design-review` volley at `dontpanic plan lock` now reads the Codex
  reviewer's final message, so its real verdict and findings are printed
  instead of an empty `blocked`. Re-locks review
  only what changed since the last completed review, every feature that
  depends on a changed feature, every feature a changed feature depends on,
  and any still-open findings, using a ledger at
  `evidence/design-review/ledger.json`. Only a `signed_off` or `needs_changes`
  review updates the ledger; a `blocked` or unrecognized verdict, a finding of
  an unrecognized kind or a non-list `findings` (printed by the lock), an
  unreadable reply or a failed call never does. A plan-level open finding
  forces a full review. The ledger is tied to the plan, `objective_contract.json`,
  the reviewer agent and model (the Codex model is read from the run's own
  session log, else Codex's configured default; an unknown model means a full
  review) and the prompt version; a mismatch means a full review (the reason
  is printed). Its checksum is an integrity check, not authentication: it
  catches torn or stale ledgers, but a structurally valid ledger written by
  hand with a recomputed checksum is not prevented. An unchanged plan costs no
  reviewer call only when the last review signed off with no open findings
  and demoted nothing. Findings on unchanged, unrelated features are shown as
  advisory and never block, except `hidden_coupling` (an undeclared
  dependency), which always counts; the new `--design-review-full` flag forces
  a full review.

## 2026-11-12 — 0.2.1: Gate and signoff correctness fixes

### Fixed

- `pre_merge` can no longer be approved ahead of time. The MCP `approve_gate`
  tool and the shared approval writer refuse it until the `pre_merge` stage is
  pending, including when the run is paused at another stage or no stage is
  pending at all (matching the CLI `approve`). The preview reports
  `would_clear: false`, and a confirmed call changes nothing.
- When a lifecycle stage is pending (`pending_stage`), it decides which gates
  are eligible, even if a stale `pause_gates` names another stage. CLI
  `approve`, `resume --gate`, `resume --all`, MCP `approve_gate` and the
  shared writer all apply this one rule; breaker, defer and child-return gates
  are unchanged.
- A dispatch whose auditor signs off but whose required signoff cannot be
  written (a child charter violation or a signoff write error) now ends
  `blocked` instead of `signed_off`. The CLI exits 3, and MCP `dispatch`
  returns `final_status: "blocked"`. The INBOX success event and the
  `signoff` notification are sent only after `signoff.json` is written.
- `dontpanic finalize` refuses to repair a child plan's signoff when its
  charter compliance fails, so `passes` is not set.
- `dontpanic finalize` fails closed when the plan cannot be loaded
  (`plan_unloadable`): nothing is written and `passes` is not set.
- `dontpanic finalize` no longer trusts an existing signoff file blindly. It
  refuses, without writing anything or setting `passes`, when the file is
  empty or unreadable (`signoff_unreadable`), is for another plan
  (`signoff_wrong_plan`), is not a success signoff (`signoff_not_success`),
  does not match the signed_off audit being finalized (`signoff_stale`), or,
  for a child plan, lacks a passing charter-compliance record
  (`child_signoff_missing`). A valid existing signoff is still left untouched.
- The volley transcript records the final terminal status, so a signoff that
  ends `blocked` is never logged as `signed_off`.
- The child charter-compliance record is written before the signoff, and both
  are written atomically, so a failed write cannot leave a valid-looking
  signoff behind.
- A `signed_off` result with no audit envelopes ends `blocked` (no signoff is
  possible) instead of being announced as success.
- When the patch-completeness or cross-feature gate stops a signoff, the
  INBOX and notification now record one `blocked` terminal naming the error
  before it propagates.
- `scripts/sync_version.py --check` now fails, naming the file, when a
  required pinned file is missing or has no version pin at all, not only when
  a pin differs.
- A child plan's charter-compliance record now names the signoff it belongs
  to (iteration, signoff id, audits, charter digest). `dontpanic finalize`
  refuses (`child_signoff_stale`) a record from another iteration or audit, or
  one written before the charter changed.
- `dontpanic finalize` refuses a child plan whose return condition is
  `blocked`, or `superseded` with no satisfied successor
  (`child_not_satisfied`). How the status is recorded is unchanged.
- `dontpanic finalize` refuses an existing signoff as `signoff_stale` when
  the audit's `completed_at` (or the signoff's `decided_at`) is missing or
  unreadable, instead of skipping the freshness check.
- Rewriting an existing signoff is all-or-nothing: if any write fails, the
  previous signoff and compliance record are restored together.
- An invalid `pending_stage` in the gate state blocks every lifecycle gate
  approval (`pre_merge` included) in the shared writer, MCP `approve_gate` and
  `resume --all`, instead of falling back to `pause_gates`.
- If the transcript cannot be written after a signoff is saved and announced,
  the result stays `signed_off` and no second `blocked` terminal is announced.
- `dontpanic finalize` refuses an unloadable plan with `plan_unloadable`
  instead of crashing. Each refusal code now has its own exit code (3–5, 7–15;
  6 stays plan drift).
- `scripts/sync_version.py --check` fails when `.claude-plugin/plugin.json`
  has a top-level `version` but no `uvx dontpanic-orchestrate==<version>`
  launch pin.
- A sibling plan counts as the satisfied successor of a `superseded` child
  only while every feature in its `features.json` has a latest auditor
  envelope that is `signed_off`, and its signoff lists the latest auditor
  envelope of its own feature (the feature whose auditor envelopes it lists)
  at the signoff's iteration. A feature with no auditor envelope, or whose
  latest audit is blocked or needs changes, therefore disqualifies a success
  signoff left on disk. Each feature's latest envelope is picked by the
  envelope's `completed_at`, then iteration index, then file name — never by
  file timestamps, so touching, copying, cloning or switching branches cannot
  change the result. An auditor envelope with a missing or unparseable
  `completed_at` disqualifies the successor. An auditor envelope that cannot
  be read, is not valid UTF-8, is truncated or is not a JSON object now
  disqualifies the successor instead of being skipped when picking each
  feature's latest one.
- A successor's signoff must also be at least as new as the latest auditor
  envelope it lists for its own feature — the same rule `dontpanic finalize`
  already applies to an existing signoff (`decided_at` not earlier than the
  envelope's `completed_at`; either missing or unparseable disqualifies).
  Signoffs now record an `audit_digests` entry (`sha256:<hex>` of each listed
  envelope's bytes) next to `patch_completeness`; a successor whose listed
  latest envelope was overwritten in place since the signoff — even within the
  same second — no longer counts, and a signoff without `audit_digests` (written
  before this release) no longer counts as a successor. When two different
  auditor envelopes of a feature share its newest `completed_at` second, the
  latest cannot be told apart and the successor does not count. Timestamps
  without an explicit UTC offset or `Z` (including date-only values) are now
  refused wherever the finalizer reads them, instead of being read as UTC.
- If the success announcement (INBOX event or notification) fails after
  `signoff.json` was written, the dispatch stays `signed_off`, a warning is
  printed, and the signoff is no longer rewritten as `blocked`.

Surfaces affected: cli, mcp, inbox, notify, root_changelog

## 2026-11-03 — 0.2.0: Local MCP plugin listing

### Added

- Added root `server.json` metadata for the MCP Registry entry
  `io.github.Silex-Research/dontpanic`.
- Added Cursor and Claude Code plugin manifests that launch the local MCP
  server with a version-pinned `uvx` command.
- Added titles and read-only/destructive annotations to all nine MCP tools,
  plus negotiation for protocol versions `2025-03-26` and `2024-11-05`.
- Added `scripts/sync_version.py` to keep public install pins aligned with the
  package version, and added the manual publishing runbook in
  `docs/PUBLISHING.md`.
- The wheel now ships generated agent-conventions schemas and models so
  `dontpanic mcp serve` starts from an installed wheel. Run
  `scripts/sync_agent_conventions.py --check`; schemas are byte-identical to
  `claude/shared`, while generated models carry a generated header and a
  relative-import rewrite. Secret-redaction patterns now live in the package
  at `dontpanic_orchestrate.secret_patterns`, and
  `scripts/sanitization_check.py` re-exports them.

### Changed

- Made the distribution-named `dontpanic-orchestrate` console script the MCP
  stdio server entrypoint, equivalent to `dontpanic mcp serve`; the full CLI
  remains `dontpanic`.
- Updated install and discoverability documentation to use
  `uvx dontpanic-orchestrate==0.2.0`.

### Fixed

- Removed install guidance for the unrelated PyPI distribution named
  `dontpanic`.
- Fixed the publishing runbook with an explicit TestPyPI upload command and a TestPyPI-first index for RC verification.

Surfaces affected: root_changelog, readme, onboarding, cli_help, public_metadata

## 2026-09-05 — Optional hands-free administration and a shorter README

### Changed

- The README explains direct operation and autonomous administration of an
  authorized plan through an optional operator agent. Grok Bot is an example,
  not a dependency; configured human decisions remain explicit.
- Added an attributed ML experimentation case study, clarified local
  orchestration versus provider data flow, and made feature selection and
  gate-clearance versus re-dispatch semantics explicit in the walkthrough.
- Moved the four MCP client recipes into the agent quickstart, added the
  operator continuation workflow, and aligned product and installation docs.
- Corrected the package license classifier to match the Apache-2.0 license.
- Replaced the README overview and repository social-preview asset with the
  updated supervised-delivery graphic, including its optional operator workflow.

Surfaces affected: readme, onboarding, public_metadata, root_changelog

## 2026-08-15 — Approve command names the pending gate (plan 2026-08-10-001)

### Fixed

- The printed `dontpanic approve <plan> <gate>` command now names the gate the
  supervisor actually paused on, not the stage label (`general`, `upfront`)
  that used to appear in its place. Paste it and it clears the blocking gate.

Surfaces affected: cli, inbox, notify, readme, root_changelog

## 2026-08-15 — Approval gates ask in product terms (plan 2026-08-09-002)

### Changed

- When a run pauses for your approval, the prompt leads with **what changes**,
  **who feels it**, and **what approving does** — not the plan id and gate
  name. Those identifiers are still there, one line down.
- If a feature never declared who feels the change, the prompt says
  "User impact not declared for this feature." It does not invent a claim.

Surfaces affected: cli, inbox, notify, dashboard, readme, root_changelog

## 2026-08-14 — Lock scores the outcome, and slices scale to the work (plan 2026-08-13-001)

### Added

- A plan locks when it names an **outcome** — who can now do something they could
  not before. A fix may `inherit` its parent's outcome and declare only the delta.
- A feature can carry its own cheap **proof** (`walk`, `request`, `named_test`,
  `probe`). A feature that is independently testable or deployable is already a
  slice, so a plan whose features each carry a proof needs no separate slice list.
  Slices are a sizing decision, not required ceremony.
- Proofs you skip are recorded as **accepted gaps** and checked at close, rather
  than blocking the lock.

### Changed

- Lock **refuses** when it cannot record its score: the plan stays draft and the
  exit code is nonzero. It previously warned "lock proceeds unrecorded" and
  returned success — an exit-zero lock that had just said its gaps went unrecorded.
- Close holds you to the obligations recorded **at lock time**, matched by the
  features a slice names as its proof rather than by position, so renumbering or
  reordering slices no longer changes what close asks for.

### Fixed

- A deleted or corrupted lock record is no longer indistinguishable from a plan
  locked before lock records existed. Missing-with-a-receipt, corrupt, and altered
  all refuse close; genuinely legacy plans close exactly as before.

## 2026-06-22 — Upgrade-readiness layer in `dontpanic doctor` (plan 2026-06-21-001)

### Added
- **Upgrade-readiness surface in `dontpanic doctor`.** Doctor is now
  changelog-aware about upgrades, driven by a structured release manifest
  ([`docs/upgrade/releases.json`](docs/upgrade/releases.json)). Plain `dontpanic
  doctor` emits one concise WARN with the count of pending upgrade actions and the
  remediation command; `dontpanic doctor --upgrade` renders the full report led by
  a version/update summary (installed_commit, latest_release_id, last_seen_release,
  pending_required, pending_advisory, update_state); `dontpanic doctor --upgrade
  --json` emits that summary plus `required[]` / `advisory[]` / `migration_status[]`
  with exact copyable commands. Required actions reflect a live detection
  **status_probe** gated by an **applies_when** predicate — never the marker (a
  probe-failing required action stays pending across `--acknowledge`).
- **`dontpanic doctor --acknowledge`.** Advances the per-instance marker
  (`~/.dontpanic/upgrade-state.json`: last-seen release/commit + dismissed
  advisories) to silence advisory noise. It never clears a probe-failing required
  action. First run bootstraps the marker to the latest release and shows only
  `show_on_first_run` advisories, so a fresh instance is not flooded; required
  actions still surface via their probes.
- **Dashboard upgrade-status row.** The operator console / dashboard gains a
  persistent version/update-readiness STATUS row (Tools & Setup / Health) from the
  same summary — "up to date" / "N upgrade actions pending" / "last acknowledged …"
  — present even in the up-to-date case, with ActionItems as the drill-down
  (probe-failing required → `needs_action`, advisory → `advisory`).
- **Release manifest contract + authoring guide.** `docs/upgrade/releases.json`
  (validated by `upgrade-releases.schema.json` + the `UpgradeManifest` Pydantic
  model) is the machine source of truth for upgrade intent — each release declares
  required/advisory actions with exact commands, applicability + satisfaction
  predicates, and operator copy. [`docs/upgrade/README.md`](docs/upgrade/README.md)
  documents the full action field set, `show_on_first_run` + first-run policy, how
  to add a predicate, the baseline scope, and the **no-mutation** v0 boundary
  (doctor detects + explains + prints commands; it never runs the migration
  itself).
- **Advisory CHANGELOG ↔ manifest drift lint** (`upgrade_drift_lint.py`).
  Warn-only and baseline-scoped: it asserts every operator-visible CHANGELOG dated
  section after the manifest baseline has a matching `releases.json` entry. It
  never blocks in v0.

Surfaces affected: cli_help (`dontpanic doctor --upgrade` / `--upgrade --json` /
`--acknowledge`), doctor, dashboard, onboarding, root_changelog, release-impact
docs.

## 2026-06-17 — Experience Readiness Gate: consumer-outcome enforcement at close (plans 2026-06-15-001 / 2026-06-15-002 / 2026-06-14-002)

### Added
- **Evidence typing vocabulary (2a-core, plan 2026-06-15-001).** Shared closed
  enums an EvidenceRef can now carry — `surface_class` (8 values across two
  families: human = read_only_ui / interactive_ui / mobile_app / cli_human; agent
  = agent_mcp_tool / cli_agent / external_integration / service_batch),
  `evidence_class`, `consumer_family`, `data_provenance` (seeded | real |
  degraded), `availability`, `degraded_mode` — plus a typing rule
  (`check_journey`) that says which evidence classes a given surface + claim kind
  requires. Fail-closed enforcement applies to agent-family surfaces today; a
  human surface lacking the structured fields is `not_yet_typed`, never invalid
  (shared vocabulary now, agent enforcement now, human-producer typing later).
- **Degraded-honesty + cross-surface agreement checker (plan 2026-06-15-002,
  "001").** `check_degraded_honesty` verifies that when a required data source is
  down, every declared family degrades *honestly* (an explicit
  `availability=unavailable` signal) — one family masking an outage while another
  degrades is `degraded_dishonest`; a degraded mode not in the journey's
  `allowed_degraded_modes` is dishonest; the human-vs-agent views for the same
  `(objective, data_source)` must agree. A real, non-seeded journey-EXECUTION
  ref is required for a journey to count as proven — a set of only
  unavailable/typed-skip evidence is honest about being down but not a success.
- **Close-time `consumer_outcome_gate` (plan 2026-06-14-002, "002").** A pure,
  deterministic gate that `dontpanic plan close` runs BEFORE the active→completed
  flip and independently of the cross-model audit triage. It activates when a
  plan opts in, declares a consumer journey, has a product-class `goal_type`, or
  `product_metadata` (parsed from plan.md `delivery_class`) marks it
  product-class. When active and a consumer-journey-bearing plan has a declared
  outcome that is unproven — and not structurally deferred (an objective-contract
  `non_goal` naming `{journey, consumer}`) or operator-dispositioned (a structured
  `consumer_outcome_dispositions[]` record; prose never satisfies) — the close is
  **blocked**. A product-class plan with no consumer journey emits an advisory
  `no_consumer_journey_declared`; a substrate plan opted in with no journeys emits
  an advisory `substrate_opt_in_advisory`; neither blocks. Posture is gated on
  *has a consumer journey*, never on `goal_type` alone.
- New `gap_class` taxonomy entries: `consumer_outcome_unproven` (blocking),
  `consumer_outcome_pending` (advisory), `no_consumer_journey_declared`
  (advisory), `substrate_opt_in_advisory` (advisory).

### Changed
- `dontpanic plan close` can now refuse to close (or flag) a product-class /
  consumer-journey-bearing plan whose user-facing outcome was not proven on a
  real surface. Plans with none of the activation triggers (substrate work, no
  consumer journeys, not opted in) are unaffected — the gate is a no-op for them.
  A required human family that is `not_yet_typed` is recorded as `pending`
  (advisory) rather than blocking, *except* when it is the only evidence for a
  human-only journey — there it is unproven and blocks, so a human-facing claim
  with zero proof is never silently passed.

Surfaces affected: cli (plan close behavior), root_changelog

### Added
- New `dontpanic integrations` command group:
  - `dontpanic integrations smoke <integration>` — runs an integration smoke. The
    bundled `static-dashboard` smoke is render-proof: it runs the real dashboard
    build over exported state and asserts the producer cards reach the BUILT
    `what-now.json` artifact (not just parseable state JSON), recording a
    pass/fail evidence record.
  - `dontpanic integrations attest <integration> --action <action-id> --outcome passed|failed [--note]`
    — records an operator attestation for steps whose proof lives outside the
    repo (Firebase deploy, external/realtime smokes, credential setup), so every
    integration evidence record is attributable to a specific catalog action and
    no evidence file is ever hand-edited.
- Integration ActionItems in the dashboard / operator console: one truthful card
  per integration step (static-dashboard smoke, Firebase functions deploy +
  realtime smoke, Discord webhook, Linear credentials) carrying its exact or
  display-only command, required credential env-var NAMES, and evidence
  expectation. Gated steps render with their trigger condition and never
  auto-execute; an always-rendered status item shows each integration's derived
  status (pending → configured → deployed → smoke-passing) so cleared
  integrations stay visible.
- Append-only integration evidence under `$DONTPANIC_HOME/integrations/evidence/`
  (one JSONL file per integration; 0600/0700; secrets scrubbed) — the sole
  channel that drives integration status and clears the action cards.

Surfaces affected: cli_help, root_changelog, dashboard

## 2026-06-06 — README rewrite for clarity and reader-first voice

### Changed
- Full editing pass on `README.md`. It now opens with a plain-language framing
  (code review, CI, and an approval queue, for the case where the author is an
  AI) so a non-engineer lands softly, then keeps the mechanics specific for
  practitioners. The before/after became one real terminal transcript, formulaic
  phrasing and symbol-as-connector usage were cut, and the section rhythm was
  varied. No command, flag, path, or capability changed.

Surfaces affected: README

## 2026-06-05 — Applicable-conventions disposition gate (plan 2026-06-05-004)

### Added
- `dontpanic plan-review` emits an advisory **conventions-disposition** block when a
  plan declares one or more surfaces whose sufficiency pack has undisposed / invalid /
  applied-without-evidence items. The plan records dispositions in a per-plan
  `conventions.json` ledger (one of `applied` / `not-applicable` / `deferred` /
  `waived`, with a reason required for the last three). Advisory only — warn-only in
  v0, never blocks the verdict or exit code, and stays silent for plans that declare
  no surface or whose ledger is complete.
- A canonical surface vocabulary + alias map turns lint tags, QA surface classes, and
  skill `applies_to` values into one of a fixed set of canonical surfaces; the matched
  applicable skills feed the ledger's expected items (awareness → accountability).

Surfaces affected: plan-review (CLI)

## 2026-06-05 — Dashboard design system v0: shared component layer + Repair rebuilt (plan 2026-06-05-003)

### Added
- A shared dashboard component layer (`dashboard/components.css` + render helpers):
  token scales (spacing, type, semantic status colors, focus ring) and the approved
  primitives — Button, CopyCommand, Card, StatTile/StatStrip, SectionHeader, Banner,
  Skeleton — so pages compose primitives instead of hand-rolling markup.
- Shell accessibility: a `<main>` landmark, a skip-to-content link, and a global
  `:focus-visible` ring.

### Changed
- The **Repair** tab is rebuilt as the worked example: it now LISTS the per-item
  repair set grouped by safety class (auto-safe / human-required / blocked-external /
  info) instead of showing only aggregate counts, every action is a copy-command with
  an honest "Copy …" label and copied/failed feedback, and it distinguishes
  populated / empty / zero / corrupt states. Still read-only — it copies commands and
  never executes.
- Nav order is task-priority: Needs Attention · Repair · Work · Health · Architecture ·
  Tools & Setup · Preferences (Health moved ahead of Architecture).

### Removed
- The four orphan dashboard pages (command-center, financial, cloud-costs, security)
  and their stylesheets, which were not in the live nav yet still loaded and silently
  restyled the live pages via last-wins cascade. A guard now keeps `index.html` loading
  page CSS only for registered pages.

Surfaces affected: dashboard

## 2026-06-05 — QA sufficiency contract + advisory surface lint (plan 2026-06-05-002)

### Added
- `docs/qa-sufficiency-contract.md` — a QA sufficiency standard: a feature's test
  must ENTER THROUGH THE REAL SURFACE the user / agent / external system uses, and
  the proof must match the claim's surface. Enumerates 8 surface classes (read-only
  UI, interactive UI, mobile iOS/Android, CLI, agent/MCP tool, mutation, external
  integration, service/batch) with each one's required entering-surface proof, the
  governs-not-executes boundary (DontPanic verifies the NAMED proof; the project's
  own toolchain runs it — no iOS simulator / Android emulator / foreign browser in
  DontPanic's loop), and the explicit iOS/Android UI-journey rule.
- `plan-review` emits an advisory `surface_proof_missing` warning when a feature
  makes a surface-facing claim but names no entering-surface test/evidence. Advisory
  only — it never blocks in v0, and is quiet on features with no surface-facing claim
  or that already name a proof.

### Changed
- The dashboard test harness is the worked instance of the contract: nav/loader
  tests now import the real shell symbols (the exported `pageModules` +
  `createJarvis()`) instead of copied routers / re-declared page lists, and a
  real-state → real-shell journey test boots the dashboard from producer-generated
  state. Test-suite hardening only — no runtime behavior change to the dashboard.

Surfaces affected: plan-review (CLI), internal standards docs

## 2026-06-05 — Capability setup cards show resolving guidance + Global tools (plan 2026-06-05-001)

### Fixed
- Capability "Setup incomplete" cards in the dashboard and `what-now` now emit the
  resolving command `dontpanic capabilities setup <id> --print-steps` (labelled
  "Show setup steps") instead of the read-only `capabilities status <id>` diagnostic,
  which only reported state and never advanced setup. Card detail now lists the
  concrete setup steps (`setup_steps[].what`) instead of `missing:` jargon.
- Install-level capabilities ("Global tools") now appear in the All-Projects / fleet
  view. They were previously dropped from `fleet-what-now.json` (the fleet build only
  aggregated per-project caches, while install-level capabilities live in the
  DontPanic repo). They are now tagged `global_tool_setup` and rendered as a dedicated
  "Global tools" section — distinct from per-project "Tracked projects" — and deduped
  so a capability is never doubled into a project group. Health labels install
  readiness "Global tools".

Surfaces affected: dashboard, operator-console / what-now

## 2026-06-04 — Agent command surface + skill guidance (plan 2026-06-03-001)

### Added
- `dontpanic agent commands` — read-only command that prints DontPanic's command
  inventory as stable JSON (path, class, audience, examples, prerequisites) so an
  outer harness or interactive agent can discover what's automatable without
  scraping `--help`.
- `dontpanic agent guide` — a version-matched, offline "start here" operating
  guide for agent/harness environments that can't reach the live brief.
- Bare `dontpanic` / `dontpanic --help` now opens with a "Start here (for AI
  agents)" block pointing at `agent brief` / `agent commands` / `agent guide`,
  and the most-touched workflow help pages (lock, dispatch, approve, …) carry
  class-specific agent guidance (read-only vs mutating vs gated).
- `doctor` gains an advisory `skill-rubrics` probe: it flags high-value skills
  that lack an invocation rubric. Advisory only — it never blocks readiness or
  escalates the doctor exit code.

### Changed
- A regression gate now refuses to ship a new top-level command (or a newly
  automatable example) without a matching entry in the command-guidance
  inventory, so the agent surface can't silently drift from the real CLI.

Surfaces affected: CLI commands, CLI help, doctor, capability/skill manifests

## 2026-06-03 — Control-plane action spine + honest agent roles (plan 2026-06-02-001)

### Added
- `ActionItem` — DontPanic's single canonical control-plane action contract —
  gains five human-facing fields: `audience[]`, `dedupe_key`, `reversible`,
  `plain_consequence`, and `dashboard_url`. `dedupe_key` (not `id`) is now the
  dedup authority across surfaces.
- `dontpanic agent status` now reports three INDEPENDENT capability booleans —
  `can_operate` (drives DontPanic), `can_be_dispatched` (worker executor), and
  `can_orchestrate` (spawns sub-agents) — instead of conflating operator and
  worker. Detection/reporting only.

### Changed
- The dashboard, CLI/JSON (`what-now`), and the onboarding agent-brief managed
  block now all render from the same `ActionItem` contract, deduped by
  `dedupe_key`, with secret-shape scrubbing enforced at the render boundary.
  This closes a gap where `what-now --format json` previously emitted an
  unsanitized legacy payload.

Surfaces affected: CLI commands, CLI/JSON output, dashboard, agent-brief / AGENTS.md

## 2026-06-03 — Operator-finish close path + convergence-delta breaker (plan 2026-06-02-002)

### Added
- `dontpanic close` accepts honest terminal classes beyond
  `stopped_no_progress` — including the operator-finish close for work an
  auditor signed off but that never reached an automated `passes:true` — so a
  legitimately-done plan no longer has to be forced through the no-progress
  path.

### Changed
- The `no_progress` circuit breaker now treats a round whose auditor findings
  change materially from the prior round as **progress**, not stagnation —
  preventing premature stops while real iteration is still happening.
- The patch-completeness gate now surfaces a new IMPLEMENTATION module that a
  dispatch imports but never tracked in git (e.g. a freshly-added helper),
  catching "it works on my machine" gaps before close.

Surfaces affected: CLI commands, supervisor close/convergence behavior

## 2026-06-03 — Plan-review scope governance + config-readiness (plan 2026-06-01-001)

### Added
- `dontpanic plan-review <plan>` — a free, deterministic scope lint over every
  feature: flags over-scoped features (too many surfaces / acceptance criteria),
  exemplar-or-weak acceptance criteria, and undeclared command/flag/symbol
  prerequisites. Read-only; `--format text|json`; exits non-zero only on a
  block-severity flag.
- `dontpanic plan-review <plan> --since <git-ref|path>` — the mid-development
  scope-delta lint: classifies each changed feature as **sharpen / expand /
  split** against a prior `features.json` snapshot and exits non-zero when the
  scope-change protocol refuses a change (a budget-busting expand of a locked
  feature, or a lossy split).
- `dontpanic plan lock --design-review` — opt-in cross-model design-review
  volley that red-teams a plan's decomposition (oversize / hidden coupling /
  underspecified AC / missing prereq / dependency order). Advisory: it prints a
  verdict and never blocks the lock. Also auto-suggested when the lint is
  uncertain.
- `dontpanic dispatch-from-plan --acknowledge-cross-feature <reason>` — records a
  rationale to pass the new cross-feature-edit check when a shared-file edit is
  intentional.

### Changed
- **Plan lock** now runs a pre-lock scope gate: a feature carrying a
  block-severity scope flag refuses the `draft → active` transition unless
  `--allow-oversize <reason>` records a rationale in `decisions.jsonl`.
- **Patch-completeness** (signoff time) now flags a `cross_feature_edit` when a
  dispatch's diff touches files owned by a *different* feature than the one being
  implemented, naming the foreign feature and paths.
- **Config readiness** is now an actionable pre-flight: a malformed/empty
  `quota_caps.json` or an invalid role value surfaces a clean failure with a
  runnable remediation command (and dashboard pointer) before any paid work —
  at dispatch *and* at the plan-close goal-completion audit — instead of a raw
  schema crash mid-run.
- README: the "Circuit breakers" line and the shipped-checklist now read **8**
  breakers (adds `environmental_blocker`, which was already in the engine); a
  new "Scope governance" capability row and a same-family-multi-agent
  (Dynamic Workflows / Managed Agents) vs. cross-vendor meta-harness contrast
  were added.

Surfaces affected: CLI commands/flags (`plan-review`, `plan lock`,
`dispatch-from-plan`), supervisor patch-completeness, plan-lock gate, README.

## 2026-06-02 — Dashboard serve singleton guard + status helper (plan 2026-05-30-001 F010)

### Added
- `dontpanic dashboard serve --replace` (alias `--force-single`): intentionally
  stop a live dashboard serving the same DontPanic home and take over. Use it to
  recover when a previous server is stuck. It waits for the old process to exit
  (escalating to SIGKILL if it ignores the graceful stop) before binding, so
  replacing a server on the same port no longer races the port release.
- A dashboard status helper that one-answers "is a dashboard running, and at what
  URL?" — returning the active URL plus recorded project/scope when live, or the
  exact `dontpanic dashboard serve` command when not. `dontpanic config
  inventory` and `dontpanic what-now` now route their dashboard discovery through
  this single helper, so the two surfaces never disagree.

### Changed
- Starting a second `dontpanic dashboard serve` for the same home is now refused
  with an actionable message naming the already-running URL (open it, or pass
  `--replace`), instead of silently stacking another local server. The guard is
  per-home, so an ordinary same-port conflict in a different home still surfaces
  as a normal bind error.
- A crashed serve leaves a stale singleton record; the next `serve` prunes the
  dead-pid record automatically and is admitted, so `--replace` is only needed
  when the old server is genuinely still alive. `--once` and Ctrl-C shutdown both
  clear the record.
- README "Onboard An Agent And A Repo" / "Dispatch Real Work" and
  `docs/GETTING_STARTED.md` now document the complete new-agent / new-repo
  onboarding flow (`agent brief`, `projects add --onboard`, role assignment,
  `config inventory`, `doctor --agent|--project`, `skills recommend`, `what-now`,
  `orchestrate`) and the operator-vs-worker distinction plus the dashboard
  decision flow. The README quickstart's `projects add` example now uses
  `--onboard` (was the stale `--init-config`).

Surfaces affected: ux, infra, readme

## 2026-05-30 — Operations guidance + no-paid finalizer (plan 2026-05-30-001 F007)

### Added
- `dontpanic what-now <plan> [--feature F] [--format text|json] [--dashboard-url URL]`:
  read-only operations guidance that turns a blocked unit of work into a short
  typed decision set — recommended action plus alternatives, an exact command
  where one is safe and validated, a rationale, a risk band, and whether a human
  must confirm. Covers quota cooldown (wait-until + redispatch + raise-ceiling
  alternative), budget ceiling, admission threshold, max_iterations
  remaining/exhausted, a signed_off feature paused at `pre_merge` (offers the
  no-paid finalize once `pre_merge` is cleared), no-progress stops, and setup
  friction (register/onboard, refresh brief, reconcile homes, unsupported worker
  role, human-required config).
- One response-level dashboard affordance per `what-now` output: the active URL
  when a dashboard is running, otherwise the `dontpanic dashboard serve` start
  command — shown once, referenced (not repeated) by individual choices.
- The same typed `ActionChoice` data backs both the CLI text and the dashboard
  ActionItems, so budget/iteration guidance never drifts between the two.

Surfaces affected: ux, infra

## 2026-05-24 — Event messaging v1 (plan 2026-05-24-004)

Layered, value-first notifications across every operator-visible sink. The
supervisor still emits the same INBOX entries (truth-of-record unchanged),
but live notifications now render through a per-event translation table
that produces a headline / why-it-matters / action / technical-details
block consistently across Discord, terminal-notifier, INBOX rendered
annotation, and a new dashboard sidecar.

### Changed
- **Discord** posts upgrade from a single content-string to a rich embed
  with a value-first title, a description, a copyable `Run:` field
  carrying the exact CLI command, a footer linking to the evidence URI,
  and a color drawn from the IA value-language 4-band taxonomy
  (`needs_action` red, `advisory` amber, `info` slate, `ready` green).
  The 2000-character payload limit is enforced by trimming description /
  footer first; `exact_command` is never truncated.
- **Terminal-notifier** banner title rebrands from `Jarvis [{plan_id}]`
  to `DontPanic [{plan_id}]`. Banner body is now the rendered headline
  (the same one-sentence value-first label every other sink uses) rather
  than the first 140 chars of the supervisor body string.
- **INBOX.md** gains an additive rendered-annotation block after every
  live or dashboard-action event — the raw header / body entry that
  `append_event()` writes is unchanged, but a follow-up block surfaces the
  same headline / why / action / technical-details a Discord embed
  carries, complete with `<details>Technical details</details>` fold.
  Operators reading INBOX.md in any editor see the layered view inline.

### Added
- **Dashboard event-actions sidecar.** Notification flow now writes one
  `ActionItem`-shaped JSON line per rendered event to
  `~/.dontpanic/dashboard/event-actions.jsonl`. The dashboard build and
  the operator-local cache writer (`operator_console.write_cache()`) both
  merge this sidecar into `what-now.json` alongside provider-derived
  items, so `dontpanic dashboard` surfaces event-driven action items
  (e.g. `gate_hit`, `breaker_tripped`, `verdict_mismatch`) alongside the
  existing gate / capability / reconcile rows.
- **Six new event surfaces.** Currently-silent INBOX events now also
  dispatch live notifications: `verdict_mismatch`,
  `no_progress_classification`, `environmental_blocker_short_circuit`,
  `verdict_blocked_reconciled`, `gate_state_reconciliation_failed`,
  `architecture_regen_failed`.
- **Brand-drift translation at the render boundary.** Legacy
  `jarvis approve …` / `jarvis-orchestrate approve …` / `Jarvis [...]`
  strings emitted by source bodies are rewritten to the `dontpanic`
  equivalents in every rendered surface. Source body strings are not
  edited — translation is pure at render time.
- **Render-boundary sanitization.** Sidecar writes raise on any
  secret-shape match (operator-fixable before persistence). Live
  notification paths (Discord, terminal, INBOX annotation) substitute
  matches with `[REDACTED]` instead of raising, so the supervisor cannot
  fail-hard on a transient ping with secret-shaped content.
- [`docs/event-messaging-authoring-guide.md`](docs/event-messaging-authoring-guide.md)
  — how to add a new event kind, set a disposition, reference the IA
  copy map, validate an exact-command via the token-only harness, and
  regenerate the cross-channel snapshot fixtures.

### Honest-commands rule
Events without a canonical CLI remediation (`verdict_mismatch`,
`gate_state_reconciliation_failed`, generic `error`) render with no
`exact_command` and an explanation-only `why` paragraph rather than a
fake command. The renderer validates every non-null command through the
token-only validator before placing it on the wire.

Surfaces affected: Discord webhook payload (single-content → rich embed,
new color taxonomy, new field layout); terminal-notifier banner title
rebrand; INBOX.md format (additive rendered block, raw entry unchanged);
dashboard `what-now.json` (new event-derived ActionItem source); operator
home `~/.dontpanic/dashboard/event-actions.jsonl` (new file).
## 2026-05-24 — Dashboard Architecture Explorer v1 (plan 2026-05-24-002)

### Added
- Local dashboard now ships a first-class **Architecture** tab — an
  interactive swimlane flow map sourced from
  `docs/architecture/architecture.json`. The tab renders modules, plans,
  capabilities, dashboard pages, CLI commands, and authored / derived
  flows on a deterministic SVG canvas with a right-side flow rail,
  numbered step inspector, persistent legend, search + at-least-three
  filters, hover labels, click-to-detail provenance panel, and zoom/pan.
- `dontpanic dashboard build` writes a stable, agent-readable
  architecture view-state cache per project at
  `dashboard/state/projects/<project>/architecture-view-state.json` plus
  an All Projects fleet variant. The shape (lanes, nodes, edges, flows,
  steps, filters, insights, validation_warnings) is the canonical
  agent-facing contract — no DOM scraping required.
- Authored flow input: optional `docs/architecture/flows.json` whose
  steps reference architecture-graph node IDs. Missing references render
  as visible validation warnings on the tab rather than silent
  omissions.
- Honest stale / missing / absent / per-project-missing freshness
  states. Each renders an explicit empty card with plain-language
  explanation, source path, last `generated_at`, and the exact
  `dontpanic architecture regen --with-html` command — copyable by the
  operator. The dashboard never auto-regenerates the architecture
  artifact.
- All Projects mode renders a project-card grid with per-project
  freshness badges and "open map" affordances; DontPanic does not merge
  unrelated repo graphs into one architecture map.

### Changed
- Dashboard nav promotes Architecture from the V0 "future surfaces" row
  to a first-class tab; `dashboard/README.md` documents the tab's usage,
  command-emitter / no-auto-regen boundary, project/fleet behavior, and
  test/evidence map.

Surfaces affected: dashboard (new Architecture tab + nav), CLI help
(`dontpanic dashboard build` writes architecture view-state cache),
public dashboard documentation (`dashboard/README.md`).

## 2026-05-23 — Planning intelligence v0 (plan 2026-05-23-007)

### Added
- `dontpanic next` (already shipped in plan 2026-05-23-007 F002): read-only
  parallel-readiness recommender. Repo and fleet scope, JSON and text output.
- Release-impact advisory surfaced inside `dontpanic next` output: maps
  draft-time plan intent (`surfaces`, `allowed_paths`, feature step path
  tokens) to suggested docs/release update surfaces. Lock-time advice uses
  git diff when available. Advisory only — does not block dispatch or lock.
- `docs/RELEASE_IMPACT.md`: path/surface pattern table and full release-impact
  checklist covering README, onboarding/getting-started, architecture map,
  dashboard, capability manifests, CLI help, schemas, and public metadata /
  social preview.
- Root `CHANGELOG.md` (this file) plus a documented relationship to
  `claude/shared/CHANGELOG.md`.
- `docs/AUTHORING_PLANS.md`: now links to `docs/RELEASE_IMPACT.md` from the
  release-impact prompt and from the roadmap-vs-plan guidance.

### Changed
- README "What You Get" and dispatch workflow now mention `dontpanic next` and
  release-impact advisory behavior so the public docs reflect the planning
  intelligence surface.

Surfaces affected: CLI help (`dontpanic next` output), README, authoring docs,
release-impact docs, root changelog convention.
