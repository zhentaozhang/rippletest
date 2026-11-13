# Benchmarks

Deterministic, LLM-free evaluation harnesses for rippletest.

## Corpus setup

`bench/corpus/corpus.json` defines external repositories, their source layout,
test command, optional pip installs, and optional safety mutations.

```bash
python bench/corpus/bootstrap.py                 # clone repos + create venvs
python bench/corpus/make_manifest.py --per-repo 6
python bench/corpus/make_manifest.py --source-only --per-repo 6 \
  --out bench/corpus/generated/source_manifest.jsonl
python bench/corpus/make_safety_cases.py --verify
```

Generated checkouts, venvs, manifests, patches and results live under
`bench/corpus/generated/`, `bench/corpus/repos/` and `bench/corpus/venvs/`,
all git-ignored. Manifests record relative repo, python and patch paths.

## Selection benchmark (Track A)

Measures whether `record` + test selection misses failing tests and how much
time it saves.

```bash
python bench/selection/run_selection_eval.py \
  --manifest bench/manifest.example.jsonl \
  --out bench/results/selection.jsonl \
  --report bench/results/selection.md \
  --summary-json bench/results/selection.json \
  --jobs 4 \
  --resume
```

Manifest is JSONL, one case per line:

```json
{"case_id": "repo-a-001", "repo": "/path/to/repo", "base": "abc123", "head": "def456",
 "category": "function", "origin": "real", "pytest_args": ["-q"], "timeout": 600}
```

Required fields: `repo`, `base`, `head`. Optional: `case_id`, `category`,
`origin`, `source_rel`, `pythonpath`, `path`, `pytest_args`, `timeout`,
`python`, `env`, `trust_dynamic`, `all_changes`, `patch`.

`source_rel` is the package source root (for example `src`) and `pythonpath`
is a list of extra relative paths to add to `PYTHONPATH` for record and pytest
runs (for a `src/` layout use `"source_rel": "src"` and
`"pythonpath": ["src"]`). `python` overrides the interpreter used for record
and pytest. `env` adds/overrides environment variables. `patch` is a path
(relative to the manifest) to a unified diff applied to head worktrees; this
is used for deterministic regression cases. `trust_dynamic` overrides dynamic
escalation for a case; `--trust-dynamic` overrides it for every case.

Result rows include diagnostics: `changed`, `func_changes`, `module_files`,
`escalated`, `cosmetic`, `config_changes`, `trust_dynamic`, `flaky_tests`
and error kind for failed base recording. Failing tests from the full run are
retried once in isolation; tests that pass on retry are recorded in
`flaky_tests` and excluded from missed-failure accounting.

For each case the runner:
1. records a map at `base` in an isolated worktree
2. runs the full pytest suite at `head`
3. computes ripple selection at `head`
4. runs only selected tests in a clean worktree
5. writes one JSONL result row

A case is `missed_failures` when a test failed in the full run but was not
run/failed by the selected run. That is the primary safety metric. When no
full-suite test failed, `false_omission_rate` is `null` in JSON and reported
as `n/a (0 failing tests)`; do not read it as 0% risk.

`runtime_ratio` compares the selected pytest run with the full pytest run.
The selected run narrows collection to selected files like `ripple run`.
`end_to_end_ratio` also includes base-map recording and selection planning,
so it shows the one-shot overhead when a map is not yet cached or amortized.

## Probe benchmark (Track B)

Runs deterministic `ripple probe` for each manifest case with fixed budgets.

```bash
python bench/probe/run_probe_eval.py \
  --manifest bench/manifest.example.jsonl \
  --out bench/results/probe.jsonl \
  --report bench/results/probe.md \
  --artifacts-dir bench/results/probe_artifacts \
  --jobs 2
```

Manifest fields: same required fields plus optional `source_rel`,
`pythonpath`, `python`, `env`, `max_mutants`, `max_tests_per_mutant`,
`per_mutant_timeout`, `time_budget`, `workers`, `confirm_kills`,
`operator_tier`, `path`, `timeout`.
CLI `--workers` overrides workers for all cases.

All commands use isolated git worktrees and write JSONL results incrementally.
`--resume` skips completed `case_id`s. No LLM or network access is required.

## Reproduce the canonical baseline

Canonical manifests and safety patches live in `bench/corpus/cases/`; pinned
external repository revisions are in `bench/corpus/corpus.json`, and
`bootstrap.py` fetches them when missing. Synthetic rule/probe fixtures are
generated deterministically by `make_rule_cases.py`.

```bash
python bench/reproduce.py
```

This runs the deterministic selection, rule-coverage, probe (with full-suite
oracle sampling), and replay checks and rewrites reports in `bench/results/`.
Use `python bench/reproduce.py --skip-bootstrap` after the corpus is already
prepared. The frozen metric definitions and the future LLM protocol are in
`bench/EVAL_PROTOCOL.md`.

Probe report fields include `strict_kill_rate`, `evaluated_fraction`,
inconclusive/skipped counts, and `oracle checked/missed` for survived mutants.
Selection reports include per-rule/per-repo breakdowns, break-even runs for
map recording, and amortized ratios after 5/10 reused runs.
