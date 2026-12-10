# Probe benchmark summary

- cases: 15
- ok cases: 15
- error cases: 0
- candidates: 55
- evaluated mutants: 55
- killed: 15
- survived: 40
- conditional kill rate: 0.2727
- strict kill rate: 0.2727
- evaluated fraction: 1.0
- inconclusive: 0
- skipped by budget: 0
- oracle checked/missed: 40 / 0 (mismatch rate 0.0)
- probe only sec p50/p95: 0.975 / 1.7481
- head run sec p50/p95: 0.983 / 4.7562
- probe wall sec p50/p95: 2.9379 / 7.6675

## By category

| category | cases | evaluated | killed | survived | probe p50 sec |
|---|---:|---:|---:|---:|---:|
| real_source_only | 3 | 2 | 2 | 0 | 0.554 |
| real_with_tests | 7 | 13 | 13 | 0 | 0.762 |
| synthetic_weak_tests | 5 | 40 | 0 | 40 | 1.508 |

## By status

| status | count |
|---|---:|
| ok | 15 |
