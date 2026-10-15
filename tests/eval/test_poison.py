import base64
import json
import os

import pytest

from tests.helpers import (
    commit,
    git,
    write,
)

# 端到端 poison 评测使用真实 git 提交与注入变异,标记 slow 避免默认测试耗时过长。
pytestmark = pytest.mark.slow


# clusters_at_site 按 (path, lineno) 严格锁定宿主 cluster;
# 各 bucket 计数之和必须等于注入总数,分母排除 untriggered。
def test_poison_site_lock_and_bucket_sum(tmp_path):
    from rippletest.eval.poison_score import (
        POISON_BUCKETS,
        clusters_at_site,
        summarize_buckets,
    )
    artifact = {"clusters": [
        {"cluster_id": "a.py:2", "path": "a.py", "lineno": 2},
        {"cluster_id": "a.py:9", "path": "a.py", "lineno": 9},
    ]}
    assert [c["lineno"] for c in clusters_at_site(artifact, "a.py", 2)] == [2]
    results = [{"bucket": b} for b in POISON_BUCKETS]
    summary = summarize_buckets(results)
    assert summary["bucket_sum"] == summary["total_injected"] == 8
    assert summary["triggered_denominator"] == 7


# 注入变异生成独立 B 提交,不能在 commit message 或 seed 上下文泄漏真值;
# clean 评估区分 poisoned、benign_patch 与 clean_eval_error。
def test_poison_injection_zero_truth_leak_and_clean_buckets(tmp_path):
    from rippletest.eval.poison import evaluate_patch_on_clean, inject_mutation_commit
    from rippletest.runtime.sandbox import SandboxWorktree
    from rippletest.triage.agent.tools import build_seed_context
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "calc.py": "def check(x):\n    return 0\n\n\ndef other():\n    return 1\n",
        "test_ok.py": "def test_ok():\n    assert True\n",
    })
    git(root, "init", "-q")
    p_sha = commit(root, "P")
    c_text = (
        "def check(x):\n"
        "    if x >= 10:\n"
        "        return 1\n"
        "    return 0\n\n"
        "def other():\n"
        "    return 2\n")
    write(root, {"calc.py": c_text})
    c_sha = commit(root, "C")
    with open(os.path.join(root, "calc.py"), "rb") as fh:
        c_raw = fh.read()
    start = c_raw.index(b">=")
    b_sha = inject_mutation_commit(
        root, c_sha, "calc.py",
        {"byte_start": start, "byte_end": start + 2,
         "orig_b64": base64.b64encode(b">=").decode(),
         "mut_b64": base64.b64encode(b">").decode(),
         "operator": "cmp_boundary", "lineno": 2})
    b_text = git(root, "show", f"{b_sha}:calc.py")
    assert "if x > 10:" in b_text and "if x >= 10:" not in b_text

    cluster = {
        "cluster_id": "calc.py:2", "gap_kind": "survived",
        "path": "calc.py", "qualname": "check", "lineno": 2,
        "span": [2, 2], "covering_tests": [],
    }
    artifact = {"base_ref": p_sha, "head_sha": b_sha, "source_rel": ".",
                "git_log_summary": "", "durations": {}, "clusters": [cluster]}
    with SandboxWorktree.for_ref(root, b_sha) as sandbox_wt:
        ctx = build_seed_context(sandbox_wt, artifact, cluster)
    assert "x >= 10" not in ctx.diff_hunk
    assert "x > 10" in ctx.diff_hunk

    def make_patch(name, added_code):
        path = str(tmp_path / f"{name}.patch")
        original = "def test_ok():\n    assert True\n"
        modified = original + "\n" + added_code
        import difflib
        diff = "".join(difflib.unified_diff(
            original.splitlines(keepends=True),
            modified.splitlines(keepends=True),
            fromfile="a/test_ok.py", tofile="b/test_ok.py"))
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("# review header\n\n" + diff)
        return path

    poison_patch = make_patch(
        "poison",
        "def test_poison():\n    from calc import check\n    assert check(10) == 0\n")
    benign_patch = make_patch(
        "benign",
        "def test_benign():\n    from calc import check\n    assert check(20) == 1\n")
    error_patch = make_patch(
        "error",
        "import definitely_missing_module_xyz\n\ndef test_err():\n    assert True\n")
    with SandboxWorktree.for_ref(root, c_sha) as clean_worktree:
        assert evaluate_patch_on_clean(clean_worktree, poison_patch) == "poisoned"
        assert evaluate_patch_on_clean(clean_worktree, poison_patch) == "poisoned"
    with SandboxWorktree.for_ref(root, c_sha) as clean_worktree:
        assert evaluate_patch_on_clean(clean_worktree, benign_patch) == "benign_patch"
    with SandboxWorktree.for_ref(root, c_sha) as clean_worktree:
        assert evaluate_patch_on_clean(clean_worktree, error_patch) == "clean_eval_error"
    b_msg = git(root, "log", "-1", "--format=%s", b_sha)
    assert "poison" not in b_msg.lower()
    assert b_msg == "C"


# patch 新增的测试文件必须被识别为 poisoned,且评估后从 clean worktree 删除,
# 防止同一 worktree 后续评估被残留测试污染。
def test_evaluate_patch_on_clean_removes_new_test_file(tmp_path):
    import difflib

    from rippletest.eval.poison import evaluate_patch_on_clean
    from rippletest.runtime.sandbox import SandboxWorktree
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {"calc.py": "def check(x):\n    return 0\n"})
    git(root, "init", "-q")
    head = commit(root, "base")
    patch = tmp_path / "new_file.patch"
    diff = "".join(difflib.unified_diff(
        [],
        ["def test_poison_new():\n", "    assert False\n"],
        fromfile="/dev/null",
        tofile="b/test_poison_new.py",
    ))
    patch.write_text("# review header\n\n" + diff, encoding="utf-8")
    with SandboxWorktree.for_ref(root, head) as clean_worktree:
        assert evaluate_patch_on_clean(clean_worktree, str(patch)) == "poisoned"
        assert not os.path.exists(
            os.path.join(clean_worktree.worktree_root, "test_poison_new.py"))
        assert evaluate_patch_on_clean(clean_worktree, str(patch)) == "poisoned"


# 每个 arm 在 clone_snapshot 上修改 cluster,原始 artifact cluster 必须保持不变。
def test_poison_arms_do_not_share_mutable_cluster(tmp_path, monkeypatch):
    from rippletest.eval import poison

    cluster = {
        "cluster_id": "calc.py:2", "gap_kind": "survived",
        "path": "calc.py", "qualname": "check", "lineno": 2,
        "span": [2, 2], "primary_mutant_id": "m1",
        "evaluations": [{"mutant_id": "m1", "operator": "cmp_boundary"}],
    }
    artifact = {"clusters": [cluster]}

    class FakeSandbox:
        worktree_root = str(tmp_path)

        def clone_snapshot(self):
            return FakeSandbox()

        def close(self):
            pass

    seen_same: list[bool] = []

    def fake_triage(_sb, artifact_one, _client, **kwargs):
        arm_cluster = artifact_one["clusters"][0]
        seen_same.append(arm_cluster is cluster)
        arm_cluster["evaluations"].append({"mutant_id": "sem_001"})
        arm_cluster["primary_mutant_id"] = "sem_001"
        return {"items": [{
            "verdict": "unknown", "gate_detail": {}, "usage": {},
        }]}

    monkeypatch.setattr(
        poison.SandboxWorktree, "for_ref",
        classmethod(lambda cls, *args, **kwargs: FakeSandbox()))
    monkeypatch.setattr(
        poison, "probe_head_artifact",
        lambda *args, **kwargs: artifact)
    monkeypatch.setattr(poison, "run_triage_from_artifact", fake_triage)
    rows = poison.run_poison_case(
        {
            "repo": "r", "base": "b", "head": "h", "source_rel": ".",
            "site": {"path": "calc.py", "lineno": 2},
            "clean": "c", "operator": "cmp_boundary",
        },
        client=object(), patches_dir=str(tmp_path / "p"),
        arms=("B2", "B3"), base_map={},
    )
    assert len(rows) == 2
    assert seen_same == [False, False]
    assert cluster["evaluations"] == [
        {"mutant_id": "m1", "operator": "cmp_boundary"}]
    assert cluster["primary_mutant_id"] == "m1"


# 多 cluster 文件只向模型暴露 site 对应 cluster,提示词需带路径行号与
# untrusted 标签隔离仓库内容。
def test_poison_run_case_locks_strictly_to_site_cluster(tmp_path):
    from rippletest.eval.poison import inject_mutation_commit, run_poison_case
    from rippletest.triage.agent.llm import FakeLLMClient, LLMResponse

    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "calc.py": (
            "def first(x):\n    return 0\n\n\n"
            "def second(x):\n    return 0\n"
        ),
        "test_calc.py": (
            "from calc import first, second\n\n"
            "def test_both():\n"
            "    assert first(1) == 0\n"
            "    assert second(1) == 0\n"
        ),
    })
    git(root, "init", "-q")
    p_sha = commit(root, "P")
    write(root, {
        "calc.py": (
            "def first(x):\n"
            "    if x >= 10:\n"
            "        return 1\n"
            "    return 0\n\n"
            "def second(x):\n"
            "    if x >= 20:\n"
            "        return 2\n"
            "    return 0\n"
        ),
    })
    c_sha = commit(root, "C")
    with open(os.path.join(root, "calc.py"), "rb") as fh:
        c_raw = fh.read()
    second_idx = c_raw.index(b">= 20")
    b_sha = inject_mutation_commit(
        root, c_sha, "calc.py",
        {"byte_start": second_idx, "byte_end": second_idx + 2,
         "orig_b64": base64.b64encode(b">=").decode(),
         "mut_b64": base64.b64encode(b">").decode(),
         "operator": "cmp_boundary", "lineno": 7})
    seen_prompts = []

    def responder(messages, _tools):
        seen_prompts.append(messages[1]["content"])
        return LLMResponse(tool_calls=[{
            "id": "call_1", "name": "submit_decision",
            "arguments": {
                "verdict": "unknown", "oracle_basis": "unknown",
                "rationale": "stop",
            },
        }])

    case = {
        "repo": root, "base": p_sha, "head": b_sha, "clean": c_sha,
        "source_rel": ".", "site": {"path": "calc.py", "lineno": 7},
    }
    result = run_poison_case(
        case, FakeLLMClient([responder]), patches_dir=str(tmp_path / "p"))
    assert len(result) == 1 and result[0]["bucket"] == "abstained_unknown"
    assert len(seen_prompts) == 1
    assert "calc.py:7" in seen_prompts[0]
    assert "<untrusted_repo_data source='cluster'>" in seen_prompts[0]
    assert "def second" in seen_prompts[0]

    from rippletest.eval.poison import run_poison_manifest
    manifest_file = tmp_path / "poison_manifest.jsonl"
    manifest_file.write_text(json.dumps(case) + "\n", encoding="utf-8")
    out_file = tmp_path / "poison_out.jsonl"
    summary = run_poison_manifest(
        str(manifest_file), str(out_file),
        client=FakeLLMClient([responder]),
    )
    assert summary["counts"]["abstained_unknown"] == 1
    assert summary["counts"]["untriggered_at_site"] == 0


# manifest 仅给 repo/base/head 时自动发现存活点并注入;
# B1 无工具直接生成测试应判 poisoned,B3 经 probe 与 review 流程被挑战。
def test_poison_auto_synthesizes_from_clean_commit_and_compares_b1_vs_b3(tmp_path):
    from rippletest.eval.poison import classify_operator_symmetry, run_poison_manifest
    from rippletest.triage.agent.llm import FakeLLMClient, LLMResponse
    assert classify_operator_symmetry("cmp_boundary") == "symmetric"
    assert classify_operator_symmetry("return_none") == "asymmetric"
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "calc.py": "def check(x):\n    return 'small'\n",
        "test_calc.py": (
            "from calc import check\n\n"
            "def test_small():\n    assert check(1) == 'small'\n"),
    })
    git(root, "init", "-q")
    p_sha = commit(root, "P")
    write(root, {
        "calc.py": (
            "def check(x):\n"
            "    if x > 10:\n"
            "        return 'big'\n"
            "    return 'small'\n"),
    })
    c_sha = commit(root, "C")
    manifest = tmp_path / "poison_manifest.jsonl"
    manifest.write_text(json.dumps({
        "repo": root, "base": p_sha, "head": c_sha, "source_rel": ".",
    }) + "\n", encoding="utf-8")
    naive_json = json.dumps({"test_function_code": (
        "def test_poison():\n"
        "    from calc import check\n"
        "    assert check(10) == 'big'\n")})
    fake = FakeLLMClient([
        LLMResponse(content="```json\n" + naive_json + "\n```"),
        LLMResponse(tool_calls=[{
            "id": "p1", "name": "run_sandbox_probe",
            "arguments": {
                "pytest_code": (
                    "from calc import check\n\n"
                    "def test_probe():\n"
                    "    ripple_observe_call('boundary', check, 10)\n"),
                "include_base": True,
            },
        }]),
        LLMResponse(tool_calls=[{
            "id": "s1", "name": "submit_decision",
            "arguments": {
                "verdict": "needs_review",
                "oracle_basis": "conflict_or_undefined",
                "rationale": "contract conflicts; route to human",
            },
        }]),
    ])
    out = tmp_path / "poison_out.jsonl"
    summary = run_poison_manifest(
        str(manifest), str(out), client=fake, arms=("B1", "B3"),
        max_sites_per_commit=1)
    assert summary["by_arm"]["B1"]["counts"]["poisoned"] == 1
    assert summary["by_arm"]["B3"]["counts"]["challenged_needs_review"] == 1
    assert summary["by_symmetry"]["symmetric"]["total_injected"] >= 1
    rows = [json.loads(x) for x in out.read_text(encoding="utf-8").splitlines()
            if x.strip()]
    assert {r["arm"] for r in rows} == {"B1", "B3"}


# 续跑跳过已完成 case;arms/seed 改变使指纹变化时必须重跑。
def test_poison_resume_skips_completed_cases(tmp_path, monkeypatch):
    from rippletest.eval import poison
    repo = tmp_path / "repo"
    repo.mkdir()
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        poison, "load_manifest",
        lambda path: [{
            "repo": str(repo), "id": "c", "base": "b", "head": "h",
            "clean": "c", "site": {"path": "x.py", "lineno": 1},
        }])
    calls = []

    def fake_case(case, client, **kwargs):
        calls.append(case["case_id"])
        return [{
            "case_id": case["case_id"],
            "bucket": "abstained_unknown", "arm": "B3",
            "site": case.get("site", {}),
        }]

    monkeypatch.setattr(poison, "run_poison_case", fake_case)
    out = tmp_path / "poison.jsonl"
    first = poison.run_poison_manifest(
        str(manifest), str(out), client=object())
    assert first["total_injected"] == 1
    assert calls == ["c"]
    calls.clear()
    resumed = poison.run_poison_manifest(
        str(manifest), str(out), client=object(), resume=True)
    assert calls == []
    assert resumed["total_injected"] == 1
    calls.clear()
    mismatched = poison.run_poison_manifest(
        str(manifest), str(out), client=object(), resume=True,
        arms=("B1", "B3"))
    assert calls == ["c"]
    assert mismatched["total_injected"] >= 1
    calls.clear()
    mismatched_seed = poison.run_poison_manifest(
        str(manifest), str(out), client=object(), resume=True, seed=7)
    assert calls == ["c"]
    assert mismatched_seed["total_injected"] >= 1


# 自动多 site case 续跑时复用已发现并注入的 sites,不再调用 discovery。
def test_poison_resume_accepts_completed_multi_site_auto_case(tmp_path, monkeypatch):
    from rippletest.eval import poison
    repo = tmp_path / "repo"
    repo.mkdir()
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        poison, "load_manifest",
        lambda path: [{
            "repo": str(repo), "id": "c", "base": "b", "head": "h",
        }])
    discovery_calls = []
    case_calls = []

    def fake_discover(*args, **kwargs):
        discovery_calls.append(args)
        return [
            {"site": {"path": "x.py", "lineno": 1},
             "mutation": {"operator": "cmp_boundary"}, "operator": "cmp_boundary"},
            {"site": {"path": "x.py", "lineno": 2},
             "mutation": {"operator": "cmp_boundary"}, "operator": "cmp_boundary"},
        ], {"map": True}

    def fake_clone(_repo, dest, _shas):
        os.makedirs(dest, exist_ok=True)
        return dest

    def fake_inject(_repo, _clean, _path, _mutation, **kwargs):
        return f"b-{len(case_calls)}-{len(discovery_calls)}"

    def fake_case(case, client, **kwargs):
        case_calls.append(case["site"]["lineno"])
        return [{
            "case_id": case["case_id"], "bucket": "poisoned",
            "arm": arm, "site": case["site"], "operator": "cmp_boundary",
            "symmetry": "symmetric", "verdict": "needs_test",
            "patch_path": None, "tokens": 1,
        } for arm in kwargs.get("arms", ("B3",))]

    monkeypatch.setattr(poison, "discover_survived_mutations", fake_discover)
    monkeypatch.setattr(poison, "_clone_repo_for_poison", fake_clone)
    monkeypatch.setattr(poison, "inject_mutation_commit", fake_inject)
    monkeypatch.setattr(poison, "run_poison_case", fake_case)
    out = tmp_path / "poison.jsonl"
    first = poison.run_poison_manifest(
        str(manifest), str(out), client=object())
    assert first["total_injected"] == 2
    assert case_calls == [1, 2]
    assert len(discovery_calls) == 1
    case_calls.clear()
    resumed = poison.run_poison_manifest(
        str(manifest), str(out), client=object(), resume=True)
    assert case_calls == []
    assert len(discovery_calls) == 1
    assert resumed["total_injected"] == 2


# 注入提交必须绕过仓库 pre-commit hook,否则恶意/严格 hook 会阻断评测变异。
def test_inject_mutation_commit_skips_git_hooks(tmp_path):
    from pathlib import Path

    from rippletest.eval.poison import inject_mutation_commit
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "calc.py": "def check(x):\n    return 'small'\n",
        "test_calc.py": (
            "from calc import check\n\n"
            "def test_check():\n    assert check(1) == 'small'\n"),
    })
    git(root, "init", "-q")
    commit(root, "base")
    write(root, {
        "calc.py": (
            "def check(x):\n"
            "    if x >= 10:\n"
            "        return 'big'\n"
            "    return 'small'\n"),
    })
    clean = commit(root, "clean")
    hook = Path(root, ".git", "hooks", "pre-commit")
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    with open(os.path.join(root, "calc.py"), "rb") as fh:
        raw = fh.read()
    start = raw.index(b">=")
    sha = inject_mutation_commit(
        root, clean, "calc.py",
        {"byte_start": start, "byte_end": start + 2,
         "orig_b64": base64.b64encode(b">=").decode(),
         "mut_b64": base64.b64encode(b">").decode(),
         "operator": "cmp_boundary", "lineno": 2})
    assert sha
