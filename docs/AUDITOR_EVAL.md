# Historical auditor evaluation

Use this stdlib-only harness to compare how often reviewers mention known bugs in the same pre-fix patches. The fixture contains 11 bugs across 9 PRs. No GitHub access or model credentials are needed for planning, scoring or tests.

## Plan and replay

Run from the worktree root with Python 3.10 or later on macOS or Linux.

```sh
export PYTHONPATH=scripts
module=dontpanic_orchestrate.auditor_eval
out=/tmp/woe-trial-01
.venv/bin/python -m "$module" replay --dry-run --out "$out" \
  --auditor 'fable=claude -p --model claude-fable-5-2 --tools ""' \
  --auditor 'astra=codex exec -m gpt-6.3-astra --sandbox read-only --skip-git-repo-check -'
```

Dry runs print the case and auditor combinations without creating files or launching commands. To run, replace `--dry-run` with `--usage-pct N` using current usage. The harness accepts a self-reported percentage from zero up to but excluding 70. Choose a private directory outside both this worktree and the main checkout. Start with an empty directory or repeat the same selection, auditor commands and limits to resume. Replay skips completed case/auditor pairs, including nonzero exits. Use a fresh directory to rerun them. Symlinks are resolved before the path check.

Use `--cases glam-85,spindine-29` to select IDs and `--max-cases 1` to limit the selection in fixture order. Use the same `--cases-file PATH` for replay and scoring if overriding the bundled JSON.

Real runs require authenticated `gh` and trusted auditor executables on PATH. Each command is split with `shlex.split` and receives a prompt on stdin in an empty temporary working directory. No shell is involved. Use an auditor configuration that can run outside a Git checkout. Disable tools so an auditor cannot look up the fixture or receipts, or follow instructions embedded in a patch. Claude accepts `--tools ""`. For Codex, use `--sandbox read-only` and disable tools in the auditor configuration. Read-only access still permits reading files. Neither a temporary directory nor the prompt enforces blindness. Restrict credentials and only send code to approved models.

The only case content in the prompt is the PR title and file patches from `gh api repos/{repo}/compare/{base}...{prefix}`. The default `--max-bytes 100000` covers UTF-8 diff content including filename headers. Prompt instructions, title and truncation notice are extra. Missing patches and local clipping are marked. A failed GitHub fetch or comparison with no usable patch writes `<case>/.fetch-error.json`. Replay continues with later cases and retries missing results on resume. Upstream omissions can still limit visibility.

## Record an adjudication

The judge can be a person or an independent reviewer model. A model cannot judge a run in which it is one of the auditors being measured. A person may confirm a model’s judgments.

An independent reviewer model judged eval-run1. No person has confirmed those judgments.

Keep the review outside the repository in the private run directory. Use the same fixture as replay. Generate a fresh JSON skeleton once per run.

```sh
review="$out/adjudication.json"
.venv/bin/python -m "$module" score --out "$out" --write-template "$review"
```

The helper reads `run.json`, fills in every selected `case`, `bug` and `auditor` combination and refuses to overwrite an existing file. The judge should compare each saved stdout with the known bug before looking at keyword hints. Credit a finding that describes the actual failure, including a paraphrase. A denial or a list of related terms earns no credit.

Fill in the following JSON fields.

- `adjudicator` records the judge type and a nonpersonal identifier, such as `person-panel-1` or `model-reviewer-1`.
- `adjudicated_at` records the review time. Use an ISO 8601 timestamp.
- `method` briefly describes how the judge decided whether the review identified the bug. For model judgments, record whether a person has confirmed them.
- `entries` contains exactly one object per triple. Keep the three IDs unchanged. Fill each empty `verdict` with `caught` or `missed` and each `reason` with a short explanation. Record a pending fetch error as `missed`. Revisit those decisions after a successful retry.

Scoring rejects missing, duplicate or extra entries, invalid verdicts, blank text and sensitive text. Keep personal details and credentials out of both fixtures and reviews. To extend the built-in privacy patterns, set `AUDITOR_EVAL_BLOCKLIST` to a private UTF-8 file outside the repository before validating either input. Include at least one word, one per line. Underscores count as word boundaries. Validation checks whole words case-insensitively and reports a match without printing the word. Git-tracked files are refused even in another checkout. Leave the variable unset to use only the built-in patterns.

```sh
.venv/bin/python -m "$module" score --out "$out" --adjudication "$review"
```

## Read the results

`score.md` and `score.json` lead with **Adjudicated (headline)** and show the judge, adjudication date and method. **Keyword hint (secondary)** follows. Both tables show caught, missed, total and recall per auditor by kind, excluding follow-ups and overall. Recall is caught divided by total, undefined for an empty row. JSON stores the tables under `headline.auditors` and `keyword_hint.auditors`. The `bugs` section groups entries by auditor and includes severity, keyword hint, file mention and, when reviewed, the judge’s verdict and reason.

Running `score --out "$out"` alone regenerates the reports with the message “no adjudication recorded; keyword results are a hint only”. Supply `--adjudication` each time to include adjudicated scores.

The hint matches at least one term from **every** keyword group in saved stdout, ignoring case and requiring word boundaries. For example, `[["reload","restart"],["stale"]]` matches “stale after restart”. This can miss paraphrases or count negations. The separate `file_mentioned` column counts bugs with at least one listed file basename in stdout. A filename alone earns no recall credit. **False alarms are not scored.**

## Check run quality

Each `<case>/<auditor>/` holds raw stdout, stderr and `meta.json` with duration in seconds, return code, byte counts, SHAs and truncation flags. Protect these files as source material. Both reports list counts and case IDs per auditor under run diagnostics.

- `truncated` marks incomplete input diffs. In eval-run1 the Astra metadata flags SpinDine #89, DontPanic #112 and DontPanic #120.
- `nonzero` includes timeouts (124 after the default 300 seconds), output caps (125), launch errors (127) and other nonzero exits. The hint uses any saved partial stdout.
- `capped` identifies output clipping separately. Replay streams stdout and stderr to separate files sharing the `--max-output-bytes` budget of 1,000,000 bytes by default. Overflow sets `output_truncated`.
- `fetch_errors` counts pending fetch failures. These remain misses. Other missing results stop scoring.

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
