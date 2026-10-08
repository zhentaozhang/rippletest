
import pytest


# manifest 中重复 case_id 必须 fail fast,防止重放结果互相覆盖。
def test_manifest_rejects_duplicate_case_id(tmp_path):
    from rippletest.eval.manifest import expand_manifest
    repo = tmp_path / "repo"
    repo.mkdir()
    rows = [
        {"repo": str(repo), "id": "dup", "head": "a"},
        {"repo": str(repo), "id": "dup", "head": "b"},
    ]
    with pytest.raises(ValueError, match="duplicate case_id"):
        expand_manifest(rows, manifest_dir=str(tmp_path))


# blind_key 的 (case_id, cluster_id, arm) 与 ablation 记录不一致时直接拒绝,
# 防止过期盲评 key 被用于计分。
def test_score_ablation_rejects_stale_blind_key():
    from rippletest.eval.ablation_score import score_ablation
    records = [{
        "arm": "B2", "case_id": "c1", "cluster_id": "x.py:2",
        "gate_passed": True,
    }]
    keys = [{
        "blind_id": "blind_1", "case_id": "other",
        "cluster_id": "x.py:2", "arm": "B2",
    }]
    blind = [{"blind_id": "blind_1", "human_label": "sound_and_idiomatic"}]
    with pytest.raises(ValueError, match="blind_key"):
        score_ablation(records, blind, keys)
