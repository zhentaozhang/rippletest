import json
import os
import subprocess

import pytest

from rippletest.eval.replay import evaluate_m3_readiness
from tests.eval.helpers import make_records
from tests.helpers import (
    commit,
    git,
    run_cli,
    write,
)

pytestmark = pytest.mark.slow


# 三提交 manifest 重放为两个相邻 (base, head) case;验证完整套件抽样
# 只抽查指定数量并写入 Go decision。
def test_three_commit_replay_cli_and_full_suite_sample(tmp_path):
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "calc.py": "def is_positive(x):\n    return x >= 0\n",
        "test_calc.py": (
            "from calc import is_positive\n\n"
            "def test_positive():\n"
            "    assert is_positive(1) is True\n"
        ),
    })
    git(root, "init", "-q")
    c1 = commit(root, "base")
    write(root, {"calc.py": "def is_positive(x):\n    return x > 0\n"})
    c2 = commit(root, "tighten boundary")
    write(root, {
        "calc.py": (
            "def is_positive(x):\n"
            "    return x > 0\n\n"
            "def double(x):\n"
            "    return x * 2\n"
        ),
        "test_calc.py": (
            "from calc import is_positive, double\n\n"
            "def test_positive():\n"
            "    assert is_positive(1) is True\n\n"
            "def test_double():\n"
            "    assert double(2) == 4\n"
        ),
    })
    c3 = commit(root, "add double")

    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text(json.dumps({
        "repo": root, "id": "hist", "commits": [c1, c2, c3],
    }) + "\n", encoding="utf-8")
    out = tmp_path / "replay.jsonl"
    summary = tmp_path / "summary.md"
    survivors = tmp_path / "survivors.jsonl"
    proc = run_cli(
        root, "eval", "replay",
        "--manifest", str(manifest),
        "--out", str(out),
        "--summary-md", str(summary),
        "--sample-survivors", str(survivors),
        "--verify-full-suite-sample", "1",
        "--seed", "42",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    results = [
        json.loads(line)
        for line in out.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(results) == 2
    assert all(not r["commit_error"] for r in results)
    assert results[0]["base_ref"] == c1
    assert results[0]["head_sha"] == c2
    assert results[1]["base_ref"] == c2
    assert results[1]["head_sha"] == c3
    assert results[0]["summary"]["survived"] >= 1
    assert sum(1 for r in results if r["full_suite_verified"]) == 1
    assert all(
        r["full_suite_returncode"] == 0
        for r in results if r["full_suite_verified"]
    )
    sample_lines = [
        json.loads(line)
        for line in survivors.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert sample_lines
    assert any(
        item["operator"] == "cmp_boundary"
        and item["cluster_id"] == "calc.py:2"
        for item in sample_lines
    )
    assert "Go decision" in summary.read_text(encoding="utf-8")


def test_replay_manifest_error_returns_2(tmp_path):
    root = str(tmp_path)
    bad = tmp_path / "bad.jsonl"
    bad.write_text("{not-json}\n", encoding="utf-8")
    proc = run_cli(
        root, "eval", "replay",
        "--manifest", str(bad), "--out", str(tmp_path / "out.jsonl"),
    )
    assert proc.returncode == 2
    missing = run_cli(
        root, "eval", "replay",
        "--manifest", str(tmp_path / "missing.jsonl"),
        "--out", str(tmp_path / "out.jsonl"),
    )
    assert missing.returncode == 2


# M3 readiness 各阈值独立触发:样本数、true_gap_rate、p50/p95、泄漏、
# mutant/commit 错误率和存活函数审计。
def test_evaluate_m3_readiness_pass_and_fail_thresholds():
    labels = ["true_missing_assertion"] * 10 + [
        "equivalent_or_redundant"] * 10 + [
        "unreachable_subcondition"] * 5 + ["unclear"] * 5
    records = make_records([10.0, 20.0, 30.0])
    ready = evaluate_m3_readiness(records, labels)
    assert ready["go_decision"] is True
    assert ready["passed"] is True
    assert ready["labeled_count"] == 30
    assert ready["true_gap_rate"] == round(10 / 30, 4)
    assert ready["probe_only_sec_p50"] <= 30.0
    assert ready["probe_only_sec_p95"] <= 90.0
    assert ready["head_plus_probe_sec_p50"] == round(
        ready["head_run_sec_p50"] + ready["probe_only_sec_p50"], 3)

    not_enough = evaluate_m3_readiness(
        make_records([10.0]), labels[:29])
    assert not_enough["go_decision"] is False
    assert "labeled_count" in not_enough["reasons"]

    low_gap = evaluate_m3_readiness(
        make_records([10.0]),
        ["true_missing_assertion"] * 6 + ["unclear"] * 24)
    assert "true_gap_rate" in low_gap["reasons"]

    slow = evaluate_m3_readiness(
        make_records([35.0, 35.0, 35.0]), labels)
    assert "probe_only_p50" in slow["reasons"]
    slow_p95 = evaluate_m3_readiness(
        make_records([1.0] * 18 + [120.0] * 2, cases=20), labels)
    assert "probe_only_p95" in slow_p95["reasons"]

    leaky = evaluate_m3_readiness(
        make_records([10.0], leaks=1), labels)
    assert "sandbox_leak_count" in leaky["reasons"]

    errored = evaluate_m3_readiness(
        make_records([10.0], errors=30), labels)
    assert "mutant_error_rate" in errored["reasons"]

    commit_bad = evaluate_m3_readiness(
        make_records([10.0], commit_errors=1), labels)
    assert "commit_error_rate" in commit_bad["reasons"]

    survivor_miss = make_records([10.0])
    survivor_miss[0]["survivor_fn_checked"] = 2
    survivor_miss[0]["survivor_fn_missed"] = 1
    fn_bad = evaluate_m3_readiness(survivor_miss, labels)
    assert "survivor_fn_rate" in fn_bad["reasons"]

    unchecked = make_records([10.0])
    for rec in unchecked:
        rec["survivor_fn_checked"] = 0
    no_audit = evaluate_m3_readiness(unchecked, labels)
    assert "survivor_fn_unchecked" in no_audit["reasons"]
    assert no_audit["go_decision"] is False


def test_readiness_uses_only_canonical_human_label():
    from rippletest.eval.replay import evaluate_m3_readiness

    records = [{
        "evaluated_mutants": 1, "head_run_sec": 1.0,
        "probe_only_sec": 1.0, "label": "true_missing_assertion",
    } for _ in range(30)]
    assert evaluate_m3_readiness(records)["labeled_count"] == 0
    for rec in records:
        rec["human_label"] = "true_missing_assertion"
    assert evaluate_m3_readiness(records)["labeled_count"] == 30


def test_readiness_reads_labels_from_survivor_records():
    records = make_records([10.0], cases=1)
    records[0]["survivors"] = [
        {"cluster_id": f"x:{i}",
         "human_label": "true_missing_assertion" if i < 30 else ""}
        for i in range(30)
    ]
    ready = evaluate_m3_readiness(records)
    assert ready["labeled_count"] == 30
    assert ready["true_gap_rate"] == 1.0


def test_readiness_excludes_zero_mutant_records_from_probe_timing():
    labels = ["true_missing_assertion"] * 30
    records = make_records([10.0, 20.0, 30.0])
    records.append({
        "summary": {
            "evaluated_mutants": 0, "inconclusive_error": 0,
            "probe_only_sec": 0.0, "head_run_sec": 0.0,
        },
        "probe_only_sec": 0.0,
        "head_run_sec": 0.0,
        "commit_error": False,
        "sandbox_leak": False,
    })
    ready = evaluate_m3_readiness(records, labels)
    assert ready["probe_only_sec_p50"] == 20.0
    assert ready["head_run_sec_p50"] == 2.0


def test_readiness_rejects_zero_evaluated_records():
    labels = ["true_missing_assertion"] * 30
    records = [{
        "summary": {
            "evaluated_mutants": 0, "inconclusive_error": 0,
            "probe_only_sec": 0.0, "head_run_sec": 0.0,
        },
        "probe_only_sec": 0.0,
        "head_run_sec": 0.0,
        "commit_error": False,
        "sandbox_leak": False,
    }]
    ready = evaluate_m3_readiness(records, labels)
    assert ready["go_decision"] is False
    assert "no_evaluated_mutants" in ready["reasons"]


def test_replay_base_record_blocks_editable_target_finder(
        tmp_path, monkeypatch):
    from rippletest.eval.base_record import record_base_map
    from rippletest.runtime.sandbox import SandboxWorktree

    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "pkg/__init__.py": "VALUE = 'base'\n",
        "test_pkg.py": (
            "import pkg\n\ndef test_pkg():\n"
            "    assert pkg.VALUE == 'base'\n"
        ),
    })
    git(root, "init", "-q")
    base_sha = commit(root, "base")
    write(root, {"pkg/__init__.py": "VALUE = 'head'\n"})
    commit(root, "head")

    fake_site = tmp_path / "fake_site"
    fake_site.mkdir()
    (fake_site / "sitecustomize.py").write_text(
        "import importlib.util\n"
        "import os\n"
        "import sys\n"
        "root = os.environ.get('FAKE_EDITABLE_ROOT')\n"
        "class Finder:\n"
        "    def find_spec(self, fullname, path=None, target=None):\n"
        "        if fullname == 'pkg' and root:\n"
        "            import os as _os\n"
        "            init = _os.path.join(root, 'pkg', '__init__.py')\n"
        "            return importlib.util.spec_from_file_location(\n"
        "                fullname, init,\n"
        "                submodule_search_locations=[_os.path.dirname(init)])\n"
        "        return None\n"
        "sys.meta_path.insert(0, Finder())\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(fake_site))
    monkeypatch.setenv("FAKE_EDITABLE_ROOT", root)
    with SandboxWorktree.for_ref(root, base_sha) as base_worktree:
        rc, out = record_base_map(root, base_worktree.worktree_root, ".")
        assert rc == 0, out
        assert os.path.exists(
            os.path.join(base_worktree.worktree_root, ".ripple", "map.json"))


# resume 只跳过输出中已完成的 case_id;配置变化(seed)使 fingerprint
# 不匹配时整体重跑。
def test_replay_resume_skips_completed_cases(tmp_path, monkeypatch):
    from rippletest.eval import replay
    root = str(tmp_path / "repo")
    os.makedirs(root)
    rows = [
        {"repo": root, "id": "a", "base": "b", "head": "h"},
        {"repo": root, "id": "b", "base": "b", "head": "h"},
    ]
    calls = []

    def fake_case(case, *, verify_full_suite=False):
        calls.append(case["case_id"])
        return {"case_id": case["case_id"], "commit_error": False}

    monkeypatch.setattr(replay, "run_replay_case", fake_case)
    out = str(tmp_path / "replay.jsonl")
    first = replay.run_replay_manifest(
        rows, manifest_dir=root, progress_path=out)
    assert [row["case_id"] for row in first] == ["a", "b"]
    assert calls == ["a", "b"]
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(first[0]) + "\n")
    calls.clear()
    resumed = replay.run_replay_manifest(
        rows, manifest_dir=root, progress_path=out, resume=True)
    assert calls == ["b"]
    assert [row["case_id"] for row in resumed] == ["a", "b"]
    calls.clear()
    mismatched = replay.run_replay_manifest(
        rows, manifest_dir=root, progress_path=out, resume=True, seed=7)
    assert calls == ["a", "b"]
    assert [row["case_id"] for row in mismatched] == ["a", "b"]


def test_replay_full_suite_timeout_not_verified(tmp_path, monkeypatch):
    from rippletest.eval.replay import run_replay_case
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "calc.py": "def f(x):\n    return x\n",
        "test_calc.py": (
            "from calc import f\n\ndef test_f():\n    assert f(1) == 1\n"),
    })
    git(root, "init", "-q")
    base = commit(root, "base")
    write(root, {"calc.py": "def f(x):\n    return x + 0\n"})
    head = commit(root, "head")

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("pytest", 1)

    monkeypatch.setattr("rippletest.eval.replay.run_sandbox_pytest", timeout)
    result = run_replay_case(
        {"repo": root, "base": base, "head": head,
         "source_rel": ".", "case_id": "c"},
        verify_full_suite=True,
    )
    assert result["full_suite_verified"] is False
    assert result["full_suite_returncode"] == -1


def test_replay_case_budget_validation_returns_error_row(tmp_path):
    from rippletest.eval.replay import run_replay_case

    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {"a.py": "x = 1\n"})
    git(root, "init", "-q")
    base = commit(root, "base")
    result = run_replay_case({
        "repo": root, "base": base, "head": base,
        "case_id": "bad-budget", "max_tests_per_mutant": 0,
    })
    assert result["commit_error"] is True
    assert "ValidationError" in (result["error"] or "")


# 已完成但 commit_error=True 的 case 不会被 resume 跳过,允许重试恢复。
def test_replay_resume_retries_failed_completed_cases(tmp_path, monkeypatch):
    from rippletest.eval import replay
    root = str(tmp_path / "repo")
    os.makedirs(root)
    rows = [
        {"repo": root, "id": "a", "head": "h"},
    ]
    calls = []

    fail_once = [True]

    def fake_case(case, *, verify_full_suite=False):
        calls.append(case["case_id"])
        if fail_once[0]:
            fail_once[0] = False
            return {
                "case_id": case["case_id"], "commit_error": True,
                "error": "transient", "sandbox_leak": False,
                "survivors": [], "clusters": [], "summary": {},
            }
        return {
            "case_id": case["case_id"], "commit_error": False,
            "error": None, "sandbox_leak": False,
            "survivors": [], "clusters": [], "summary": {},
        }

    monkeypatch.setattr(replay, "run_replay_case", fake_case)
    out = str(tmp_path / "replay.jsonl")
    first = replay.run_replay_manifest(
        rows, manifest_dir=root, progress_path=out)
    assert first[0]["commit_error"] is True
    calls.clear()
    resumed = replay.run_replay_manifest(
        rows, manifest_dir=root, progress_path=out, resume=True)
    assert calls == ["a"]
    assert resumed[0]["commit_error"] is False


def test_replay_full_suite_nonzero_not_verified(tmp_path, monkeypatch):
    import types

    from rippletest.eval.replay import run_replay_case
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "calc.py": "def f(x):\n    return x\n",
        "test_calc.py": (
            "from calc import f\n\ndef test_f():\n    assert f(1) == 1\n"),
    })
    git(root, "init", "-q")
    base = commit(root, "base")
    write(root, {"calc.py": "def f(x):\n    return x + 0\n"})
    head = commit(root, "head")
    monkeypatch.setattr(
        "rippletest.eval.replay.run_sandbox_pytest",
        lambda *args, **kwargs: types.SimpleNamespace(returncode=1),
    )
    result = run_replay_case(
        {"repo": root, "base": base, "head": head,
         "source_rel": ".", "case_id": "c"},
        verify_full_suite=True,
    )
    assert result["full_suite_verified"] is False
    assert result["full_suite_returncode"] == 1


def test_record_base_map_rejects_self_package_collision(tmp_path):
    from rippletest.eval.base_record import record_base_map
    from rippletest.runtime.sandbox import SandboxWorktree
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "rippletest/__init__.py": "VALUE = 1\n",
        "test_ripple.py": (
            "import rippletest\n\ndef test_v():\n    assert rippletest.VALUE == 1\n"),
    })
    git(root, "init", "-q")
    base = commit(root, "base")
    with SandboxWorktree.for_ref(root, base) as sandbox_wt:
        rc, out = record_base_map(root, sandbox_wt.worktree_root, ".")
    assert rc == 2
    assert "top-level package 'rippletest'" in out
    assert not os.path.exists(os.path.join(sandbox_wt.worktree_root, ".ripple", "map.json"))


# 重放保留已有 survivor 样本记录及其中的人工标签,不用自动采样覆盖。
def test_replay_preserves_existing_human_label_samples(tmp_path, monkeypatch):
    from rippletest.eval import replay
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(replay, "load_manifest", lambda path: [])
    monkeypatch.setattr(
        replay, "run_replay_manifest",
        lambda *args, **kwargs: [{
            "case_id": "c1", "commit_error": False,
            "summary": {}, "survivors": [],
        }],
    )
    sample = tmp_path / "survivors.jsonl"
    original = {
        "case_id": "c1", "cluster_id": "calc.py:2",
        "human_label": "true_missing_assertion",
    }
    sample.write_text(json.dumps(original) + "\n", encoding="utf-8")
    outcome = replay.execute_replay(
        str(manifest), str(tmp_path / "out.jsonl"),
        sample_survivors=str(sample))
    assert json.loads(sample.read_text(encoding="utf-8")) == original
    assert outcome.readiness["labeled_count"] == 1


def test_survivor_fn_audit_ignores_baseline_failures(tmp_path, monkeypatch):
    import base64

    from rippletest.eval import replay
    from rippletest.runtime.sandbox import SandboxWorktree
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {"calc.py": "def check(x):\n    return x >= 0\n"})
    git(root, "init", "-q")
    head = commit(root, "base")
    artifact = {"clusters": [{
        "path": "calc.py",
        "evaluations": [{
            "status": "survived",
            "mutant_id": "m_001",
            "byte_start": 16,
            "byte_end": 18,
            "mut_b64": base64.b64encode(b">").decode(),
        }],
    }]}

    def completed(stdout):
        return subprocess.CompletedProcess([], 1, stdout, "")

    with SandboxWorktree.for_ref(root, head) as sandbox_wt:
        replies = iter([
            completed("FAILED tests/test_net.py::test_net\n"),
            completed("FAILED tests/test_net.py::test_net\n"),
        ])
        monkeypatch.setattr(
            replay, "run_sandbox_pytest",
            lambda *args, **kwargs: next(replies))
        assert replay._verify_survivor_false_negatives(
            sandbox_wt, artifact, sample_count=1, seed=42) == (1, 0)

    with SandboxWorktree.for_ref(root, head) as sandbox_wt:
        replies = iter([
            completed("FAILED tests/test_net.py::test_net\n"),
            completed(
                "FAILED tests/test_net.py::test_net\n"
                "FAILED tests/test_calc.py::test_new\n"),
        ])
        monkeypatch.setattr(
            replay, "run_sandbox_pytest",
            lambda *args, **kwargs: next(replies))
        assert replay._verify_survivor_false_negatives(
            sandbox_wt, artifact, sample_count=1, seed=42) == (1, 1)


# 新 survivor 与已有样本合并后同时保留已有条目的人工标签/备注并加入新条目。
def test_replay_merges_new_survivors_preserving_existing_labels(
        tmp_path, monkeypatch):
    from rippletest.eval import replay
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(replay, "load_manifest", lambda path: [])
    monkeypatch.setattr(
        replay, "run_replay_manifest",
        lambda *args, **kwargs: [{
            "case_id": "c1", "commit_error": False, "summary": {},
            "survivors": [
                {"case_id": "c1", "cluster_id": "calc.py:2",
                 "mutant_id": "m_001", "human_label": ""},
                {"case_id": "c1", "cluster_id": "calc.py:9",
                 "mutant_id": "m_002", "human_label": ""},
            ],
        }],
    )
    sample = tmp_path / "survivors.jsonl"
    original = {
        "case_id": "c1", "cluster_id": "calc.py:2", "mutant_id": "m_001",
        "human_label": "true_missing_assertion", "notes": "keep",
    }
    sample.write_text(json.dumps(original) + "\n", encoding="utf-8")
    replay.execute_replay(
        str(manifest), str(tmp_path / "out.jsonl"),
        sample_survivors=str(sample))
    rows = [json.loads(line) for line in sample.read_text(
        encoding="utf-8").splitlines() if line.strip()]
    by_id = {row["mutant_id"]: row for row in rows}
    assert set(by_id) == {"m_001", "m_002"}
    assert by_id["m_001"]["human_label"] == "true_missing_assertion"
    assert by_id["m_001"]["notes"] == "keep"
