from typing import Any


# conclusive 要求状态为 passed 或 failed;end 还要求命中目标行,
# 用于 gate 判断观测是否足以支持等价结论。
def has_conclusive_status(payload: Any) -> bool:
    return (
        isinstance(payload, dict)
        and payload.get("status") in ("passed", "failed")
    )


def is_conclusive_end(payload: Any) -> bool:
    return (
        has_conclusive_status(payload)
        and bool(payload.get("hit_target_line"))
    )


# 列表中 dict 观测的 label 去空白后必须至少有一条、全部非空且互不重复;
# 非 dict 项会被忽略,重复或缺失 label 时无法对齐 head/mutant 观测。
def has_unique_valid_observation_labels(observations: Any) -> bool:
    if not isinstance(observations, list):
        return False
    labels = [
        str(obs.get("label", "")).strip()
        for obs in observations
        if isinstance(obs, dict)
    ]
    return bool(labels) and all(labels) and len(labels) == len(set(labels))
