## 🧭 ripple eval replay — M3 readiness

**Go decision: NO** (failed: labeled_count, true_gap_rate)

| Metric | Value | Threshold |
|--------|-------|-----------|
| labeled_count | 0 | >= 30 |
| true_gap_rate | 0.0000 | >= 0.30 |
| probe_only_sec P50 | 1.482 | <= 30.0 |
| probe_only_sec P95 | 11.137 | <= 90.0 |
| head_run_sec P50 | 1.033 | — |
| head+probe P50 | 3.039 | — |
| sandbox_leak_count | 0 | == 0 |
| mutant_error_rate | 0.0000 | < 0.05 |
| commit_error_rate | 0.0000 | <= 0.1 |
| survivor_fn_rate | 0.0000 | <= 0.0 |

Cases replayed: 14 · full-suite verified: 14 · survivor FN audit: 0/55 missed
