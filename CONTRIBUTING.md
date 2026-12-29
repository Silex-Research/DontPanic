# Contributing to DontPanic

DontPanic is in public alpha. Issue reports, plan critiques, documentation
fixes, and small focused PRs are welcome. Larger changes should start as a plan
under `docs/plans/`.

## Quick Setup

1. Clone and install from the lockfile:

   ```bash
   git clone https://github.com/Silex-Research/DontPanic.git
   cd DontPanic
   python3 -m venv .venv
   source .venv/bin/activate
   python3 -m pip install --upgrade uv
   uv sync --locked --extra dev          # add --extra firebase for backend evidence work
   source .venv/bin/activate
   ```

   `uv.lock` governs development and CI installs: `--locked` refuses to run
   if the lock is stale against `pyproject.toml`. After changing a dependency
   in `pyproject.toml`, run `uv lock` and commit the updated lock in the same
   PR. Plain `pip install -e ".[dev]"` still works for a quick look, but it
   resolves fresh and is not what CI tests.

2. Configure local roles:

   ```bash
   dontpanic setup --implementer claude --auditor codex --goal-auditor codex
   dontpanic setup --implementer claude --auditor codex --goal-auditor codex --yes
   ```

3. Verify the local surface:

   ```bash
   dontpanic --help
   dontpanic doctor --skip-auth
   python3 claude/shared/schemas/v1.0/validate.py examples/plans/hello-dontpanic
   ```

Cloud CLIs are optional unless your change touches Firebase/backend evidence or
project-specific deployment paths.

## Local CI Equivalent

One command runs the checks and prints the duration and exit code of each:

```bash
./scripts/verify.sh --fast   # while you work: lint, plus quick and related tests
./scripts/verify.sh          # before opening a PR: everything
```

The full run is `ruff check`, `ruff format --check`, the whole pytest suite in
parallel shards, and the other gating steps of `.github/workflows/ci.yml`
(`bootstrap.sh` syntax, schema imports, `dontpanic_doctor.py --skip-auth`, the
regression evals and the sanitization check). It exits non-zero if any check
fails and prints where the logs are. `--shards N` sets the number of pytest
processes and `--json PATH` writes the results to a file.

- **Lint fails on new problems only.** Some older files have findings or are not
  formatted, so each changed file is compared, line by line, with its version
  where your branch left `origin/main` (set `VERIFY_BASE` to compare with another
  ref). Problems on lines you did not touch are counted and do not fail. If you
  edit a statement that has a problem, fix it. CI does not run ruff, so this is
  the only lint gate.
- **`--fast` is not the gate.** It skips slow test files unless they changed or
  mention a file you changed, and it runs no CI step other than tests.
- **Shards are balanced by `scripts/verify_timings.json`**, seconds per test file.
  `--fast` also uses it to tell which files are slow. A file that is not listed
  counts as quick. When you add a slow test file or a listed time is far off, edit
  the file by hand; the times never decide whether a check passes.
- **A check passes only when what it started is gone.** The shards and the other
  gating steps each run in a process group of their own. When one finishes, or you
  stop the run (Ctrl-C, Ctrl-\\, a closed terminal or SIGTERM), whatever is left in
  its group is stopped. If the group is not confirmed gone, the check fails and
  names it. Two things are out of reach, so look for leftover processes yourself:
  - A process that leaves its group with `setsid()` or `setpgid()` can keep
    running, even after a run that passes. `subprocess_runner.py` in
    `scripts/dontpanic_orchestrate/` starts agent CLIs that way today, and
    `tests/test_subprocess_runner.py` runs it. That matters most when you stop a
    run in the middle of such a test.
  - SIGKILL of `verify.sh` itself prevents the cleanup.

If any check fails, fix it. There is no allowed-failure lint job.

## Eval suites

Two offline suites live in `scripts/dontpanic_orchestrate/smoke/scenarios/`:

- **regression** — must stay green. `scripts/run-eval-suite.sh regression`
  failing fails CI. Add a scenario here only after it has been stably passing
  as a capability scenario.
- **capability** — may fail. `scripts/run-eval-suite.sh capability` never
  fails the build. New recorded failures start here (`suite: capability` in
  that scenario's own `scenario.json`).

Set `suite` in the scenario file. There is no default. See
`docs/authoring-corpus-scenario.md`.

## Dependency Maintenance

Dependabot (`.github/dependabot.yml`) manages weekly updates with two distinct
framings:

- `github-actions` pins are security-owned. Dependabot should rotate the SHA
  and tag comment together. Do not hand-update workflow pins unless the bot is
  unavailable and you have verified the new SHA.
- `pip` dependencies are now declared in `pyproject.toml`. A green dependency
  PR still needs normal review; it is not automatic supply-chain signoff.

## Review evidence

Merging to `main` requires one approving review from a code owner and the two
required CI contexts (`Python — tests + schema + security`, `Shell —
bootstrap.sh syntax + arg validation`) green on the PR's **current head**.

What does not count as review evidence:

- A CodeRabbit comment that says "Review limit reached" or otherwise reports a
  skipped review. Treat that PR as **not reviewed** by the bot, whatever colour
  any bot status shows. The repo's `.coderabbit.yaml` disables the legacy
  commit status so this cannot appear as a green check.
- A green check on an older commit. Dependabot force-pushes; a run on the
  previous head says nothing about the new one.
- A green dependency PR on its own (see Dependency Maintenance above).

## Gate Management

Plans can declare `human_gates: [pre_impl, pre_merge, ...]`. Before dispatch,
the supervisor checks declared gates plus active circuit breakers and admission
defers. Unmet gates pause the volley with an `INBOX.md` event.

Clear one gate:

```bash
dontpanic approve <plan-id> <gate>
```

Clear one gate via the resume alias:

```bash
dontpanic resume <plan-id> --gate <gate>
```

Bulk-clear only after reviewing the full unmet set:

```bash
dontpanic resume <plan-id> --all
```

Bare `resume <plan-id>` exits 2. Gate clearance does not auto-dispatch; rerun
`dontpanic dispatch-from-plan <plan-id> --feature F001 --confirm` after review,
substituting the intended feature ID.

## Plan-Driven Changes

Significant changes are gated by a plan directory:

- `plan.md` — frontmatter, target, scope, non-goals, sequencing.
- `features.json` — machine-checkable acceptance source of truth.
- `decisions.jsonl` — append-only decision log.
- `audit/` and `evidence/` — machine and human proof.

Start with [`docs/AUTHORING_PLANS.md`](./docs/AUTHORING_PLANS.md) and the safe
sample at `examples/plans/hello-dontpanic/`.

## Testing

- Tests live in `scripts/dontpanic_orchestrate/tests/test_*.py`.
- Tests isolate `~/.dontpanic/` and legacy `~/.jarvis/` state per test.
- Tests that wait on a real thread, socket or process take their limits from
  `tests/_timing.py` and poll with `wait_until`, not with a fixed `sleep`.
  Builds often share a machine, and a short limit fails there for no reason.
- Each new module needs corresponding tests. Acceptance scenarios from the
  plan's `features.json` should be reflected as test cases.

## Commits

- Commit messages: short subject, blank line, body explaining why.
- Reference the plan and feature ID when relevant.
- One logical change per commit. Mid-feature work-in-progress commits are fine;
  squash before merging if the history is noisy.

## Reporting Issues

- Bugs: include the plan ID and feature ID, expected vs. actual behavior, and
  the test that should reproduce it.
- Schema/spec questions: reference the schema file under
  `claude/shared/schemas/v1.0/`.

## Code of Conduct

Participation is governed by [`CODE_OF_CONDUCT.md`](./CODE_OF_CONDUCT.md).

## Licensing

By contributing, you agree your contributions are licensed under Apache-2.0.
