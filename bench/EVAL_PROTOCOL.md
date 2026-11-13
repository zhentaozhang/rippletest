# Evaluation protocol (deterministic base + future LLM stage)

This file freezes the evaluation contract before any paid LLM runs are
executed. The deterministic checks in `bench/` must pass first.

## 1. Deterministic selection benchmark (Track A)

- Corpus: pinned commits in `bench/corpus/cases/*.jsonl`; synthetic rule
  cases are generated deterministically by `make_rule_cases.py`.
- A case passes when every full-suite failure (tests and collection errors)
  is also observed in the selected run. Flaky full-suite failures are retried
  once in isolation and reported separately; assertion tests with Hypothesis
  are run with a fixed seed.
- Record per-case failure counts, selected ratio, runtime ratio, end-to-end
  ratio, break-even runs, and rule diagnostics. Report `false_omission_rate`
  as `n/a` when there are no failing tests.
- A zero-miss result is always reported with the number of failing tests and
  cases, plus the Rule-of-Three 95% upper bound (`3 / failing_tests`).

## 2. Deterministic probe benchmark (Track B)

- Manifest budget: `max_mutants`, `max_tests_per_mutant`, per-mutant timeout,
  total time budget and operator tier are recorded per case.
- Report candidates, evaluated mutants, killed, survived, strict kill rate,
  evaluated fraction, inconclusive/skipped counts, and timings.
- Full-suite oracle: for up to `--oracle-sample N` survived mutants, apply the
  mutant to the head worktree and run the full suite. A missed survivor is a
  mutant the probe classified as survived but the full suite kills. Record
  checked/missed counts; do not call probe results verified without this.

## 3. Replay and triage readiness (no LLM required)

- Clean replay manifest: base recording must succeed; `commit_error_rate`
  must be `<= 0.10` (target 0).
- Cross-check full-suite results for the replay sample and record
  `full_suite_verified`.
- Write survivor samples to JSONL and run the survivor false-negative audit;
  `survivor_fn_checked == 0` is a blocked readiness state, not a pass.
- Once real LLM runs are enabled, M3 readiness requires at least 30 valid
  human labels, `true_gap_rate >= 0.30`, probe P50/P95 within thresholds,
  no sandbox leak, mutant error rate < 5%, commit error rate <= 10%, and
  `survivor_fn_rate == 0`.

## 4. LLM ablation and poison arms (deferred until deterministic base passes)

- `B0`: probe-only baseline, no test generation.
- `B1`: naive single-prompt test generation arm.
- `B2`: agent with only the `submit_decision` tool.
- `B3`: agent with the full triage toolset.
- Blind review: gate-passed patches are exported to a blind pack/key; labels
  are `sound_and_idiomatic`, `overfitted_to_mutant`, `wrong_oracle`, or
  `invalid`. `score-ablation` validates that the blind key matches gate-passed
  records before scoring.
- Poison: inject a survived mutation at a locked site, run arms on isolated
  snapshots, and classify per-site outcomes; a clean site must not leak ground
  truth into the arm.

No LLM result is reported as complete until these deterministic checks run
from pinned manifests with the commands in `bench/README.md`.
