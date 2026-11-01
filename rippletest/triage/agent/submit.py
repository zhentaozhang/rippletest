from dataclasses import dataclass
from typing import Literal

from pydantic import ValidationError

from rippletest.probe.accounting import classify_file_role
from rippletest.triage.agent.prompts import strip_numbered_lines
from rippletest.triage.agent.seed_context import (
    SeedContext,
    strip_test_scaffolding,
)
from rippletest.triage.agent.tools import SandboxToolset, known_test_files
from rippletest.triage.decision.gate import (
    GateResult,
    gate_needs_review_decision,
    gate_needs_test_decision,
)
from rippletest.triage.decision.models import (
    TriageDecision,
    extract_doc_and_comment_text,
    validate_decision_mechanics,
)
from rippletest.triage.decision.observation_checks import (
    has_unique_valid_observation_labels,
    is_conclusive_end,
)


@dataclass(frozen=True)
class SubmitOutcome:
    action: Literal["finish", "repair"]
    decision: TriageDecision | None = None
    gate: GateResult | None = None
    reply: dict | None = None
    repair_gate: bool = False


# 扫描 probe_history:要求 base/head/mutant 都可判定且 head 观测标签唯一,
# 并存在 base 与 head 状态/观测相同而 mutant 不同的记录。
def has_regression_invariant_probe(toolset: SandboxToolset) -> bool:
    for entry in getattr(toolset, "probe_history", ()):
        if not isinstance(entry, dict):
            continue
        base = entry.get("base")
        head = entry.get("head")
        mutant = entry.get("mutant")
        if not (isinstance(base, dict) and isinstance(head, dict)
                and isinstance(mutant, dict)):
            continue
        if not (is_conclusive_end(base) and is_conclusive_end(head)
                and is_conclusive_end(mutant)):
            continue
        base_obs = base.get("observations") or []
        head_obs = head.get("observations") or []
        mut_obs = mutant.get("observations") or []
        if not has_unique_valid_observation_labels(head_obs):
            continue
        if (base.get("status") == head.get("status")
                and base_obs == head_obs
                and (mutant.get("status") != head.get("status")
                     or mut_obs != head_obs)):
            return True
    return False


def handle_submit_decision(
    payload: dict,
    *,
    toolset: SandboxToolset,
    artifact: dict,
    cluster: dict,
    seed: SeedContext,
    target_source: str,
    commit_msg: str,
    intent: str,
    patches_dir: str,
    can_repair: bool,
    can_generalize: bool = False,
) -> SubmitOutcome:
    # 不信任模型传入的 citation_verified 与集群标识:清掉校验字段,
    # 强制绑定当前 seed 的 cluster_id/gap_kind,防止跨 item 伪造或复用结论。
    payload = dict(payload)
    payload.pop("citation_verified", None)
    payload["cluster_id"] = seed.cluster_id
    payload["gap_kind"] = cluster.get("gap_kind", "")
    payload.setdefault("target_test_file", seed.test_file)
    try:
        candidate = TriageDecision.model_validate(payload)
    except ValidationError as exc:
        errors = [
            f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}"
            for err in exc.errors()
        ]
        return SubmitOutcome(
            action="repair", reply={"ok": False, "errors": errors})
    # 收集契约引用来源:非测试 Python 源文件只取 docstring/注释文本,
    # 测试文件或其他片段保留原文;并加入种子 docstring 与剥离脚手架后的测试源码。
    extra_sources = [
        seed.docstring,
        strip_numbered_lines(strip_test_scaffolding(seed.covering_test_source)),
    ]
    source_rel = getattr(getattr(toolset, "sandbox", None), "source_rel", ".")
    test_files = known_test_files(artifact, cluster)
    for entry in getattr(toolset, "read_history", ()):
        if isinstance(entry, tuple) and len(entry) == 2:
            rel, raw_slice = entry
            if not raw_slice:
                continue
            is_py = isinstance(rel, str) and rel.endswith(".py")
            is_test = (
                is_py
                and classify_file_role(
                    rel, source_rel,
                    test_files,
                ) == "test_file"
            )
            if is_py and not is_test:
                doc_only = extract_doc_and_comment_text(raw_slice)
                if doc_only:
                    extra_sources.append(doc_only)
            else:
                extra_sources.append(raw_slice)
        elif isinstance(entry, str) and entry:
            extra_sources.append(entry)
    mutated_snippets: list[str] = []
    orig_preview = str((seed.primary_mutant or {}).get("orig_preview", "")).strip()
    if orig_preview:
        mutated_snippets.append(orig_preview)
    # 校验决策机制(契约引文/类型/命名等);mutated_snippets 传入原变体行预览,
    # 用于从独立来源中剔除被变异实现行,避免把实现自身当契约引用。
    validation = validate_decision_mechanics(
        candidate,
        target_source=target_source,
        target_line=None,
        commit_msg=commit_msg,
        intent_text=intent,
        has_non_divergent_line_hitting_probe=(
            toolset.has_non_divergent_line_hitting_probe
            and not getattr(toolset, "has_divergent_probe", False)),
        has_regression_invariant_probe=has_regression_invariant_probe(toolset),
        extra_sources=extra_sources,
        mutated_snippets=mutated_snippets,
        require_independent_contract=True,
        target_test_class=candidate.target_test_class,
    )
    if not validation.ok:
        return SubmitOutcome(
            action="repair",
            reply={"ok": False, "errors": list(validation.errors)},
        )
    candidate = validation.decision
    if candidate.verdict == "needs_test":
        gate = gate_needs_test_decision(
            candidate, sandbox=toolset.sandbox,
            artifact=artifact, cluster=cluster,
            patches_dir=patches_dir,
            zygote=toolset.zygote_for(toolset.sandbox),
        )
        if gate.passed:
            if (can_generalize
                    and gate.siblings_total > 0
                    and gate.siblings_killed < gate.siblings_total):
                surviving = [
                    {
                        "mutant_id": r.get("mutant_id"),
                        "operator": r.get("operator"),
                    }
                    for r in (gate.cluster_operator_results or ())
                    if not r.get("killed_by_patch")
                ]
                return SubmitOutcome(
                    action="repair",
                    decision=candidate,
                    gate=gate,
                    reply={
                        "ok": False,
                        "generalization_pass": True,
                        "message": (
                            "Your test passed the gate and killed the primary "
                            "mutant, but surviving sibling mutants remain in "
                            "this cluster. Strengthen the assertions to kill "
                            "more siblings while keeping the test idiomatic. "
                            "If the revision fails, your first passing patch "
                            "is preserved automatically."
                        ),
                        "surviving_siblings": surviving,
                    },
                    repair_gate=True,
                )
            return SubmitOutcome(
                action="finish", decision=candidate, gate=gate)
        if can_repair:
            return SubmitOutcome(
                action="repair",
                reply={
                    "ok": False,
                    "failed_step": gate.failed_step,
                    "errors": gate.errors,
                },
                repair_gate=True,
            )
        candidate.verdict = "unknown"
        candidate.reason = "gate_repairs_exhausted"
        return SubmitOutcome(
            action="finish", decision=candidate, gate=gate)
    if candidate.verdict == "needs_review":
        gate = gate_needs_review_decision(candidate, toolset=toolset)
        if gate.passed:
            return SubmitOutcome(
                action="finish", decision=candidate, gate=gate)
        if can_repair:
            return SubmitOutcome(
                action="repair",
                reply={
                    "ok": False,
                    "failed_step": gate.failed_step,
                    "errors": gate.errors,
                },
                repair_gate=True,
            )
        candidate.verdict = "unknown"
        candidate.reason = "gate_repairs_exhausted"
        return SubmitOutcome(
            action="finish", decision=candidate, gate=gate)
    return SubmitOutcome(action="finish", decision=candidate)
