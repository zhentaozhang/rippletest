# 构造 M3 readiness 测试记录:probe 耗时按 cases 循环取值,首个 case 承担
# 全部 inconclusive_error,其余通过 commit_errors/leaks 开关控制边界样本。
def make_records(probe_times, *, errors=1, evaluated=100,
             commit_errors=0, leaks=0, cases=3):
    rows = []
    for idx in range(cases):
        rows.append({
            "summary": {
                "evaluated_mutants": evaluated // cases,
                "inconclusive_error": errors // cases if idx == 0 else 0,
                "probe_only_sec": probe_times[idx % len(probe_times)],
                "head_run_sec": 2.0,
            },
            "probe_only_sec": probe_times[idx % len(probe_times)],
            "head_run_sec": 2.0,
            "commit_error": idx < commit_errors,
            "sandbox_leak": idx < leaks,
            "survivor_fn_checked": 1,
            "survivor_fn_missed": 0,
        })
    return rows
