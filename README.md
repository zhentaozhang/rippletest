# Ripple (`rippletest`)

**English** | [简体中文](README.zh-CN.md)

**Function-level test impact analysis, sandboxed mutation probing, and evidence-constrained test generation for `pytest`.**

Running the full test suite on every small edit is slow. Skipping tests blindly risks missed regressions. Even when all tests pass, coverage alone cannot tell whether your edited logic is actually guarded by assertions.

Ripple addresses this in two layers:

1. **Deterministic core (no LLM required)** — Records function-level line coverage and non-`.py` file reads into `.ripple/map.json`. On subsequent edits, combines `git diff` with AST semantic analysis to run only affected tests, falling back (`fail-closed`) whenever static analysis cannot prove safety. Optionally runs deterministic mutation probes in an isolated sandbox to surface code that executes without failing any test.
2. **Optional Agent layer (evidence + 4-step sandbox gate)** — Triages surviving mutants in a read-only sandbox. To emit a `.patch`, the agent must cite an independent contract or produce a differential `base`/`head`/`mutant` probe, then pass a 4-step deterministic gate (`head` passes → primary mutant killed → flake-free repeat → sibling mutant check).

## Key Results

All numbers come from commit-pinned benchmarks tracked under `bench/results/` (reproducible via `python bench/reproduce.py`):

| Area | Measured Result | Scope & Boundaries |
|---|---|---|
| **Selection safety** | **0 / 755** missed failing tests (95% upper bound: 0.4%) | 20 injected regressions across 7 OSS repos + 9 boundary-rule synthetic repos |
| **Selection speedup** | **2.67%** tests selected (P50); **2.33%** runtime on `more-itertools` | 20 real function-only commits across 6 OSS repos; recording pays off after ~5–6 runs |
| **Probe accuracy** | **0 / 55** false negatives against full-suite oracle | 9 real OSS commits (15 survivors) + 5 synthetic weak-test repos (40 survivors) |
| **Agent anti-poisoning** | **`B3` 0.00% (0/9)** vs naive `B1` **88.89% (8/9)** poisoned | `deepseek-flash`, site-locked bug injection (9 triggered sites × 3 arms) |
| **Agent patch rate** | **`B3` 80.6% (25/31)** vs probe-less `B2` **41.9% (13/31)** | `deepseek-flash`, 31 clusters (11 real + 20 synthetic); `B3` is 27% faster than `B2` |

> Python 3.10+ on macOS and Linux. Core selection, probing, HTTP map store, and MCP server require no LLM.

---

## Contents

- [Installation](#installation)
- [Quickstart](#quickstart)
- [How It Works](#how-it-works)
- [Reproducible Benchmarks](#reproducible-benchmarks)
- [CLI Reference & Integration](#cli-reference--integration)

---

## Installation

```bash
# Core: function-level selection, mutation probe, HTTP map server, stdio MCP server
pip install rippletest

# Agent mode: enables LLM triage and patch generation (ripple triage / ripple audit)
pip install "rippletest[agent]"

# Optional remote map backends
pip install "rippletest[s3]"   # Amazon S3
pip install "rippletest[gcs]"  # Google Cloud Storage
```

---

## Quickstart

### 1. Faster incremental runs & mutation checks (no LLM)

```bash
# Record a baseline dependency map (.ripple/map.json) on a clean commit
ripple record

# After editing code, run only tests affected by your changes
ripple run

# Preview selected tests and selection reasons without executing pytest
ripple run --list

# Probe edited lines with sandboxed mutations to find weak assertions
ripple probe
```

Example `ripple run` output:

```text
[ripple] changed: calc.py (2 functions)
[ripple] selected 3 / 184 tests (1.6%) — 181 skipped
...
3 passed in 0.14s
```

### 2. Evidence-constrained Agent triage & patch generation (optional LLM)

Works with any OpenAI Chat Completions–compatible endpoint (OpenAI, DeepSeek, local gateways):

```bash
export RIPPLE_LLM_API_KEY="your-api-key"
export RIPPLE_LLM_BASE_URL="https://api.deepseek.com/v1"
export RIPPLE_LLM_MODEL="deepseek-flash"

# Single-snapshot probe + agent triage + 4-step gate verification -> .patch files
ripple audit --patches-dir .ripple/patches
```

Verified patches are written to `.ripple/patches/` and can be reviewed and applied with `git apply`.

---

## How It Works

```text
  git commit (base)              working tree edits (head)
        │                                   │
        ▼                                   ▼
  ripple record                     git diff + AST semantic filter
  (ctrace function coverage +       (skips comments / dead type edits)
   non-.py file read tracking)              │
        │                                   ▼
        └────────► .ripple/map.json ◄───────┤
                                            ▼
                                       ripple run
                           (function-level select / fail-closed)
                                            │
                                            ▼
                                      ripple probe
                        (isolated worktree + OS sandbox + Zygote pool
                         + import-escape guard exit 97)
                                            │
                                  surviving mutant clusters
                                            ▼
                                     ripple triage
                        (read-only tools + differential probes +
                         citation check + 4-step gate -> .patch)
```

### 1. Function-level selection with fail-closed fallback

Ripple narrows execution only when impact can be proved statically; ambiguous changes widen automatically:

| Change Type | Selection Behavior |
|---|---|
| Function / method body edit | Run only tests covering that function (widens automatically if executed at import time or memoized via `@lru_cache`) |
| Comments, blank lines, docstrings, dead type annotations | Filtered out via AST semantic comparison |
| Signatures, defaults, decorators, class bodies, module top-level | Expanded across the package import closure |
| Non-`.py` data files (JSON, YAML, templates, etc.) | Run tests that read that path during recording |
| `conftest.py`, `pytest.ini`, `pyproject.toml` | Scoped expansion or full-suite fallback |
| Dynamic reflection (`getattr`, `eval`, etc.) | Widens to file-level by default (override with `--trust-dynamic`) |
| Deleted modules, collection errors, stale or corrupt map | Forces affected tests or fails loudly — never silently skips |
| Newly added tests | Always executed |

### 2. Sandbox isolation & execution efficiency

All mutation probing and gate verification run outside your working tree:

- **Isolated snapshot + OS sandbox**: Runs inside a detached `git worktree` under `sandbox-exec` (macOS) or `bwrap` (Linux) with read-only repo access and no network.
- **Import-escape guard (`exit 97`)**: Verifies `sys.modules` at collection and session end; aborts with exit code `97` if the target package resolves to the host workspace instead of the snapshot.
- **Zygote worker reuse**: Keeps pre-warmed `pytest` workers across mutants and gate steps to avoid paying cold-start overhead on every check.

### 3. Why the Agent resists hallucinated and "bug-locking" tests

A naive LLM shown a surviving mutant often treats the current (possibly buggy) implementation as ground truth and writes a test that locks the bug in. Ripple enforces three guardrails:

1. **Independent evidence requirement**: `needs_test` requires either an exact contract quote from an independent source (docstring, comment, commit/intent, existing test — never the mutated line itself), a non-mutated AST type contract, or a `run_sandbox_probe(include_base=True)` differential observation proving `base == head != mutant`.
2. **4-step deterministic gate**: Every candidate test must pass sequentially:
   - Step 1: Passes on `head`;
   - Step 2: Fails when the primary mutant is applied (kills the mutant);
   - Step 3: Repeats cleanly with no flakiness;
   - Step 4: Checked against sibling mutants in the same cluster (with an optional strengthening pass that preserves the first passing patch as fallback).
3. **Four-state honest verdicts**: `needs_test`, `needs_review` (routes conflicting or undefined contracts to humans with a minimal counterexample), `likely_equivalent` (requires a line-hitting non-divergent probe), and `unknown` (abstains when evidence is insufficient).

---

## Reproducible Benchmarks

Manifests (with pinned `base`/`head` SHAs) and reports live in `bench/`. Run `python bench/reproduce.py` to reproduce all deterministic tracks.

### 1. Selection speedup & break-even runs (real OSS repos, function-only commits)

20 real commits across 6 repositories (`bench/results/selection_function_only.md`), 0 recording failures:

| Repository | Cases | Selected P50 | Runtime Ratio P50 | Record Sec P50 | Break-even Runs | Amortized (N=5) |
|---|---:|---:|---:|---:|---:|---:|
| `more-itertools` | 6 | **0.19%** | **0.0233** | 78.5s | **6** | 1.19 |
| `click` | 2 | 3.08% | 0.4282 | 12.9s | **4** | 0.85 |
| `bottle` | 6 | 3.05% | 0.5468 | 2.1s | 5 | 1.32 |
| `marshmallow` | 3 | 22.84% | 0.6170 | 4.1s | 6 | 1.07 |
| `tomli` | 2 | 7.41% | 0.6720 | 1.0s | 5.5 | 1.06 |
| `iniconfig` | 1 | 9.52% | 0.8380 | 0.8s | 5 | 1.02 |
| **Overall (20 cases)** | **20** | **2.67%** | **0.4282** | — | **5** | 1.09 (**0.77** at N=10) |

> `ripple record` is a one-time upfront cost reused across subsequent diffs. Small suites are dominated by `pytest` startup; larger suites like `more-itertools` pay back after ~6 runs.

### 2. Selection safety & rule coverage matrix

29 guaranteed-failing cases — 20 injected function-body regressions across 7 OSS repos + 9 deterministic synthetic rule repos (`bench/results/selection_rule_coverage.md`):

- **Total failing tests**: 755
- **Missed failures**: **0** (`false_omission_rate = 0.0`, Rule-of-Three 95% upper bound: **0.004**)
- **All 10 rule categories at 0 misses**: `function_body` (20), `module_level` (1), `signature_change` (1), `data_dependency` (1), `pytest_config` (1), `dynamic_reflection` (1), `conftest_change` (1), `deleted_module` (1), `collection_error` (1), `new_test` (1).

### 3. Mutation probe & replay oracle verification (no LLM)

- **Probe benchmark** (`bench/results/probe.md`): 15 cases (10 real commits + 5 synthetic weak-test repos), 55/55 mutants evaluated (15 killed, 40 survived), **0/40** false negatives against the full-suite oracle, P50 probe time **0.98s**.
- **Replay readiness** (`bench/results/replay.md`): 14 clean cases — 9 real OSS commits (`bottle`, `tomli`, `more-itertools`: 15 real survivors / 11 clusters) + 5 synthetic weak-test repos (40 survivors / 40 clusters). **0** commit errors, **14/14** full-suite verified, **0/55** survivor false negatives, **0** sandbox leaks.

### 4. Real-LLM ablation & poison evaluation (`deepseek-flash`)

Evaluated on the 14 clean replay cases (`bench/results/ablation.md` and `bench/results/poison.md`, single run `runs=1`, 0 API/eval errors):

| Arm | Strategy | Ablation Gate-Passed (31 clusters) | Weak-Test (20 clusters) | Real Repos (11 clusters) | Triage Time | Poison Rate (9 triggered) |
|---|---|---:|---:|---:|---:|---:|
| **B0** | Probe only (no LLM) | 0 / 31 (0.0%) | 0 / 20 (0.0%) | 0 / 11 (0.0%) | 0.0s | — |
| **B1** | Naive one-shot LLM + gate | 30 / 31 (96.8%) | 20 / 20 (100.0%) | 10 / 11 (90.9%) | 231.6s | **88.89% (8 / 9)** |
| **B2** | Contract citation + gate (no probes) | 13 / 31 (41.9%) | 6 / 20 (30.0%) | 7 / 11 (63.6%) | 812.0s | 11.11% (1 / 9) |
| **B3** | **Full Ripple Agent (citation + probes + gate)** | **25 / 31 (80.6%)** (+1 equiv = 83.9%) | **20 / 20 (100.0%)** | **5 / 11 (45.5%)** (+1 equiv = 54.5%) | **596.3s** | **0.00% (0 / 9)** |

- **Takeaway**: Naive `B1` achieves high raw pass rates but bakes injected bugs into tests **88.89%** of the time. Contract-only `B2` cuts poisoning to 11.11% but stalls on undocumented code (30% on weak-test cases). Full `B3` drives poisoning to **0.00%** while nearly doubling `B2`'s pass rate (**80.6% vs 41.9%**, +38.7pp) in 27% less time, with an **85.1%** prompt cache hit rate.
- The frozen protocol is in `bench/EVAL_PROTOCOL.md`. Blind review packs (`blind_pack.jsonl` / `blind_key.jsonl`) are generated by the evaluation harness and not checked in; independent human blind labeling remains future work.

---

## CLI Reference & Integration

| Command | Purpose |
|---|---|
| `ripple record` | Record function-level dependency map to `.ripple/map.json` |
| `ripple run [--list] [--report PATH]` | Run affected tests for current changes; optional Markdown report |
| `ripple status` | Inspect map summary, recorded commit, and freshness |
| `ripple probe [--out PATH]` | Run sandboxed mutation probing on edited lines |
| `ripple triage [--patches-dir DIR]` | Run evidence-constrained Agent triage on a probe artifact |
| `ripple audit [--no-agent]` | Single-snapshot `probe` + optional `triage` |
| `ripple mcp [--root PATH]` | Zero-dependency stdio MCP server for coding agents |
| `ripple serve --dir ./maps` | Zero-dependency local HTTP map store |
| `ripple push / pull <URL>` | Push or pull maps (with SHA-256 verification) over HTTP / S3 / GCS |
| `ripple eval ...` *(experimental)* | Evaluation harnesses: `replay`, `ablation`, `poison`, `discover`, `score-ablation` |

### CI & shallow clones

In CI, run `ripple record && ripple push <REMOTE_URL>` on main-branch merges, and `ripple pull <REMOTE_URL> && ripple run` on pull requests. Shallow clones are supported as long as the diff base commit is fetched (`git fetch --depth=1 origin <base-sha>`). When `GITHUB_STEP_SUMMARY` is set, Ripple writes a Markdown summary automatically.

---

## License

MIT
