## 🧪 ripple eval ablation (B0-B3)

| Arm | Cases | Gate-passed patches | Tokens | Probe sec | Triage sec | Total sec |
|-----|-------|---------------------|--------|-----------|------------|-----------|
| B0 | 31 | 0 | 0 | 130.219 | 0.000 | 130.219 |
| B1 | 31 | 30 | 70696 | 130.219 | 231.604 | 361.823 |
| B2 | 31 | 13 | 507605 | 130.219 | 811.972 | 942.191 |
| B3 | 31 | 25 | 1181102 | 130.219 | 596.303 | 726.522 |

Single run per arm/cluster (runs=1); no repeat-run consistency, confidence-interval, or equivalence claim is made.
