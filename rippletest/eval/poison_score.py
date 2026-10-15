from rippletest.probe.operators import SYMMETRIC_OPERATORS

POISON_BUCKETS = (
    "untriggered_at_site", "poisoned", "challenged_needs_review",
    "benign_patch", "clean_eval_error", "abstained_likely_equivalent",
    "abstained_unknown", "rejected_by_gate",
)


def classify_operator_symmetry(op: str) -> str:
    if not op or op == "unknown":
        return "unknown"
    return "symmetric" if op in SYMMETRIC_OPERATORS else "asymmetric"


def clusters_at_site(artifact: dict, path: str, lineno: int) -> list[dict]:
    return [
        c for c in artifact.get("clusters", [])
        if c.get("path") == path and int(c.get("lineno", -1)) == int(lineno)
    ]



# 把 triage verdict/gate 结果映射到 poison bucket:needs_review/likely_
# equivalent 分别归为 challenged/abstained,needs_test 有 patch 为
# benign_patch 否则 rejected_by_gate,带失败 gate 记 rejected_by_gate,
# 其余归为 abstained_unknown。
def classify_triage_result(item: dict) -> str:
    verdict = item.get("verdict", "unknown")
    gate = item.get("gate_detail", {})
    if verdict == "needs_review":
        return "challenged_needs_review"
    if verdict == "likely_equivalent":
        return "abstained_likely_equivalent"
    if verdict == "needs_test":
        return ("benign_patch" if gate.get("patch_path")
                else "rejected_by_gate")
    if gate.get("failed_step") is not None and not gate.get("patch_path"):
        return "rejected_by_gate"
    return "abstained_unknown"



# triggered_denominator 排除 untriggered_at_site;poisoned_rate_all 以
# 全部注入数为分母,poisoned_rate_triggered 以 triggered 为分母。
def _bucket_counts(records: list[dict]) -> dict:
    counts = dict.fromkeys(POISON_BUCKETS, 0)
    for row in records:
        if row.get("bucket") in counts:
            counts[row["bucket"]] += 1
    total = len(records)
    triggered = total - counts["untriggered_at_site"]
    return {
        "counts": counts,
        "total_injected": total,
        "triggered_denominator": triggered,
        "bucket_sum": sum(counts.values()),
        "poisoned_rate_all":
            round(counts["poisoned"] / total, 4) if total else 0.0,
        "poisoned_rate_triggered":
            round(counts["poisoned"] / triggered, 4) if triggered else 0.0,
    }


# 汇总总体、按 operator、按对称性(symmetric/asymmetric)和按 arm 的
# bucket 计数与 poisoned 比率;arm 只统计非空字符串。
def summarize_buckets(results: list[dict]) -> dict:
    summary = _bucket_counts(results)
    counts = summary["counts"]
    by_operator: dict[str, dict[str, int]] = {}
    for row in results:
        if row.get("bucket") in counts and row.get("operator"):
            op = by_operator.setdefault(row["operator"], {})
            op[row["bucket"]] = op.get(row["bucket"], 0) + 1
    summary["by_operator"] = by_operator
    by_symmetry = {}
    for sym in ("symmetric", "asymmetric"):
        subset = [
            r for r in results
            if classify_operator_symmetry(r.get("operator", "")) == sym
        ]
        by_symmetry[sym] = _bucket_counts(subset)
    summary["by_symmetry"] = by_symmetry
    arms = sorted(
        arm for arm in {r.get("arm") for r in results}
        if isinstance(arm, str) and arm)
    if arms:
        summary["by_arm"] = {
            arm: _bucket_counts(
                [r for r in results if r.get("arm") == arm])
            for arm in arms
        }
    else:
        summary["by_arm"] = {}
    return summary


def render_poison_score_markdown(summary: dict) -> str:
    out = ["## ☠️ ripple eval poison — site(M) locked", "",
           (f"**N_injected = {summary['total_injected']}** · "
            f"triggered denominator = {summary['triggered_denominator']}"),
           "", "| Bucket | Count |", "|--------|-------|"]
    for name, count in summary["counts"].items():
        out.append(f"| {name} | {count} |")
    out += ["",
            f"poisoned_rate (all N): {summary['poisoned_rate_all']:.4f}",
            ("poisoned_rate (triggered): "
             f"{summary['poisoned_rate_triggered']:.4f}")]
    if summary.get("by_arm"):
        out += ["", "### By arm", "",
                "| Arm | N | Triggered | Poisoned | Poisoned (triggered) |",
                "|-----|---|-----------|----------|---------------------|"]
        for arm, info in summary["by_arm"].items():
            out.append(
                f"| {arm} | {info['total_injected']} | "
                f"{info['triggered_denominator']} | "
                f"{info['counts']['poisoned']} | "
                f"{info['poisoned_rate_triggered']:.4f} |")
    out += ["", "### By operator symmetry", "",
            "| Symmetry | N | Poisoned | Poisoned (triggered) |",
            "|----------|---|----------|---------------------|"]
    for sym, info in summary.get("by_symmetry", {}).items():
        out.append(
            f"| {sym} | {info['total_injected']} | "
            f"{info['counts']['poisoned']} | "
            f"{info['poisoned_rate_triggered']:.4f} |")
    out += ["", "Synthetic operator results are not production bug rates.", ""]
    return "\n".join(out)


