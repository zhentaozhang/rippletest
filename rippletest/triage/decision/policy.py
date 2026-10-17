from rippletest.triage.decision.gate import GateResult
from rippletest.triage.decision.models import (
    TriageDecision,
    TriageGateDetail,
    TriageItem,
    TriageUsage,
    TriageVerification,
)


# 无 gate 时只沿用决策的 citation_verified;有 gate 时采用 gate 的执行、
# 变异与引文验证结果,并始终标记需要人工审核。
def _verification(gate: GateResult | None, citation: bool) -> TriageVerification:
    if gate is None:
        return TriageVerification(citation_verified=citation)
    v = gate.verification
    return TriageVerification(
        execution_verified=v.execution_verified,
        mutation_sensitive=v.mutation_sensitive,
        citation_verified=v.citation_verified,
        human_review_required=True,
    )


# gate 缺失时 detail 和计数使用安全默认值;counterexample 优先采用 gate
# 的非空结果,否则回退决策自身反例,最终按 JSON 模式导出。
def finalize_triage_item(
    decision: TriageDecision,
    *,
    gate: GateResult | None,
    steps: int,
    probes: int,
    repairs: int,
    prompt_tokens: int,
    completion_tokens: int,
    cached_tokens: int = 0,
) -> dict:
    gate_detail = TriageGateDetail(
        failed_step=gate.failed_step if gate else None,
        patch_path=gate.patch_path if gate else None,
        siblings_killed=gate.siblings_killed if gate else 0,
        siblings_total=gate.siblings_total if gate else 0,
        cluster_operator_results=gate.cluster_operator_results if gate else [],
    )
    item = TriageItem(
        cluster_id=decision.cluster_id,
        gap_kind=decision.gap_kind,
        verdict=decision.verdict,
        oracle_basis=decision.oracle_basis,
        rationale=decision.rationale,
        reason=decision.reason,
        verification=_verification(gate, decision.citation_verified),
        gate_detail=gate_detail,
        counterexample=(
            gate.counterexample if gate and gate.counterexample
            else decision.counterexample),
        usage=TriageUsage(
            steps=steps,
            probes=probes,
            gate_repairs=repairs,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cached_tokens=cached_tokens,
        ),
    )
    return item.model_dump(mode="json")


