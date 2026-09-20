from rippletest.core.report import markdown_cell
from rippletest.probe.schema import ProbeSummary


# 用 ProbeSummary 校验并格式化摘要;survived cluster 表只展示 survived
# operator 与覆盖测试,末尾汇总未执行分支/函数与未探测改动数量。
def render_probe_markdown(artifact: dict) -> str:
    summary = ProbeSummary.model_validate(artifact.get("summary", {}))
    out = ["## 🧪 ripple probe — Incremental mutation coverage", ""]
    out.append(
        f"**Evaluated {summary.evaluated_mutants} / "
        f"{summary.total_candidates} candidates** "
        f"(`evaluated_fraction={summary.evaluated_fraction:.4f}`)")
    out.append("")
    out += [
        "| Metric | Value |",
        "|--------|-------|",
        f"| killed | {summary.killed} |",
        f"| survived | {summary.survived} |",
        f"| inconclusive_test_cap | {summary.inconclusive_test_cap} |",
        f"| inconclusive_timeout | {summary.inconclusive_timeout} |",
        f"| inconclusive_error | {summary.inconclusive_error} |",
        f"| skipped_budget | {summary.skipped_budget} |",
        f"| invalid_syntax_dropped | {summary.invalid_syntax_dropped} |",
        f"| conditional_kill_rate | {summary.conditional_kill_rate:.4f} |",
        f"| strict_kill_rate | {summary.strict_kill_rate:.4f} |",
        f"| inconclusive_rate | {summary.inconclusive_rate:.4f} |",
        f"| head_run_sec | {summary.head_run_sec} |",
        f"| probe_only_sec | {summary.probe_only_sec} |",
        "",
    ]
    clusters = artifact.get("clusters", [])
    if clusters:
        out += ["### Survived clusters", "",
                "| Cluster | Operators | Covering tests |",
                "|---------|-----------|----------------|"]
        for cluster in clusters:
            ops = ", ".join(sorted({
                e.get("operator", "")
                for e in cluster.get("evaluations", [])
                if e.get("status") == "survived"
            }))
            tests = ", ".join(cluster.get("covering_tests", []))
            out.append(
                f"| `{markdown_cell(cluster.get('cluster_id', ''))}` | "
                f"{markdown_cell(ops)} | {markdown_cell(tests)} |")
        out.append("")
    out.append(f"_unexecuted_branch_in_tested_func: "
               f"{len(artifact.get('unexecuted_branch_in_tested_func', []))} · "
               f"unexecuted_function: "
               f"{len(artifact.get('unexecuted_function', []))} · "
               f"unprobed_changes: "
               f"{len(artifact.get('unprobed_changes', []))}_")
    return "\n".join(out).rstrip() + "\n"
