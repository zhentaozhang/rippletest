from rippletest.probe.schema import cluster_span
from rippletest.triage.agent.prompts import PROMPT_VERSION
from rippletest.triage.config import DEFAULT_TRIAGE_CONFIG
from rippletest.triage.decision.models import TRIAGE_SCHEMA_VERSION, TriageDecision

_GATE_UNEXECUTED_STATUS = "gate_unexecuted"


# 把未执行分支/函数条目包装成 cluster;内部 gate_mutants 统一标为
# gate_unexecuted,primary 指向首个 mutant;没有 mutant 时不生成。
def _dead_corner_cluster(entry: dict, gap_kind: str) -> dict | None:
    mutants = entry.get("gate_mutants") or []
    if not mutants:
        return None
    span = cluster_span(entry)
    evals = [{**m, "status": _GATE_UNEXECUTED_STATUS} for m in mutants]
    return {
        "cluster_id": f"{entry['path']}:{span[0]}",
        "gap_kind": gap_kind,
        "path": entry["path"],
        "qualname": entry.get("qualname", ""),
        "lineno": int(span[0]),
        "span": list(span),
        "covering_tests": list(entry.get("covering_tests", [])),
        "primary_mutant_id": evals[0].get("mutant_id"),
        "evaluations": evals,
    }


def _branch_cluster(entry: dict) -> dict | None:
    return _dead_corner_cluster(entry, "unexecuted_branch_in_tested_func")


# 排序键:优先 survived mutant 的最小 priority(没有则退回全部 evaluation),
# 再按较少的覆盖测试数、文件、qualname、行号和 cluster_id 做确定性排序。
def _cluster_rank(cluster: dict) -> tuple:
    evaluations = cluster.get("evaluations") or []
    survived = [
        e for e in evaluations
        if e.get("status", "survived") == "survived"
    ]
    pool = survived or evaluations
    priorities = []
    for evaluation in pool:
        try:
            priorities.append(int(evaluation.get("priority", 99)))
        except (TypeError, ValueError):
            priorities.append(99)
    return (
        min(priorities) if priorities else 99,
        len(cluster.get("covering_tests") or []),
        str(cluster.get("path", "")),
        str(cluster.get("qualname", "")),
        int(cluster.get("lineno", 0) or 0),
        str(cluster.get("cluster_id", "")),
    )


# 基础 clusters 先按优先级排序;按需追加未执行分支,以及按 (path, qualname)
# 合并 span、按 mutant_id 去重的未执行函数 cluster;最后截断 max_items。
def select_clusters(
    artifact: dict,
    *,
    include_untested_branches: bool = False,
    include_untested_functions: bool = False,
    max_items: int = DEFAULT_TRIAGE_CONFIG.max_items,
) -> list[dict]:
    clusters = sorted(
        artifact.get("clusters", []), key=_cluster_rank)
    if include_untested_branches:
        branches = []
        for entry in artifact.get("unexecuted_branch_in_tested_func", []):
            branch = _branch_cluster(entry)
            if branch is not None:
                branches.append(branch)
        clusters.extend(sorted(branches, key=_cluster_rank))
    if include_untested_functions:
        grouped: dict[tuple[str, str], dict] = {}
        for entry in artifact.get("unexecuted_function", []):
            mutants = entry.get("gate_mutants") or []
            if not mutants:
                continue
            path = str(entry.get("path", ""))
            qualname = str(entry.get("qualname", ""))
            span_start, span_end = cluster_span(entry)
            key = (path, qualname or f"line:{span_start}")
            existing = grouped.get(key)
            if existing is None:
                grouped[key] = {
                    "path": path,
                    "qualname": qualname,
                    "span": [span_start, span_end],
                    "covering_tests": list(entry.get("covering_tests", [])),
                    "gate_mutants": list(mutants),
                }
            else:
                existing["span"] = [
                    min(existing["span"][0], span_start),
                    max(existing["span"][1], span_end),
                ]
                seen_ids = {m.get("mutant_id") for m in existing["gate_mutants"]}
                for m in mutants:
                    if m.get("mutant_id") not in seen_ids:
                        existing["gate_mutants"].append(m)
                        seen_ids.add(m.get("mutant_id"))
        funcs = []
        # 同一函数的多个未执行条目合并 span 并去重 mutant,避免重复送审。
        for merged in grouped.values():
            func = _dead_corner_cluster(merged, "unexecuted_function")
            if func is not None:
                funcs.append(func)
        clusters.extend(sorted(funcs, key=_cluster_rank))
    return clusters[: max(0, max_items)]


# 汇总 verdict 计数与已生成 patch 的条目数;metadata 记录模型和 prompt
# 版本,resume 时额外携带 fingerprint 供一致性校验。
def build_triage_result(
    items: list[dict],
    client: object,
    *,
    resume_fingerprint: str | None = None,
) -> dict:
    counts: dict[str, int] = {}
    for item in items:
        counts[item["verdict"]] = counts.get(item["verdict"], 0) + 1
    metadata = {
        "model": getattr(client, "model", "fake"),
        "prompt_version": PROMPT_VERSION,
    }
    if resume_fingerprint is not None:
        metadata["resume_fingerprint"] = resume_fingerprint
    return {
        "schema_version": TRIAGE_SCHEMA_VERSION,
        "metadata": metadata,
        "items": items,
        "summary": {
            "total": len(items),
            "verdicts": counts,
            "patches": sum(
                1 for item in items
                if item["gate_detail"].get("patch_path")),
        },
    }


# 单条 triage 异常时降级为 unknown 决策,保留 cluster 标识与 gap kind,
# 并把异常类型和信息写入 rationale 和 reason。
def item_error_decision(cluster: dict, exc: Exception) -> TriageDecision:
    return TriageDecision(
        cluster_id=cluster.get(
            "cluster_id", f"{cluster['path']}:{cluster.get('lineno')}"),
        gap_kind=cluster.get("gap_kind", ""),
        verdict="unknown",
        oracle_basis="unknown",
        rationale=f"item_error: {type(exc).__name__}: {exc}",
        reason="item_error",
    )
