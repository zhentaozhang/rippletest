# Selection benchmark summary

- cases: 29
- ok cases: 29
- error cases: 0
- cases with full-suite failures: 29
- failed tests (full suite): 755
- missed failure cases: 0
- missed failures: 0
- false omission rate: 0.0
- selected ratio p50/p95: 0.7083 / 1.0
- runtime ratio p50/p95: 0.9581 / 1.0968
- end-to-end ratio p50/p95: 2.6227 / 4.7276
- amortized ratio after 5/10 runs: 1.2987 / 1.1338
- break-even runs p50: 8.0
- 0-miss 95% upper bound (Rule of Three, per failed test): 0.004

## By category

| category | cases | failed cases | failed tests | missed failures | selected p50 | runtime p50 | end-to-end p50 |
|---|---:|---:|---:|---:|---:|---:|---:|
| collection_error | 1 | 1 | 1 | 0 | 1.0 | 1.0327 | 2.2686 |
| conftest_change | 1 | 1 | 1 | 0 | 1.0 | 1.0786 | 2.668 |
| data_dependency | 1 | 1 | 1 | 0 | 1.0 | 1.109 | 2.7216 |
| deleted_module | 1 | 1 | 1 | 0 | 1.0 | 1.0186 | 2.4474 |
| dynamic_reflection | 1 | 1 | 1 | 0 | 1.0 | 0.8919 | 2.3781 |
| module_level | 1 | 1 | 1 | 0 | 1.0 | 1.011 | 2.6413 |
| new_test | 1 | 1 | 1 | 0 | 0.5 | 0.8137 | 2.2428 |
| pytest_config | 1 | 1 | 1 | 0 | 1.0 | 0.9397 | 2.6392 |
| signature_change | 1 | 1 | 1 | 0 | 1.0 | 1.0046 | 2.6967 |
| synthetic_regression | 20 | 20 | 746 | 0 | 0.2598 | 0.7423 | 2.6154 |

## By rule

| rule | cases | failed cases | failed tests | missed failures | selected p50 | runtime p50 |
|---|---:|---:|---:|---:|---:|---:|
| collection_error | 1 | 1 | 1 | 0 | 1.0 | 1.0327 |
| conftest_change | 1 | 1 | 1 | 0 | 1.0 | 1.0786 |
| data_dependency | 1 | 1 | 1 | 0 | 1.0 | 1.109 |
| deleted_module | 1 | 1 | 1 | 0 | 1.0 | 1.0186 |
| dynamic_reflection | 1 | 1 | 1 | 0 | 1.0 | 0.8919 |
| function_body | 20 | 20 | 746 | 0 | 0.2598 | 0.7423 |
| module_level | 1 | 1 | 1 | 0 | 1.0 | 1.011 |
| new_test | 1 | 1 | 1 | 0 | 0.5 | 0.8137 |
| pytest_config | 1 | 1 | 1 | 0 | 1.0 | 0.9397 |
| signature_change | 1 | 1 | 1 | 0 | 1.0 | 1.0046 |

## By repo

| repo | cases | failed tests | missed failures | selected p50 | runtime p50 | record sec p50 | break-even runs p50 | N=5 p50 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| bottle | 3 | 14 | 0 | 0.0184 | 0.5756 | 2.7837 | 5.0 | 1.3928 |
| click | 2 | 379 | 0 | 0.2598 | 0.6446 | 15.738 | 5.0 | 0.9496 |
| collection_error | 1 | 1 | 0 | 1.0 | 1.0327 | 0.9922 | n/a | 1.3112 |
| conftest_change | 1 | 1 | 0 | 1.0 | 1.0786 | 0.9513 | n/a | 1.4372 |
| data_dependency | 1 | 1 | 0 | 1.0 | 1.109 | 1.0102 | n/a | 1.4596 |
| deleted_module | 1 | 1 | 0 | 1.0 | 1.0186 | 0.9249 | n/a | 1.3402 |
| dynamic_reflection | 1 | 1 | 0 | 1.0 | 0.8919 | 1.0118 | 14.0 | 1.2264 |
| iniconfig | 3 | 33 | 0 | 0.7083 | 0.9891 | 5.386 | 164.0 | 1.359 |
| marshmallow | 3 | 20 | 0 | 0.0167 | 0.5421 | 5.4748 | 5.0 | 0.9695 |
| module_level | 1 | 1 | 0 | 1.0 | 1.011 | 1.0399 | n/a | 1.3852 |
| more-itertools | 3 | 5 | 0 | 0.0141 | 0.0627 | 83.7791 | 6.0 | 1.073 |
| new_test | 1 | 1 | 0 | 0.5 | 0.8137 | 1.0247 | 8.0 | 1.1299 |
| pytest_config | 1 | 1 | 0 | 1.0 | 0.9397 | 1.1287 | 28.0 | 1.3205 |
| signature_change | 1 | 1 | 0 | 1.0 | 1.0046 | 0.9305 | n/a | 1.3847 |
| tomli | 3 | 27 | 0 | 0.7778 | 0.9903 | 1.5888 | 29.5 | 1.1958 |
| tomli-w | 3 | 268 | 0 | 0.9225 | 0.9717 | 1.8242 | 25.0 | 1.2577 |

## By change type

| key | cases | missed failures | selected p50 |
|---|---:|---:|---:|
| comment_or_blank | 1 | 0 | 1.0 |
| function_body | 23 | 0 | 0.5938 |
| module_level_or_unmapped | 1 | 0 | 1.0 |
| module_or_signature_before | 3 | 0 | 1.0 |
| new_symbol | 1 | 0 | 0.5 |
| signature_change | 1 | 0 | 1.0 |

## By escalation reason

| key | cases | missed failures | selected p50 |
|---|---:|---:|---:|
| deleted_file | 1 | 0 | 1.0 |
| dynamic | 1 | 0 | 1.0 |
| function_only_escalation | 1 | 0 | 1.0 |
| memoized | 1 | 0 | 1.0 |
| true_module_or_signature | 4 | 0 | 1.0 |

## By status

| status | count |
|---|---:|
| ok | 29 |
