
import json
import os
import subprocess

import pytest

from rippletest.probe import artifact_builder
from rippletest.probe.budget import ProbeBudget
from rippletest.probe.coverage_bridge import collect_head_coverage
from rippletest.runtime.sandbox import SandboxWorktree
from tests.helpers import commit_files, init_repo, run_cli, write


# 在临时 head worktree 收集覆盖率并构建 probe artifact;覆盖率桥失败直接断言。
def _probe_repo(root, ref, selected, budget):
    with SandboxWorktree.for_head(root) as sandbox_wt:
        bridge = collect_head_coverage(sandbox_wt, ref, set(selected), timeout=30)
        assert bridge.exit_code == 0, bridge.failed_nodeids
        return artifact_builder.build_probe_artifact(
            sandbox_wt, ref, bridge, budget=budget, source_rel=".")


# 验证六种 mutant 状态归类、只聚合 survived 到 cluster,以及 test cap 截断。
def test_six_state_mapping_clustering_and_test_cap(tmp_path):
    root = init_repo(tmp_path, {
        "calc.py": "def placeholder():\n    return 0\n",
        "test_calc.py": (
            "def test_placeholder():\n"
            "    assert True\n"
        ),
    })
    commit_files(root, {
        "calc.py": (
            "def capped(x):\n"
            "    return x > 0\n\n"
            "def real_gap(x):\n"
            "    return x > 0\n"
        ),
        "test_calc.py": (
            "from calc import capped, real_gap\n\n"
            "def test_cap_a():\n"
            "    assert capped(1)\n\n"
            "def test_cap_b():\n"
            "    assert capped(1)\n\n"
            "def test_gap():\n"
            "    assert real_gap(1)\n"
        ),
    })
    selected = {
        "test_calc.py::test_cap_a",
        "test_calc.py::test_cap_b",
        "test_calc.py::test_gap",
    }
    artifact = _probe_repo(
        root, "HEAD~1", selected,
        ProbeBudget(max_mutants=50, max_tests_per_mutant=1),
    )
    summary = artifact["summary"]
    assert summary["killed"] >= 1
    assert summary["survived"] >= 1
    assert summary["inconclusive_test_cap"] >= 1
    assert summary["evaluated_mutants"] == (
        summary["killed"] + summary["survived"]
        + summary["inconclusive_test_cap"]
        + summary["inconclusive_timeout"]
        + summary["inconclusive_error"]
    )
    cluster_ids = {c["cluster_id"] for c in artifact["clusters"]}
    assert "calc.py:5" in cluster_ids
    assert "calc.py:2" not in cluster_ids
    cluster = next(c for c in artifact["clusters"]
                   if c["cluster_id"] == "calc.py:5")
    operators = {e["operator"] for e in cluster["evaluations"]}
    assert "cmp_boundary" in operators
    assert "cmp_negate" in operators
    assert any(e["status"] == "survived" for e in cluster["evaluations"])
    assert any(e["status"] == "killed" for e in cluster["evaluations"])


def test_build_clusters_groups_multiline_statement_by_span():
    from rippletest.probe.cluster import MutantEvaluation, build_clusters

    def evaluation(lineno, span_start, span_end, mutant_id):
        return MutantEvaluation(
            mutant_id=mutant_id, operator="boolop_swap", priority=2,
            path="x.py", qualname="f", lineno=lineno,
            span_start=span_start, span_end=span_end,
            byte_start=0, byte_end=2, orig_bytes=b"or", mut_bytes=b"and",
            orig_preview="", mut_preview="", covering_tests=("t.py::test_f",),
            status="survived", returncode=0, tests_run=1, tests_total=1,
            killed_by=None, elapsed_sec=0.0,
        )

    clusters = build_clusters([
        evaluation(3, 2, 5, "m_001"),
        evaluation(4, 2, 5, "m_002"),
        evaluation(10, 10, 10, "m_003"),
    ])
    assert [c["cluster_id"] for c in clusters] == ["x.py:3", "x.py:10"]
    assert [e["mutant_id"] for e in clusters[0]["evaluations"]] == [
        "m_001", "m_002"]
    assert clusters[0]["span"] == [2, 5]


def test_timeout_is_inconclusive_timeout(tmp_path):
    root = init_repo(tmp_path, {
        "loop.py": "def spin(n):\n    return n\n",
        "test_loop.py": (
            "from loop import spin\n\n"
            "def test_spin():\n"
            "    assert spin(1) == 1\n"
        ),
    })
    commit_files(root, {
        "loop.py": (
            "def spin(n):\n"
            "    while n > 0:\n"
            "        n = 0\n"
            "    return n\n"
        ),
        "test_loop.py": (
            "from loop import spin\n\n"
            "def test_spin():\n"
            "    assert spin(1) == 0\n"
        ),
    })
    artifact = _probe_repo(
        root, "HEAD~1", {"test_loop.py::test_spin"},
        ProbeBudget(
            per_mutant_timeout=1.0, max_tests_per_mutant=10),
    )
    summary = artifact["summary"]
    assert summary["inconclusive_timeout"] >= 1


def test_interrupted_session_rc2_is_inconclusive_error(tmp_path):
    root = init_repo(tmp_path, {
        "guard.py": "def should_abort(x):\n    return x\n",
        "test_guard.py": (
            "import pytest\n"
            "from guard import should_abort\n\n"
            "def test_guard():\n"
            "    if should_abort(1):\n"
            "        pytest.exit('mutant abort', returncode=2)\n"
            "    assert True\n"
        ),
    })
    commit_files(root, {
        "guard.py": (
            "def should_abort(x):\n"
            "    return x < 0\n"
        ),
    })
    artifact = _probe_repo(
        root, "HEAD~1", {"test_guard.py::test_guard"},
        ProbeBudget(),
    )
    summary = artifact["summary"]
    assert summary["killed"] == 0
    assert summary["inconclusive_error"] >= 1
    assert summary["evaluated_mutants"] > 0


def test_budget_exhaustion_marks_skipped_budget(tmp_path):
    root = init_repo(tmp_path, {
        "calc.py": "def f(x):\n    return x\n",
        "test_calc.py": (
            "from calc import f\n\n"
            "def test_f():\n"
            "    assert f(1) == 1\n"
        ),
    })
    commit_files(root, {
        "calc.py": (
            "def f(x):\n"
            "    return x > 0\n"
        ),
    })
    artifact = _probe_repo(
        root, "HEAD~1", {"test_calc.py::test_f"},
        ProbeBudget(max_mutants=0),
    )
    summary = artifact["summary"]
    assert summary["evaluated_mutants"] == 0
    assert summary["skipped_budget"] == summary["total_candidates"]
    assert artifact["clusters"] == []


# confirm_kills 复跑未再杀死时不计 killed,降级为 inconclusive_error 并运行两次。
def test_confirm_kills_demotes_flaky_kill(tmp_path, monkeypatch):
    from rippletest.probe import mutation
    root = init_repo(tmp_path, {
        "calc.py": "def f(x):\n    return x\n",
        "test_calc.py": (
            "from calc import f\n\n"
            "def test_f():\n"
            "    assert f(1) == 1\n"
        ),
    })
    commit_files(root, {
        "calc.py": (
            "def f(x):\n"
            "    return x > 0\n"
        ),
    })
    responses = iter([
        subprocess.CompletedProcess(
            [], 1, "FAILED test_calc.py::test_f\n", ""),
        subprocess.CompletedProcess([], 1, "1 failed\n", ""),
    ])
    calls = []

    def fake_sandbox_pytest(*args, **kwargs):
        calls.append((args, kwargs))
        return next(responses)

    monkeypatch.setattr(mutation, "run_sandbox_pytest", fake_sandbox_pytest)
    confirmed = _probe_repo(
        root, "HEAD~1", {"test_calc.py::test_f"},
        ProbeBudget(confirm_kills=True, max_mutants=1),
    )
    summary = confirmed["summary"]
    assert summary["killed"] == 0
    assert summary["inconclusive_error"] == 1
    assert len(calls) == 2


def test_mutation_parse_tests_run_reports_actual_count():
    from rippletest.probe.mutation import _parse_tests_run
    assert _parse_tests_run("1 failed, 2 passed in 0.12s", "") == 3
    assert _parse_tests_run("4 passed in 0.2s", "") == 4
    assert _parse_tests_run("no summary", "") is None


def test_sha256_staleness_guard(tmp_path):
    root = init_repo(tmp_path, {
        "calc.py": "def f(x):\n    return x\n",
        "test_calc.py": (
            "from calc import f\n\n"
            "def test_f():\n"
            "    assert f(1) == 1\n"
        ),
    })
    commit_files(root, {
        "calc.py": (
            "def f(x):\n"
            "    return x > 0\n"
        ),
    })
    artifact = _probe_repo(
        root, "HEAD~1", {"test_calc.py::test_f"}, ProbeBudget())
    out = str(tmp_path / "probe.json")
    artifact_builder.save_probe_artifact(out, artifact)
    loaded = artifact_builder.load_probe_artifact(out, verify_root=root)
    assert loaded["schema_version"] == artifact_builder.PROBE_SCHEMA_VERSION
    assert "calc.py" in loaded["file_sha256"]
    write(root, {"calc.py": "def f(x):\n    return x >= 0\n"})
    with pytest.raises(artifact_builder.StaleProbeArtifactError):
        artifact_builder.load_probe_artifact(out, verify_root=root)


# 预算有限时优先 cold line 且覆盖测试更少的候选,避免 hot 函数耗尽预算。
def test_budget_prioritizes_cold_lines_with_fewer_covering_tests(tmp_path):
    root = init_repo(tmp_path, {
        "calc.py": "def placeholder():\n    return 0\n",
        "test_calc.py": "def test_placeholder():\n    assert True\n",
    })
    commit_files(root, {
        "calc.py": (
            "def hot(x):\n"
            "    return x > 0\n"
            "\n"
            "def cold(x):\n"
            "    return x > 0\n"
        ),
        "test_calc.py": (
            "from calc import hot, cold\n\n"
            "def test_hot_1():\n    assert hot(1)\n\n"
            "def test_hot_2():\n    assert hot(1)\n\n"
            "def test_hot_3():\n    assert hot(1)\n\n"
            "def test_cold():\n    assert cold(1)\n"
        ),
    })
    selected = {
        "test_calc.py::test_hot_1",
        "test_calc.py::test_hot_2",
        "test_calc.py::test_hot_3",
        "test_calc.py::test_cold",
    }
    artifact = _probe_repo(
        root, "HEAD~1", selected,
        ProbeBudget(max_mutants=1),
    )
    assert [c["cluster_id"] for c in artifact["clusters"]] == ["calc.py:5"]
    assert artifact["summary"]["skipped_budget"] > 0


def test_fallback_pass_mutant_skips_noop(tmp_path):
    from rippletest.probe.accounting import ScopedStatement

    stmt = ScopedStatement(
        path="f.py", qualname="f", span_start=2, span_end=2,
        diff_lines=(2,), covering_tests=("t.py::test_f",),
        enclosing_func_tested=True,
    )
    raw = b"def f():\n    pass\n"
    counter = [0]
    assert artifact_builder._fallback_pass_mutant(
        raw, stmt, counter, "stmt_to_pass", "ub") is None
    assert counter == [0]


def test_untested_function_cluster_gap_kind_validates():
    from rippletest.probe.schema import ProbeCluster

    cluster = ProbeCluster(
        cluster_id="f.py:1", gap_kind="unexecuted_function",
        path="f.py", lineno=1, span=[1, 2])
    assert cluster.gap_kind == "unexecuted_function"


def test_git_log_summary_uses_base_head_range(tmp_path):
    root = init_repo(tmp_path, {
        "calc.py": "def is_positive(x):\n    return x >= 0\n",
        "test_calc.py": (
            "from calc import is_positive\n\n"
            "def test_positive():\n"
            "    assert is_positive(1) is True\n"
        ),
    })
    write(root, {"calc.py": "def is_positive(x):\n    return x > 0\n"})
    commit_files(root, {"calc.py": "def is_positive(x):\n    return x > 0\n"},
            "second commit msg")
    write(root, {"calc.py": "def is_positive(x):\n    return x >= 1\n"})
    commit_files(root, {"calc.py": "def is_positive(x):\n    return x >= 1\n"},
            "third commit msg")
    artifact = _probe_repo(
        root, "HEAD~2", {"test_calc.py::test_positive"},
        ProbeBudget(),
    )
    assert "second commit msg" in artifact["git_log_summary"]
    assert "third commit msg" in artifact["git_log_summary"]

    dirty_root = init_repo(tmp_path, {
        "calc.py": "def is_positive(x):\n    return x >= 0\n",
        "test_calc.py": (
            "from calc import is_positive\n\n"
            "def test_positive():\n"
            "    assert is_positive(1) is True\n"
        ),
    }, name="dirty_repo")
    write(dirty_root, {
        "calc.py": "def is_positive(x):\n    return x > 0\n"})
    dirty = _probe_repo(
        dirty_root, "HEAD", {"test_calc.py::test_positive"},
        ProbeBudget(),
    )
    assert dirty["dirty"] is True
    assert dirty["git_log_summary"] == ""


def test_ripple_probe_cli_rejects_in_repo_output_outside_dot_ripple(tmp_path):
    root = str(tmp_path / "repo")
    os.makedirs(root)
    for args in (
        ("probe", "--out", "probe.json"),
        ("triage", "--out", "triage.json"),
        ("audit", "--no-agent", "--probe-out", "probe.json"),
    ):
        proc = run_cli(root, *args)
        assert proc.returncode == 2, proc.stdout + proc.stderr
        assert "inside the repository" in proc.stderr
    assert not os.path.exists(os.path.join(root, "probe.json"))
    assert not os.path.exists(os.path.join(root, "triage.json"))


# 端到端 probe 不改变工作树状态;--fail-on-survivor 有存活 mutant 时返回 3。
def test_ripple_probe_cli_end_to_end_leaves_workspace_unchanged(tmp_path):
    root = init_repo(tmp_path, {
        "calc.py": "def is_positive(x):\n    return x >= 0\n",
        "test_calc.py": (
            "from calc import is_positive\n\n"
            "def test_positive():\n"
            "    assert is_positive(1) is True\n"
        ),
    })
    rec = run_cli(root, "record")
    assert rec.returncode == 0, rec.stdout + rec.stderr
    commit_files(root, {
        "calc.py": (
            "def is_positive(x):\n"
            "    return x > 0\n"
        ),
    })
    before = subprocess.run(
        ["git", "status", "--porcelain"], cwd=root,
        capture_output=True, text=True, check=True).stdout
    out = str(tmp_path / "probe.json")
    rep = str(tmp_path / "probe.md")
    proc = run_cli(
        root, "probe", "--out", out, "--report", rep)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    after = subprocess.run(
        ["git", "status", "--porcelain"], cwd=root,
        capture_output=True, text=True, check=True).stdout
    assert before == after
    assert os.path.exists(out) and os.path.exists(rep)
    with open(out, encoding="utf-8") as fh:
        data = json.load(fh)
    assert data["schema_version"] == artifact_builder.PROBE_SCHEMA_VERSION
    assert data["summary"]["survived"] >= 1
    with open(rep, encoding="utf-8") as fh:
        assert "Evaluated" in fh.read()
    failed = run_cli(
        root, "probe", "--out", out, "--fail-on-survivor")
    assert failed.returncode == 3, failed.stdout + failed.stderr


# replaced_file 无论正常退出或异常都恢复原文件内容。
def test_replaced_file_restores_on_success_and_error(tmp_path):
    from rippletest.runtime.file_edit import replace_span, replaced_file

    original = b"abc"
    assert replace_span(original, 1, 2, b"X") == b"aXc"

    path = tmp_path / "target.py"
    path.write_bytes(original)
    with replaced_file(str(path), b"mutated"):
        assert path.read_bytes() == b"mutated"
    assert path.read_bytes() == original

    with pytest.raises(RuntimeError), replaced_file(str(path), b"mutated"):
        raise RuntimeError("boom")
    assert path.read_bytes() == original
