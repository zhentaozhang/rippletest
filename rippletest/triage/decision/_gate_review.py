import inspect
import json

from rippletest.triage.decision.models import TriageDecision
from rippletest.triage.decision.observation_checks import is_conclusive_end
from rippletest.triage.decision.results import GateResult, VerificationBadge


def _obs_snapshot(result: dict, end: str) -> list[dict]:
    if end not in result or result[end] is None:
        return []
    return result[end].get("observations", [])
def _obs_map(observations: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for obs in observations:
        label = str(obs.get("label", "")).strip()
        if label:
            out.setdefault(label, []).append(obs)
    return out
# 对每对 end 比较同一 label 的观测 JSON;某端缺失时,只有缺失端不是
# base 才视为 divergent,base 缺失不单独构成差异。
def _observation_diffs(
    observations_by_end: dict[str, list[dict]],
    pairs: tuple[tuple[str, str], ...],
) -> list[dict]:
    per_end = {end: _obs_map(obs) for end, obs in observations_by_end.items()}
    labels = sorted({
        label
        for per_end_obs in per_end.values()
        for label in per_end_obs
    })
    diff = []
    for label in labels:
        divergent = False
        for left, right in pairs:
            left_obs = per_end.get(left, {}).get(label)
            right_obs = per_end.get(right, {}).get(label)
            if left_obs is None or right_obs is None:
                if "base" not in (left, right):
                    divergent = True
                    break
                continue
            if (json.dumps(left_obs, sort_keys=True)
                    != json.dumps(right_obs, sort_keys=True)):
                divergent = True
                break
        if not divergent:
            continue
        row: dict[str, object] = {"label": label}
        for end in observations_by_end:
            entries = per_end.get(end, {}).get(label)
            if entries is None:
                row[end] = None
            elif len(entries) == 1:
                row[end] = entries[0]
            else:
                row[end] = entries
        diff.append(row)
    return diff
def review_gate_from_result(
    decision: TriageDecision,
    result: dict,
    *,
    probe_code: str = "",
) -> GateResult | None:
    # 仅当 head/mutant 都以可判定状态结束且 observations 为 list 时才
    # 构造 review gate;base 若存在,状态须为 passed/failed/missing_on_base
    # 且 observations 也是 list。
    head = result.get("head") or {}
    mutant = result.get("mutant") or {}
    if not isinstance(head, dict) or not isinstance(mutant, dict):
        return None
    for _, payload in (("head", head), ("mutant", mutant)):
        observations = payload.get("observations")
        if not isinstance(observations, list):
            return None
    if not is_conclusive_end(head) or not is_conclusive_end(mutant):
        return None
    base = result.get("base")
    base_status = (base or {}).get("status") if isinstance(
        base, dict) else None
    if base is not None:
        if base_status not in ("passed", "failed", "missing_on_base"):
            return None
        if not isinstance(base.get("observations"), list):
            return None
    observations_by_end = {
        "head": _obs_snapshot(result, "head"),
        "mutant": _obs_snapshot(result, "mutant"),
        "base": _obs_snapshot(result, "base"),
    }
    # 生成 head/mutant 的观测差异表;要求 head 观测非空且至少存在一个
    # divergent label,否则不构成 needs_review 证据。
    obs_diff = _observation_diffs(
        {
            "head": observations_by_end["head"],
            "mutant": observations_by_end["mutant"],
        },
        (("head", "mutant"),),
    )
    if not observations_by_end["head"] or not obs_diff:
        return None
    base_by_label = _obs_map(observations_by_end["base"])
    for row in obs_diff:
        entries = base_by_label.get(str(row.get("label", "")))
        if entries is None:
            row["base"] = None
        elif len(entries) == 1:
            row["base"] = entries[0]
        else:
            row["base"] = entries
    # counterexample 优先采用 decision 指定的 label,否则用首个 diff label;
    # gate 标记 execution_verified 但不声称 mutation_sensitive。
    label = ""
    if decision.counterexample and decision.counterexample.get("label"):
        label = str(decision.counterexample["label"])
    elif obs_diff:
        label = str(obs_diff[0].get("label", ""))
    counterexample = {
        "label": label,
        "pytest_code": probe_code,
        "head_observations": observations_by_end["head"],
        "mutant_observations": observations_by_end["mutant"],
        "base_observations": observations_by_end["base"],
        "base_status": base_status,
        "observation_diff": obs_diff,
    }
    return GateResult(
        passed=True, failed_step=None, errors=[],
        verification=VerificationBadge(
            execution_verified=True,
            mutation_sensitive=False,
            citation_verified=decision.citation_verified,
            human_review_required=True,
        ),
        counterexample=counterexample,
    )
# 检查可调用对象是否显式接受 timeout 或 **kwargs,兼容旧 monkeypatch runner。
def accepts_timeout(fn) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if "timeout" in params:
        return True
    return any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
