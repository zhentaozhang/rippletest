import json
import os

import pytest

from tests.helpers import (
    commit,
    git,
    run_cli,
    write,
)

# 端到端 ablation 评测测试较慢:使用真实 git 提交与假 LLM,验证各臂隔离、盲评与续跑。
pytestmark = pytest.mark.slow


# B0-B3 各用独立 sandbox: B2 仅暴露 inspect/propose, B3 才暴露 probe 工具;
# 盲评包只暴露 blind_id 与评审上下文,不泄漏 arm/verdict/tokens。
def test_ablation_isolation_and_blind_pack(tmp_path):
    from rippletest.eval.ablation import (
        export_blind_review_pack,
        render_ablation_markdown,
        run_ablation_case,
    )
    from rippletest.triage.agent.llm import FakeLLMClient, LLMResponse
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "calc.py": "def check(x):\n    return 'small'\n",
        "test_calc.py": "from calc import check\n\ndef test_small():\n    assert check(1) == 'small'\n",
    })
    git(root, "init", "-q")
    c1 = commit(root, "base")
    write(root, {
        "calc.py": (
            "def check(x):\n"
            "    '''Return big when x is at least 10.'''\n"
            "    if x >= 10:\n"
            "        return 'big'\n"
            "    return 'small'\n"
        ),
    })
    c2 = commit(root, "head")
    code = "def test_boundary():\n    from calc import check\n    assert check(10) == 'big'\n"
    fake = FakeLLMClient([
        LLMResponse(content=json.dumps({"test_function_code": code}),
                    prompt_tokens=120, completion_tokens=30),
        LLMResponse(tool_calls=[{"id": "1", "name": "submit_decision", "arguments": {
            "verdict": "needs_test", "oracle_basis": "explicit_contract",
            "rationale": "boundary", "contract_quote": "Return big when x is at least 10.",
            "test_function_code": code}}],
            prompt_tokens=150, completion_tokens=40),
        LLMResponse(tool_calls=[{"id": "2", "name": "submit_decision", "arguments": {
            "verdict": "needs_test", "oracle_basis": "explicit_contract",
            "rationale": "boundary", "contract_quote": "Return big when x is at least 10.",
            "test_function_code": code}}],
            prompt_tokens=150, completion_tokens=40),
    ])
    case = {"case_id": "c", "repo": root, "base": c1, "head": c2,
            "source_rel": "."}
    results = run_ablation_case(case, fake, patches_dir=str(tmp_path / "p"))
    assert [r["arm"] for r in results] == ["B0", "B1", "B2", "B3"]
    assert len({r["sandbox_root"] for r in results}) == 4
    assert results[0]["tokens"] == 0
    assert len(fake.calls[1]["tools"]) == 1
    assert fake.calls[1]["tools"][0]["function"]["name"] == "submit_decision"
    b2_system = fake.calls[1]["messages"][0]["content"]
    b2_user = fake.calls[1]["messages"][1]["content"]
    assert "run_sandbox_probe" not in b2_system
    assert "ripple_observe" not in b2_system
    assert "run_sandbox_probe" not in b2_user
    assert "ripple_observe" not in b2_user
    assert len(fake.calls[2]["tools"]) == 7
    assert "inspect_symbol" in {
        tool["function"]["name"] for tool in fake.calls[2]["tools"]}
    assert "ripple_observe" in fake.calls[2]["messages"][0]["content"]
    assert "run_sandbox_probe" in fake.calls[2]["messages"][1]["content"]
    assert "ripple_observe" in fake.calls[2]["messages"][1]["content"]
    assert results[1]["tokens"] == 150
    assert results[1]["prompt_tokens"] == 120
    assert results[1]["completion_tokens"] == 30
    assert results[3]["prompt_tokens"] == 150
    assert results[3]["completion_tokens"] == 40
    assert fake.calls[0]["messages"][0]["role"] == "system"
    assert "Diff hunk:" in fake.calls[0]["messages"][1]["content"]
    assert results[1]["patch_diff"] and results[2]["patch_diff"]
    assert all(run["runs"] == 1 for run in results)
    assert all("repeat_consistency" not in run for run in results)
    probe_times = {run["probe_sec"] for run in results}
    assert len(probe_times) == 1 and next(iter(probe_times)) >= 0.0
    assert results[0]["triage_sec"] == 0.0
    for run in results:
        assert abs(
            run["elapsed_sec"] - (run["probe_sec"] + run["triage_sec"])
        ) <= 0.002
    summary_md = render_ablation_markdown(results)
    assert "Probe sec" in summary_md and "Triage sec" in summary_md
    assert "Single run" in summary_md
    assert "repeat-run consistent" not in summary_md
    pack = export_blind_review_pack(results, str(tmp_path / "blind.jsonl"))
    with open(pack, encoding="utf-8") as fh:
        rows = [json.loads(x) for x in fh if x.strip()]
    assert all(
        "arm" not in r and "verdict" not in r and "tokens" not in r
        and r["blind_id"].startswith("blind_")
        for r in rows
    )


# 各臂 triage 会向 cluster 追加 evaluations/primary_mutant_id,
# 必须深拷贝输入防止污染后续臂或原始 artifact。
def test_ablation_arms_do_not_share_mutable_cluster(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from rippletest.eval import ablation

    cluster = {
        "cluster_id": "a.py:1", "gap_kind": "survived",
        "path": "a.py", "lineno": 1, "span": [1, 1],
        "evaluations": [],
    }
    artifact = {
        "clusters": [cluster], "durations": {},
        "base_ref": "base", "head_sha": "head", "source_rel": ".",
    }
    seen_same: list[bool] = []

    class FakeSandbox:
        worktree_root = str(tmp_path / "arm")

        def close(self):
            pass

    def fake_triage(_sb, artifact_one, _client, **kwargs):
        arm_cluster = artifact_one["clusters"][0]
        seen_same.append(arm_cluster is cluster)
        arm_cluster["evaluations"].append({"mutant_id": "sem_001"})
        arm_cluster["primary_mutant_id"] = "sem_001"
        return {"items": [{
            "verdict": "unknown", "gate_detail": {},
            "usage": {}, "verification": {},
        }]}

    monkeypatch.setattr(ablation, "_arm_worktree", lambda _case: FakeSandbox())
    monkeypatch.setattr(
        ablation, "build_seed_context",
        lambda _sb, _artifact, _cluster: SimpleNamespace(
            target_source="", diff_hunk="", primary_mutant={},
            docstring="", covering_test_source="", test_file="",
            constraints="", intent="", path="a.py", qualname="", lineno=1))
    monkeypatch.setattr(ablation, "run_triage_from_artifact", fake_triage)
    b0 = SimpleNamespace(worktree_root=str(tmp_path / "b0"))
    for _ in range(2):
        row = ablation._run_single_arm(
            "B3", {"repo": "r", "head": "h"}, "c",
            artifact, cluster, object(),
            patches_dir=str(tmp_path / "p"), b0_worktree=b0, probe_sec=0.0)
        assert row["arm"] == "B3"
    assert seen_same == [False, False]
    assert cluster["evaluations"] == []
    assert "primary_mutant_id" not in cluster


# 盲评必须经 blind-key 对照回 arm 后计分;缺标签或空 blind-pack 时 CLI fail fast。
def test_ablation_blind_pack_unblind_and_layer2_scoring(tmp_path):
    from rippletest.eval.ablation import export_blind_review_pack
    root = str(tmp_path)
    records = [
        {"arm": "B0", "case_id": "c1", "cluster_id": "a.py:2",
         "verdict": "probe_only", "gate_passed": False, "tokens": 0,
         "elapsed_sec": 0.1, "patch_diff": ""},
        {"arm": "B1", "case_id": "c1", "cluster_id": "a.py:2",
         "verdict": "naive_test", "gate_passed": True, "tokens": 100,
         "elapsed_sec": 1.0, "patch_diff": "--- a/t.py\n+++ b/t.py\n",
         "siblings_killed": 0, "siblings_total": 1,
         "review_context": {"path": "a.py", "target_source": "def f(): pass"}},
        {"arm": "B2", "case_id": "c1", "cluster_id": "a.py:2",
         "verdict": "needs_test", "gate_passed": True, "tokens": 50,
         "elapsed_sec": 0.5, "patch_diff": "--- a/t.py\n+++ b/t.py\n",
         "siblings_killed": 1, "siblings_total": 2,
         "review_context": {"path": "a.py", "target_source": "def f(): pass"}},
        {"arm": "B3", "case_id": "c1", "cluster_id": "a.py:2",
         "verdict": "needs_test", "gate_passed": True, "tokens": 20,
         "elapsed_sec": 0.2, "patch_diff": "--- a/t.py\n+++ b/t.py\n",
         "siblings_killed": 1, "siblings_total": 1,
         "review_context": {"path": "a.py", "target_source": "def f(): pass"}},
    ]
    pack = str(tmp_path / "blind_review_pack.jsonl")
    key = str(tmp_path / "blind_key.jsonl")
    export_blind_review_pack(records, pack, key_path=key, seed=42)
    with open(pack, encoding="utf-8") as fh:
        blind_rows = [json.loads(x) for x in fh if x.strip()]
    with open(key, encoding="utf-8") as fh:
        key_rows = [json.loads(x) for x in fh if x.strip()]
    assert len(blind_rows) == 3 and len(key_rows) == 3
    assert all("arm" not in r and r["human_label"] == ""
               and "review_context" in r for r in blind_rows)
    assert all("case_id" not in r and "cluster_id" not in r
               for r in blind_rows)
    assert all(
        "cluster_id" not in (r.get("review_context") or {})
        for r in blind_rows)
    arm_by_id = {k["blind_id"]: k["arm"] for k in key_rows}
    labels = {"B1": "overfitted_to_mutant",
              "B2": "sound_and_idiomatic",
              "B3": "sound_and_idiomatic"}
    for row in blind_rows:
        row["human_label"] = labels[arm_by_id[row["blind_id"]]]
    labeled = str(tmp_path / "labeled.jsonl")
    with open(labeled, "w", encoding="utf-8") as fh:
        for row in blind_rows:
            fh.write(json.dumps(row) + "\n")
    out = tmp_path / "reports" / "scored.json"
    md = tmp_path / "reports" / "scored.md"
    proc = run_cli(
        root, "eval", "score-ablation",
        "--ablation", str(tmp_path / "ablation.jsonl"),
        "--blind-pack", labeled, "--blind-key", key,
        "--out", str(out), "--summary-md", str(md))
    assert proc.returncode == 2
    abl_file = tmp_path / "ablation.jsonl"
    with open(abl_file, "w", encoding="utf-8") as fh:
        for row in records:
            fh.write(json.dumps(row) + "\n")
    proc = run_cli(
        root, "eval", "score-ablation",
        "--ablation", str(abl_file),
        "--blind-pack", labeled, "--blind-key", key,
        "--out", str(out), "--summary-md", str(md))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    scored = json.loads(out.read_text(encoding="utf-8"))
    b1 = scored["arms"]["B1"]
    b2 = scored["arms"]["B2"]
    assert b1["overfitting_rate"] == 1.0
    assert b2["tokens_per_sound_patch"] == 50.0
    assert scored["arms"]["B3"]["tokens_per_sound_patch"] == 20.0
    assert "Layer 2 scored" in md.read_text(encoding="utf-8")
    scored_md = md.read_text(encoding="utf-8")
    assert "Single run" in scored_md
    assert "repeat-run consistent" not in scored_md
    incomplete = [dict(r) for r in blind_rows]
    incomplete[0]["human_label"] = ""
    bad = str(tmp_path / "incomplete.jsonl")
    with open(bad, "w", encoding="utf-8") as fh:
        for row in incomplete:
            fh.write(json.dumps(row) + "\n")
    proc = run_cli(
        root, "eval", "score-ablation",
        "--ablation", str(abl_file),
        "--blind-pack", bad, "--blind-key", key)
    assert proc.returncode == 2


# 续跑仅复用已落盘 case;指纹(seed 等)不一致时重跑并覆盖输出。
def test_ablation_resume_skips_completed_cases(tmp_path, monkeypatch):
    from rippletest.eval import ablation
    repo = tmp_path / "repo"
    repo.mkdir()
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        ablation, "load_manifest",
        lambda path: [{"repo": str(repo), "id": "c", "head": "h"}])
    calls = []

    def fake_case(case, client, **kwargs):
        calls.append(case["case_id"])
        return [
            {
                "arm": arm, "case_id": case["case_id"],
                "gate_passed": False, "patch_diff": "",
                "review_context": None,
            }
            for arm in ablation.EVAL_ABLATION_ARMS
        ]

    monkeypatch.setattr(ablation, "run_ablation_case", fake_case)
    out = tmp_path / "ablation.jsonl"
    first = ablation.run_ablation_manifest(
        str(manifest), str(out), client=object())
    assert [row["arm"] for row in first] == list(ablation.EVAL_ABLATION_ARMS)
    assert calls == ["c"]
    calls.clear()
    resumed = ablation.run_ablation_manifest(
        str(manifest), str(out), client=object(), resume=True)
    assert calls == []
    assert [row["arm"] for row in resumed] == list(ablation.EVAL_ABLATION_ARMS)
    calls.clear()
    mismatched = ablation.run_ablation_manifest(
        str(manifest), str(out), client=object(), resume=True, seed=7)
    assert calls == ["c"]
    assert [row["arm"] for row in mismatched] == list(ablation.EVAL_ABLATION_ARMS)


# 续跑重建盲评包时必须保留人工已填的 human_label/notes,不能清空评审结果。
def test_ablation_resume_preserves_blind_review_labels(tmp_path, monkeypatch):
    from rippletest.eval import ablation
    repo = tmp_path / "repo"
    repo.mkdir()
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        ablation, "load_manifest",
        lambda path: [{"repo": str(repo), "id": "c", "head": "h"}])

    def fake_case(case, client, **kwargs):
        return [{
            "arm": "B1", "case_id": case["case_id"],
            "cluster_id": "calc.py:2", "gate_passed": True,
            "patch_diff": "--- a/test.py\n+++ b/test.py\n",
            "review_context": {"path": "calc.py"},
            "tokens": 10, "elapsed_sec": 0.1,
        }]

    monkeypatch.setattr(ablation, "run_ablation_case", fake_case)
    out = tmp_path / "ablation.jsonl"
    ablation.run_ablation_manifest(
        str(manifest), str(out), client=object())
    blind = tmp_path / "blind_review_pack.jsonl"
    rows = [json.loads(line) for line in blind.read_text(
        encoding="utf-8").splitlines() if line.strip()]
    assert rows
    rows[0]["human_label"] = "sound_and_idiomatic"
    rows[0]["notes"] = "reviewed"
    blind.write_text(
        "".join(json.dumps(row) + "\n" for row in rows),
        encoding="utf-8",
    )
    ablation.run_ablation_manifest(
        str(manifest), str(out), client=object(), resume=True)
    preserved = [json.loads(line) for line in blind.read_text(
        encoding="utf-8").splitlines() if line.strip()]
    assert preserved[0]["human_label"] == "sound_and_idiomatic"
    assert preserved[0]["notes"] == "reviewed"
