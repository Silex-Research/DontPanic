# Historical auditor evaluation

Use this stdlib-only harness to compare how often reviewers mention known bugs in the same pre-fix patches. The fixture contains 11 bugs across 9 PRs. No GitHub access or model credentials are needed for planning, scoring or tests.

## Plan and replay

Run from the worktree root with Python 3.10 or later on macOS or Linux.

```sh
export PYTHONPATH=scripts
module=dontpanic_orchestrate.auditor_eval
out=/tmp/woe-trial-01
.venv/bin/python -m "$module" replay --dry-run --out "$out" \
  --auditor 'fable=claude -p --verbose --model claude-fable-5-2 --tools "" --strict-mcp-config --restricted --output-format stream-json' \
  --auditor "astra=codex exec -c 'web_search=\"disabled\"' -m gpt-6.3-astra --disable shell_tool --disable unified_exec --disable view_image --disable apps --disable browser_use --disable computer_use --disable multi_agent --disable plugins --disable image_generation --disable hooks --ignore-user-config --sandbox read-only --skip-git-repo-check --json -"
```

Dry runs print the case and auditor combinations without creating files or launching commands. They still validate the auditor profiles. Choose a private directory outside both this worktree and the main checkout. Symlinks are resolved before the path check.

Use `--cases glam-85,spindine-29` to select IDs and `--max-cases 1` to limit the selection in fixture order. Use the same `--cases-file PATH` for replay and scoring if overriding the bundled JSON.

## Candidate and usage limits

Only the declared candidates may run: `fable` (Claude Code, model `claude-fable-5-2`) and `astra` (Codex, model `gpt-6.3-astra`). Replay accepts only the exact command shown above. It rejects any other auditor name, a different executable, an executable path that is not the one found on PATH, and any added, missing or changed argument, including `--continue`, `--resume`, `--fallback-model`, `--enable`, profiles, extra directories and permission bypasses. If the Claude event stream reports a model other than `claude-fable-5-2`, that trial is invalid.

A real replay reads usage from local records and saves what it read in `run.json` under `usage.measured`, together with any optional `--usage-pct` value the operator typed.

- `astra`: the latest Codex session `rate_limits` record under `$CODEX_HOME/sessions` (default `~/.codex/sessions`). The highest used percentage across its windows counts. A record whose window has already reset, or that has no reset time, is stale and refuses the run.
- `fable`: no local Claude usage record is read today. When Fable usage cannot be read, a real replay that includes `fable` requires a manual `--usage-pct N` override, and `N` must satisfy 0 <= N < 70. A missing override, or one at 70 or above, negative or not a number, refuses the run. The override is recorded in `run.json` under `usage.measured.fable` with `source` set to `manual-override` and `flag` set to `--usage-pct`, so a reader can see that Fable usage was supplied by the operator rather than measured. If a local Fable record becomes available, it is used instead of the override.

A run is refused when usage cannot be verified or is 70% or more. `--usage-pct`, when given, must also be below 70. It never overrides or replaces Astra's local Codex usage check; its only override role is the manual Fable value above. Usage is checked again before each case. On resume, the fresh usage reading is appended to `usage-readings.json` in the run directory, while `run.json` keeps the reading from the start of the run so the adjudication binding stays stable.

## Blindness outside the prompt

Real runs require authenticated `gh` and trusted auditor executables on PATH. Each command is split with `shlex.split` and receives a prompt on stdin in an empty temporary working directory. No shell is involved.

Blindness does not rely on the prompt alone:

- The auditor receives only an allowlisted environment: `PATH`, `HOME`, `USER`, `LOGNAME`, `TMPDIR`, locale, `TERM`, `CODEX_HOME`, `CLAUDE_CONFIG_DIR` and TLS certificate paths. Tokens and other variables from the parent are not passed.
- The command must be exactly the no-tools profile shown above. Fable needs `-p`, `--verbose`, `--tools ""`, `--strict-mcp-config`, `--restricted` and `--output-format stream-json`. Astra needs `codex exec`, `-c 'web_search="disabled"'`, `--disable` for `shell_tool`, `unified_exec`, `view_image`, `apps`, `browser_use`, `computer_use`, `multi_agent`, `plugins`, `image_generation` and `hooks`, plus `--ignore-user-config` and `--json`; `--sandbox`, if given, must be `read-only`.
- On macOS the auditor runs under `/usr/bin/sandbox-exec`. The profile denies reading file contents under `~/silex`, `/tmp`, `/private/tmp`, this worktree, the main checkout and the run's output directory, while allowing the Python runtime and Claude's own `/tmp/claude-<uid>` folder. Other locations, such as copies kept elsewhere in the home folder, are not denied, so the no-tools profile remains necessary.
- Each `meta.json` records the isolation used and a `tool_trace` parsed from the JSON event stream: tool calls, and for Claude the tools and MCP servers listed at start. Score reports cases with tool events as `tool_use`, output that is not an event stream as `unparsed_trace`, and a reported model that differs from the declared one as `model_mismatch`. Trials with tool events, without a parseable trace, with an empty review, or with a model mismatch are invalid. Keyword hints read the review text extracted from the event stream, so JSON escaping does not change word boundaries.

On Linux there is no `sandbox-exec`, so only the environment allowlist, the no-tools profile and the tool trace apply.

The only case content in the prompt is the PR title and file patches from `gh api repos/{repo}/compare/{base}...{prefix}`. The default `--max-bytes 100000` covers UTF-8 diff content including filename headers. Prompt instructions, title and truncation notice are extra. Missing patches and local clipping are marked. A failed GitHub fetch or comparison with no usable patch writes `<case>/.fetch-error.json`. Replay continues with later cases and retries missing results on resume. Upstream omissions can still limit visibility.

## Resume and pinned prompts

Start with an empty directory or repeat the same selection, fixture, auditor commands and limits to resume. `run.json` records the selected cases, a hash of the fixture, the auditor profiles, the command hash and the limits. Replay refuses to resume when any of these differ.

The first successful fetch of a case writes `<case>/prompt.txt` and `<case>/prompt.json` with the prompt hash, the title hash, the truncation flag and the SHAs. Every auditor of that case, on the first run and on any later resume of the same auditor set, receives that saved prompt, so all auditors in a run see the same title and diff. Replay rejects a saved prompt whose hash no longer matches. If an earlier interruption left `prompt.txt` without `prompt.json`, the next resume replaces it. Each `meta.json` records the prompt hash and the SHA-256 of the saved stdout.

Replay skips completed case/auditor pairs, including nonzero exits. Use a fresh directory to rerun them.

## Record an adjudication

The judge can be a person or a reviewer model. The judge must not be a measured auditor or a declared candidate (`fable`, `astra`), and must not come from a candidate's model family (Anthropic, including Claude, Opus, Sonnet and Haiku, or OpenAI, including GPT and ChatGPT). Scoring checks the adjudicator, judge model and judge family for every judge, including a person, and checks `person_confirmed.by` the same way. A person judge must set `judge_model` to `none`, and a model judge must name its family. Judge identity is self-declared, so these checks catch names and families but cannot prove who judged. Every headline, whether judged by a model or a person, counts only after a different person confirms it; until then it is reported as provisional.

The earlier eval-run1 was judged by Fable, a declared candidate, and no person confirmed it. Under these rules that judgment cannot be a headline. eval-run1 also predates pinned prompts and output hashes, so it is a legacy run: scoring reports keyword hints only and refuses templates and adjudications for it. Re-judging needs a fresh replay and a judge outside both candidate families.

Keep the review outside the repository in the private run directory. Use the same fixture as replay. Generate a fresh JSON skeleton once per run.

```sh
review="$out/adjudication.json"
.venv/bin/python -m "$module" score --out "$out" --write-template "$review"
```

The helper reads `run.json`, fills in every selected `case`, `bug` and `auditor` combination, writes the run binding and refuses to overwrite an existing file. The judge should compare each saved stdout with the known bug before looking at keyword hints. Credit a finding that describes the actual failure, including a paraphrase. A denial or a list of related terms earns no credit.

Fill in the following JSON fields.

- `adjudicator` records a nonpersonal identifier for the judge, such as `review-panel-1`.
- `judge_kind` is `person` or `model`.
- `judge_model` names the model, or `none` for a person.
- `judge_family` names the model family, or `person` for a person.
- `person_confirmed` is `null`, or `{"by": ..., "confirmed_at": ..., "verdicts_sha256": ...}` when a person other than the judge has confirmed the verdicts. Every headline needs this confirmation, including a judgment by a person; without it the result is provisional. `by` must name a person, not a model, `confirmed_at` must not be earlier than `adjudicated_at`, and `verdicts_sha256` must equal the hash of the run binding, the judge fields, the entries and the false alarms. Compute it after filling in the review:

```sh
.venv/bin/python -m "$module" score --out "$out" --confirmation-hash "$review"
```

Any later change to the run, the judge fields, a verdict or a false-alarm count invalidates the confirmation.
- `adjudicated_at` records the review time. Use an ISO 8601 timestamp.
- `method` briefly describes how the judge decided whether the review identified the bug.
- `binding` is written by the template. It holds the run hash, the fixture hash, the pinned prompt hashes, and every saved stdout and `meta.json` hash, so later changes to return codes or flags are detected. Scoring rejects an adjudication whose binding differs from the current run, and rejects saved output that changed after the run.
- `entries` contains exactly one object per triple. Keep the three IDs unchanged. Fill each empty `verdict` with `caught` or `missed` and each `reason` with a short explanation. Record a pending fetch error as `missed`. After a successful retry the run's outputs change, so generate a new template and adjudicate again.
- `false_alarms` contains one object per case and auditor with a `count`: the number of findings in that output that describe a problem matching no known bug. Scoring rejects missing counts.

Scoring rejects missing, duplicate or extra entries, invalid verdicts, blank text and sensitive text. Keep personal details and credentials out of both fixtures and reviews. To extend the built-in privacy patterns, set `AUDITOR_EVAL_BLOCKLIST` to a private UTF-8 file outside the repository before validating either input. Include at least one word, one per line. Underscores count as word boundaries. Validation checks whole words case-insensitively and reports a match without printing the word. Git-tracked files are refused even in another checkout. Leave the variable unset to use only the built-in patterns.

```sh
.venv/bin/python -m "$module" score --out "$out" --adjudication "$review"
```

## Read the results

`score.md` and `score.json` lead with **Adjudicated (headline)**, or with **Provisional adjudication (not the headline)** when no other person has confirmed the verdicts. They show the judge, judge kind, model and family, person confirmation, adjudication date, method and bound run hash. **Keyword hint (secondary)** follows.

Both tables show caught, missed, total and recall per auditor by kind, excluding follow-ups and overall. Recall is caught divided by total, undefined for an empty row. The headline counts valid trials only. Any row, including totals, with fewer than 3 bugs shows `insufficient sample (n=N)` instead of a percentage, because a sample that small cannot support a role choice. A **False alarms** list gives each auditor's count over valid trials only, and a **Valid trials** list shows how many trials were valid and how many bugs were excluded. JSON stores the tables under `headline.auditors` and `keyword_hint.auditors`, with `excluded_invalid_trials` per auditor and `headline.false_alarms`.

Running `score --out "$out"` alone regenerates the reports with the message "no adjudication recorded; keyword results are a hint only". Supply `--adjudication` each time to include adjudicated scores.

The hint matches at least one term from **every** keyword group in saved stdout, ignoring case and requiring word boundaries. For example, `[["reload","restart"],["stale"]]` matches "stale after restart". This can miss paraphrases or count negations. The separate `file_mentioned` column counts bugs with at least one listed file basename in stdout. A filename alone earns no recall credit.

## Check run quality

Each `<case>/<auditor>/` holds raw stdout, stderr and `meta.json` with duration in seconds, return code, byte counts, SHAs, prompt and output hashes, truncation flags, isolation and the tool trace. Protect these files as source material. Both reports list counts and case IDs per auditor under run diagnostics.

A trial is invalid for the headline when any of these apply:

- `truncated` marks incomplete input diffs. In eval-run1 the Astra metadata flags SpinDine #89, DontPanic #112 and DontPanic #120.
- `nonzero` includes timeouts (124 after the default 300 seconds), output caps (125), launch errors (127, or 71 on macOS when `sandbox-exec` cannot start the command) and other nonzero exits. The hint uses any saved partial stdout.
- `capped` identifies output clipping separately. Replay streams stdout and stderr to separate files sharing the `--max-output-bytes` budget of 1,000,000 bytes by default. Overflow sets `output_truncated`.
- `tool_use` marks a trial whose tool trace shows tool events.
- `fetch_errors` counts pending fetch failures. These are excluded from the headline and remain misses in the keyword hint. Other missing results stop scoring.

Replay kills the auditor process group on timeout, overflow or normal exit. A descendant that creates a separate session with `setsid` can survive cleanup. Use trusted commands that keep their children in the group.

## Curate cases

```sh
.venv/bin/python -m "$module" collect --repo Owner/Name --reviewer LOGIN > /tmp/woe-drafts.json
```

Repeat `--repo` for more repositories. Collection uses paginated read-only GitHub API calls for pulls, reviews and issues. It filters changes requested by reviewer login, recognizes follow-up review references and pairs fix wording anywhere in a merged PR title or body with bare `#N` references to earlier merged PRs. These text heuristics need human review. IDs identify the source review, issue or fixing PR. Drafts deliberately have an empty bug list and placeholder kind. Collection only prints JSON.

The fixture is an array of objects with exactly these fields.

- `id` is unique, `repo` is Owner/Name, `pr` is a positive integer and `kind` groups related changes.
- `source` is `sentinel_changes_requested`, `followup_issue` or `post_merge_fix`.
- `prefix_sha` is the reviewed commit or the original PR head for issue and later-fix cases. Prefer a verified historical merge base for `base_sha`. Both are 40 hex characters. Only the base accepts `RESOLVE`, which reads `base.sha` from `gh api repos/{repo}/pulls/{pr}` at replay. All 9 fixture cases have pinned bases. GitHub's reported base and current title can differ from the historical review. Check the recorded base before drawing conclusions.
- `known_bugs` is a nonempty list. Each entry needs an `id` unique within the case, a short neutral `summary`, nonempty relative `files`, nonempty groups of `keywords` and a `severity`. Paraphrase findings and remove personal details and secrets. The fixed name blocklist and credential patterns are limited safeguards.

The requested-change cases cover DontPanic #112, Glam #85 and SpinDine #29 and #89. The post-merge cases cover SpinDine #90 and #59. SpinDine #59 is an accepted exception to the introduced-defect criterion. The later fix described the issue as pre-existing and outside #59’s scope, but the new polling helper visibly omits imported IDs in the reviewed patch.

SpinDine #107 for #106, DontPanic #121 for #120 and Glam #232 for #231 carry severity `followup`. Some affected code predates the patch or lies outside it. Use the `excluding_followups` subtotal to omit these cases.

Packaging follow-up remains open. Add `auditor_eval/fixtures/cases.json` to package data before relying on the default fixture in an installed wheel. Until then, run from the worktree or supply `--cases-file PATH`.
