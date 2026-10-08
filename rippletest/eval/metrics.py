import math
from collections.abc import Mapping
from types import MappingProxyType

_VALID_LABELS = frozenset({
    "true_missing_assertion",
    "equivalent_or_redundant",
    "unreachable_subcondition",
    "unclear",
})
HUMAN_LABEL_KEY = "human_label"

M3_THRESHOLDS: Mapping[str, int | float] = MappingProxyType({
    "min_labeled_count": 30,
    "min_true_gap_rate": 0.30,
    "max_probe_only_p50_sec": 30.0,
    "max_probe_only_p95_sec": 90.0,
    "max_sandbox_leak_count": 0,
    "max_mutant_error_rate": 0.05,
    "max_commit_error_rate": 0.10,
    "max_survivor_fn_rate": 0.0,
})


def extract_human_label(item: object) -> str | None:
    if isinstance(item, str):
        return item or None
    if isinstance(item, dict):
        value = item.get(HUMAN_LABEL_KEY)
        if isinstance(value, str) and value:
            return value
    return None


# 优先用 cluster_id/mutant_id/nodeid 识别实体,重复 JSON 行里的同一实体
# 只计一次;缺少稳定标识时退回对象身份 id(item)。
def _label_entity_key(
    kind: str,
    case_id: str,
    item: object,
    *,
    parent: str = "",
) -> tuple:
    if isinstance(item, dict):
        cluster_id = str(item.get("cluster_id") or "")
        mutant_id = str(item.get("mutant_id") or "")
        nodeid = str(item.get("nodeid") or "")
        if cluster_id or mutant_id or nodeid:
            return (kind, case_id, parent, cluster_id, mutant_id, nodeid)
        return (kind, case_id, parent, id(item))
    return (kind, case_id, parent, id(item))


def _flatten_label_items(value: object):
    if isinstance(value, (list, tuple)):
        for item in value:
            yield from _flatten_label_items(item)
    else:
        yield value


def _extract_labels(
    records: list[dict],
    labels: list[object] | dict | None = None,
) -> list[str]:
    """Return valid human labels, counting each labeled entity once.

    When ``labels`` is given it is authoritative: a list contributes one
    entry per item; a dict contributes values (strings, label dicts, or
    lists of either). When ``labels`` is omitted, labels are collected from
    records, their ``labels`` lists, survivors, clusters, and evaluations,
    deduplicated by stable entity identifiers when present.
    """
    found: list[str] = []

    def add(label: str | None) -> None:
        if label in _VALID_LABELS:
            found.append(label)

    if labels is not None:
        values = labels.values() if isinstance(labels, dict) else labels
        for value in values:
            for item in _flatten_label_items(value):
                add(extract_human_label(item))
        return found

    seen: set[tuple] = set()

    def add_entity(key: tuple, item: object) -> None:
        label = extract_human_label(item)
        if label is None or label not in _VALID_LABELS:
            return
        if key in seen:
            return
        seen.add(key)
        found.append(label)

    for index, row in enumerate(records):
        case_id = str(row.get("case_id") or "") or str(index)
        add_entity(
            ("record", case_id, "label", extract_human_label(row)), row)
        row_labels = row.get("labels")
        if isinstance(row_labels, (list, tuple)):
            for item in row_labels:
                if isinstance(item, str):
                    add_entity(
                        ("record", case_id, "label", item), item)
                else:
                    add_entity(
                        _label_entity_key("record_labels", case_id, item),
                        item)
        for survivor in row.get("survivors", []) or []:
            add_entity(
                _label_entity_key("survivor", case_id, survivor), survivor)
        for cluster in row.get("clusters", []) or []:
            add_entity(
                _label_entity_key("cluster", case_id, cluster), cluster)
            parent = (
                str(cluster.get("cluster_id") or "")
                if isinstance(cluster, dict) else "")
            for evaluation in (
                    cluster.get("evaluations", []) or []
                    if isinstance(cluster, dict) else []):
                add_entity(
                    _label_entity_key(
                        "evaluation", case_id, evaluation, parent=parent),
                    evaluation)
    return found


def _percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    vals = sorted(values)
    if len(vals) == 1:
        return float(vals[0])
    pos = (len(vals) - 1) * q / 100.0
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(vals[lo])
    return vals[lo] + (vals[hi] - vals[lo]) * (pos - lo)


def _record_num(row: dict, key: str, default: float = 0.0) -> float:
    if key in row and row[key] is not None:
        try:
            return float(row[key])
        except (TypeError, ValueError):
            pass
    summary = row.get("summary") or {}
    try:
        return float(summary.get(key, default))
    except (TypeError, ValueError):
        return default


def evaluate_m3_readiness(
    records: list[dict],
    labels: list[object] | dict | None = None,
) -> dict:
    valid_labels = _extract_labels(records, labels)
    labeled_count = len(valid_labels)
    true_gap_count = sum(
        1 for label in valid_labels if label == "true_missing_assertion")
    true_gap_rate = (true_gap_count / labeled_count
                     if labeled_count else 0.0)
    # 计时样本只取无 commit_error 且至少评估过一个 mutant 的行;
    # probe_only_sec 的 P50/P95 用线性插值,head+probe 为两段耗时之和。
    timed = [
        row for row in records
        if not row.get("commit_error")
        and _record_num(row, "evaluated_mutants") >= 1
    ]
    probe_times = [_record_num(row, "probe_only_sec") for row in timed]
    head_times = [_record_num(row, "head_run_sec") for row in timed]
    p50 = _percentile(probe_times, 50)
    p95 = _percentile(probe_times, 95)
    head_p50 = _percentile(head_times, 50)
    head_plus_probe_p50 = _percentile(
        [h + p for h, p in zip(head_times, probe_times, strict=False)], 50)
    # mutant_error_rate 优先按汇总 evaluated/inconclusive_error 计算,
    # 缺少汇总值时回退到行级 mutant_error_rate 的平均。
    total_eval = sum(
        _record_num(row, "evaluated_mutants") for row in records)
    total_errors = sum(
        _record_num(row, "inconclusive_error") for row in records)
    if total_eval:
        mutant_error_rate = total_errors / total_eval
    else:
        rates = [float(row.get("mutant_error_rate", 0.0))
                 for row in records if "mutant_error_rate" in row]
        mutant_error_rate = (sum(rates) / len(rates)) if rates else 0.0
    commit_errors = sum(1 for row in records if row.get("commit_error"))
    commit_error_rate = (
        commit_errors / len(records) if records else 0.0)
    false_negatives_checked = sum(
        int(row.get("survivor_fn_checked", 0) or 0) for row in records)
    false_negatives_missed = sum(
        int(row.get("survivor_fn_missed", 0) or 0) for row in records)
    false_negative_rate = (
        false_negatives_missed / false_negatives_checked
        if false_negatives_checked else 0.0
    )
    leak_count = 0
    for row in records:
        if row.get("sandbox_leak"):
            leak_count += 1
        else:
            try:
                leak_count += int(row.get("sandbox_leak_count", 0))
            except (TypeError, ValueError):
                pass
    # 任一阈值/样本量不满足即列出原因并判 no-go;survivor_fn_checked==0
    # 也视为未通过,不能证明漏报率为零。
    reasons: list[str] = []
    if not timed:
        reasons.append("no_evaluated_mutants")
    if labeled_count < M3_THRESHOLDS["min_labeled_count"]:
        reasons.append("labeled_count")
    if true_gap_rate < M3_THRESHOLDS["min_true_gap_rate"]:
        reasons.append("true_gap_rate")
    if p50 > M3_THRESHOLDS["max_probe_only_p50_sec"]:
        reasons.append("probe_only_p50")
    if p95 > M3_THRESHOLDS["max_probe_only_p95_sec"]:
        reasons.append("probe_only_p95")
    if leak_count > M3_THRESHOLDS["max_sandbox_leak_count"]:
        reasons.append("sandbox_leak_count")
    if mutant_error_rate >= M3_THRESHOLDS["max_mutant_error_rate"]:
        reasons.append("mutant_error_rate")
    if commit_error_rate > M3_THRESHOLDS["max_commit_error_rate"]:
        reasons.append("commit_error_rate")
    if false_negatives_checked == 0:
        reasons.append("survivor_fn_unchecked")
    elif false_negative_rate > M3_THRESHOLDS["max_survivor_fn_rate"]:
        reasons.append("survivor_fn_rate")
    go_decision = not reasons
    return {
        "go_decision": go_decision,
        "passed": go_decision,
        "reasons": reasons,
        "thresholds": dict(M3_THRESHOLDS),
        "labeled_count": labeled_count,
        "true_gap_count": true_gap_count,
        "true_gap_rate": round(true_gap_rate, 4),
        "probe_only_sec_p50": round(p50, 3),
        "probe_only_sec_p95": round(p95, 3),
        "head_run_sec_p50": round(head_p50, 3),
        "head_plus_probe_sec_p50": round(head_plus_probe_p50, 3),
        "sandbox_leak_count": leak_count,
        "mutant_error_rate": round(mutant_error_rate, 4),
        "commit_error_rate": round(commit_error_rate, 4),
        "survivor_fn_checked": false_negatives_checked,
        "survivor_fn_missed": false_negatives_missed,
        "survivor_fn_rate": round(false_negative_rate, 4),
    }


def render_replay_markdown(
    results: list[dict],
    readiness: dict,
) -> str:
    out = ["## 🧭 ripple eval replay — M3 readiness", ""]
    out.append(
        f"**Go decision: {'YES' if readiness['go_decision'] else 'NO'}**"
        + (f" (failed: {', '.join(readiness['reasons'])})"
           if readiness["reasons"] else ""))
    out.append("")
    out += [
        "| Metric | Value | Threshold |",
        "|--------|-------|-----------|",
        (
            f"| labeled_count | {readiness['labeled_count']} | "
            f">= {M3_THRESHOLDS['min_labeled_count']} |"
        ),
        (
            f"| true_gap_rate | {readiness['true_gap_rate']:.4f} | "
            f">= {M3_THRESHOLDS['min_true_gap_rate']:.2f} |"
        ),
        (
            f"| probe_only_sec P50 | {readiness['probe_only_sec_p50']} | "
            f"<= {M3_THRESHOLDS['max_probe_only_p50_sec']} |"
        ),
        (
            f"| probe_only_sec P95 | {readiness['probe_only_sec_p95']} | "
            f"<= {M3_THRESHOLDS['max_probe_only_p95_sec']} |"
        ),
        f"| head_run_sec P50 | {readiness['head_run_sec_p50']} | — |",
        f"| head+probe P50 | {readiness['head_plus_probe_sec_p50']} | — |",
        (
            f"| sandbox_leak_count | {readiness['sandbox_leak_count']} | "
            f"== {M3_THRESHOLDS['max_sandbox_leak_count']} |"
        ),
        (
            f"| mutant_error_rate | {readiness['mutant_error_rate']:.4f} | "
            f"< {M3_THRESHOLDS['max_mutant_error_rate']} |"
        ),
        (
            f"| commit_error_rate | {readiness['commit_error_rate']:.4f} | "
            f"<= {M3_THRESHOLDS['max_commit_error_rate']} |"
        ),
        (
            f"| survivor_fn_rate | {readiness['survivor_fn_rate']:.4f} | "
            f"<= {M3_THRESHOLDS['max_survivor_fn_rate']} |"
        ),
        "",
        f"Cases replayed: {len(results)} · "
        f"full-suite verified: "
        f"{sum(1 for r in results if r.get('full_suite_verified'))}"
        + (
            f" · survivor FN audit: "
            f"{readiness.get('survivor_fn_missed', 0)}/"
            f"{readiness.get('survivor_fn_checked', 0)} missed"
            if readiness.get("survivor_fn_checked", 0) else ""
        ),
        "",
    ]
    return "\n".join(out).rstrip() + "\n"
