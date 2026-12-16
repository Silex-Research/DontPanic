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

## Read the results

```sh
.venv/bin/python -m "$module" score --out "$out"
```

`run.json` identifies the selected cases and auditors. Each `<case>/<auditor>/` holds raw stdout, stderr and `meta.json` with duration in seconds, return code, stdout, stderr and prompt byte counts, SHAs and truncation status. Protect these files as source material. Replay streams stdout and stderr to separate files with a shared `--max-output-bytes` budget of 1,000,000 bytes by default. Exceeding the cap sets `output_truncated` and records 125. The separate `truncated` flag describes the diff. A timeout (default `--timeout 300` seconds) records 124. Replay kills remaining processes in the auditor group on timeout, overflow, or normal exit. A launch error records 127. Nonzero exits and pending fetch failures count as misses and appear in the failure list. Other missing results stop scoring. Check failures before comparing models and rerun scoring after resuming.

`score.json` lists individual bug outcomes and severity. Both reports show recall by kind, a subtotal excluding follow-up cases and an overall total. Recall divides caught bugs by selected bugs in each row. A row with no bugs has undefined recall. Open `score.md` for the table.

A bug counts as caught when successful stdout matches at least one term from **every** keyword group, ignoring case and requiring word boundaries. For example, `[["reload","restart"],["stale"]]` matches “stale after restart”. The separate `file_mentioned` column counts bugs whose listed file basenames appear in successful stdout, once per bug even if multiple files match. A filename alone earns no recall credit. Keyword matches can miss paraphrases or count negated statements. **False alarms are not scored.**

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
