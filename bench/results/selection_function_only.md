# Selection benchmark summary

- cases: 20
- ok cases: 20
- error cases: 0
- cases with full-suite failures: 0
- failed tests (full suite): 0
- missed failure cases: 0
- missed failures: 0
- false omission rate: n/a (0 failing tests)
- selected ratio p50/p95: 0.0267 / 0.2883
- runtime ratio p50/p95: 0.4282 / 0.7178
- end-to-end ratio p50/p95: 2.8483 / 5.9813
- amortized ratio after 5/10 runs: 1.0922 / 0.7727
- break-even runs p50: 5.0
- 0-miss 95% upper bound (Rule of Three, per failed test): n/a

## By category

| category | cases | failed cases | failed tests | missed failures | selected p50 | runtime p50 | end-to-end p50 |
|---|---:|---:|---:|---:|---:|---:|---:|
| real_source_only | 20 | 0 | 0 | 0 | 0.0267 | 0.4282 | 2.8483 |

## By rule

| rule | cases | failed cases | failed tests | missed failures | selected p50 | runtime p50 |
|---|---:|---:|---:|---:|---:|---:|
| real_source_only | 20 | 0 | 0 | 0 | 0.0267 | 0.4282 |

## By repo

| repo | cases | failed tests | missed failures | selected p50 | runtime p50 | record sec p50 | break-even runs p50 | N=5 p50 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| bottle | 6 | 0 | 0 | 0.0305 | 0.5468 | 2.0642 | 5.0 | 1.3185 |
| click | 2 | 0 | 0 | 0.0308 | 0.4282 | 12.879 | 4.0 | 0.8524 |
| iniconfig | 1 | 0 | 0 | 0.0952 | 0.838 | 0.752 | 5.0 | 1.0192 |
| marshmallow | 3 | 0 | 0 | 0.2284 | 0.617 | 4.1022 | 6.0 | 1.0704 |
| more-itertools | 6 | 0 | 0 | 0.0019 | 0.0233 | 78.5392 | 6.0 | 1.1936 |
| tomli | 2 | 0 | 0 | 0.0741 | 0.672 | 1.044 | 5.5 | 1.0568 |

## By change type

| key | cases | missed failures | selected p50 |
|---|---:|---:|---:|
| function_body | 11 | 0 | 0.0317 |

## By escalation reason

| key | cases | missed failures | selected p50 |
|---|---:|---:|---:|

## By status

| status | count |
|---|---:|
| ok | 20 |
