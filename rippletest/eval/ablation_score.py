from rippletest.defaults import EVAL_ABLATION_ARMS
from rippletest.eval.resume import EVAL_SCHEMA_VERSION
from rippletest.eval.workflow import EVAL_VERDICT_NO_GAP

VALID_BLIND_LABELS = (
    "sound_and_idiomatic",
    "overfitted_to_mutant",
    "wrong_oracle",
    "invalid",
)


# 评分前置校验:blind_key 的 blind_id 必须非空唯一,blind pack 必须为每个
# key 提供唯一合法 human_label,缺/多/重复标签都 fail fast 防止错配。
def score_ablation(
    ablation_records: list[dict],
    labeled_blind_rows: list[dict],
    blind_key_rows: list[dict],
) -> dict:
    keys: dict[str, dict] = {}
    for row in blind_key_rows:
        bid = row.get("blind_id")
        if not bid or bid in keys:
            raise ValueError(f"invalid or duplicate blind_id in key: {bid!r}")
        keys[bid] = row
    label_by_id: dict[str, str] = {}
    for row in labeled_blind_rows:
        bid = row.get("blind_id")
        if bid not in keys:
            raise ValueError(f"unknown blind_id in blind pack: {bid!r}")
        label = row.get("human_label")
        if label not in VALID_BLIND_LABELS:
            raise ValueError(
                f"invalid or missing human_label for {bid!r}: {label!r}")
        if bid in label_by_id:
            raise ValueError(f"duplicate blind row for {bid!r}")
        label_by_id[bid] = label
    missing = sorted(set(keys) - set(label_by_id))
    if missing:
        raise ValueError(f"missing human_label for {missing[0]!r}")

    def identity(row: dict) -> tuple[str, str, str]:
        def field(name: str) -> str:
            value = row.get(name)
            return "" if value is None else str(value)

        return (field("case_id"), field("cluster_id"), field("arm"))

    # 要求 blind_key 的 (case_id, cluster_id, arm) 集合精确等于 ablation
    # 中通过 gate 的记录集合,避免把失败 patch 纳入盲评或漏评。
    expected = sorted(
        identity(row) for row in ablation_records
        if row.get("arm") in EVAL_ABLATION_ARMS and row.get("gate_passed")
    )
    actual = sorted(identity(row) for row in blind_key_rows)
    if expected != actual:
        raise ValueError(
            "blind_key rows do not match gate-passed ablation records")

    arm_stats: dict[str, dict] = {
        arm: {
            "triaged_clusters": 0,
            "gate_passed_clusters": 0,
            "blind_labels": dict.fromkeys(VALID_BLIND_LABELS, 0),
            "total_tokens": 0,
            "total_elapsed_sec": 0.0,
        }
        for arm in EVAL_ABLATION_ARMS
    }
    for row in ablation_records:
        arm = row.get("arm")
        if arm not in arm_stats:
            continue
        stats = arm_stats[arm]
        if row.get("verdict") != EVAL_VERDICT_NO_GAP and not row.get("error"):
            stats["triaged_clusters"] += 1
        if row.get("gate_passed"):
            stats["gate_passed_clusters"] += 1
        stats["total_tokens"] += int(row.get("tokens", 0))
        stats["total_elapsed_sec"] += float(row.get("elapsed_sec", 0.0))
    for bid, label in label_by_id.items():
        key = keys[bid]
        arm = key.get("arm")
        if arm in arm_stats:
            arm_stats[arm]["blind_labels"][label] += 1

    # gate/sound 比率以 triaged_clusters(排除 no_gap 与 error 行)为分母,
    # overfitting_rate 以 gate_passed_clusters 为分母,单 sound patch 成本
    # 按 sound_and_idiomatic 人工标签数计算。
    out_arms = {}
    for arm in EVAL_ABLATION_ARMS:
        stats = arm_stats[arm]
        triaged = stats["triaged_clusters"]
        passed = stats["gate_passed_clusters"]
        labels = stats["blind_labels"]
        sound = labels["sound_and_idiomatic"]
        out_arms[arm] = {
            **stats,
            "gate_pass_rate": round(passed / triaged, 4) if triaged else 0.0,
            "sound_and_idiomatic_rate":
                round(sound / triaged, 4) if triaged else 0.0,
            "overfitting_rate": round(
                labels["overfitted_to_mutant"] / passed, 4)
                if passed else 0.0,
            "tokens_per_sound_patch": (
                round(stats["total_tokens"] / sound, 2) if sound else None),
            "sec_per_sound_patch": (
                round(stats["total_elapsed_sec"] / sound, 3)
                if sound else None),
        }
    return {
        "schema_version": EVAL_SCHEMA_VERSION,
        "blind_rows": len(labeled_blind_rows),
        "arms": out_arms,
    }


def render_ablation_score_markdown(scored: dict) -> str:
    out = ["## 🧪 ripple eval ablation — Layer 2 scored", "",
           ("| Arm | Triaged | Gate passed | Gate rate | Sound | "
            "Overfit | Overfit rate | Tokens | Tokens/sound | Sec/sound |"),
           ("|-----|---------|-------------|-----------|-------|---------|"
            "--------------|--------|--------------|-----------|")]
    for arm in EVAL_ABLATION_ARMS:
        a = scored["arms"][arm]
        sound = a["blind_labels"]["sound_and_idiomatic"]
        over = a["blind_labels"]["overfitted_to_mutant"]
        tps = "n/a" if a["tokens_per_sound_patch"] is None \
            else a["tokens_per_sound_patch"]
        sps = "n/a" if a["sec_per_sound_patch"] is None \
            else a["sec_per_sound_patch"]
        out.append(
            f"| {arm} | {a['triaged_clusters']} | "
            f"{a['gate_passed_clusters']} | {a['gate_pass_rate']:.4f} | "
            f"{sound} | {over} | {a['overfitting_rate']:.4f} | "
            f"{a['total_tokens']} | {tps} | {sps} |")
    out += ["", ("Single run per arm/cluster; no repeat-run consistency, "
                 "confidence-interval, or equivalence proof is claimed."), ""]
    return "\n".join(out)
