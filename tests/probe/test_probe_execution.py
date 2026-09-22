from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from rippletest.probe import execution
from rippletest.probe.artifacts import ProbeCluster
from rippletest.probe.coverage_bridge import HeadCoverageBridgeResult
from rippletest.probe.execution import ProbeSelection, execute_probe_snapshot
from rippletest.runtime.sandbox import SandboxImportLeakError


# 最小 ProbeSelection fixture:计划 source_rel 与选中/全集测试集合。
def _selection():
    return ProbeSelection(
        plan=SimpleNamespace(source_rel="."),
        all_nodeids={"test_a.py::test_x"},
        selected={"test_a.py::test_x"},
        broken=set(),
        collected_test_files={"test_a.py"},
    )


def _bridge(exit_code: int, failed: list[str] | None = None):
    return HeadCoverageBridgeResult(
        exit_code=exit_code,
        head_run_sec=0.1,
        failed_nodeids=list(failed or []),
        durations={},
        executed=[],
        unexecuted_branch_in_tested_func=[],
        unexecuted_function=[],
        unprobed_changes=[],
        cosmetic_files=[],
    )


# 覆盖率桥 rc=1 映射 head_run_failed,rc=2 映射 inconclusive;
# 失败时不写 artifact。
@pytest.mark.parametrize("exit_code,error_kind", [
    (1, execution.PROBE_ERROR_HEAD_RUN),
    (2, execution.PROBE_ERROR_INCONCLUSIVE),
])
def test_execute_probe_snapshot_reports_head_failure(
    monkeypatch, exit_code, error_kind,
):
    monkeypatch.setattr(
        execution.coverage_bridge,
        "collect_head_coverage",
        lambda *args, **kwargs: _bridge(exit_code),
    )
    result = execute_probe_snapshot(
        object(), "base", {}, selection=_selection())
    assert result.exit_code == exit_code
    assert result.artifact is None
    assert result.error_kind == error_kind
    assert "head run failed" in (result.error or "")


# source 越出仓库边界时 fail closed,退出码 2 且不运行 probe。
def test_execute_probe_reports_invalid_source_root(tmp_path):
    from rippletest.probe import pipeline
    from rippletest.probe.budget import ProbeBudget
    from rippletest.probe.pipeline import ProbeRequest

    root = tmp_path / "repo"
    root.mkdir()
    ripple_map = {
        "ref": "HEAD", "source": ".", "tests": {}, "reads": {},
        "outside_reads": set(), "funcmaps": {}, "dynamic": {},
        "import_time": {}, "durations": {},
    }
    request = ProbeRequest(
        path=None, since=None, source="../outside", remote=None,
        out=str(tmp_path / "probe.json"), budget=ProbeBudget())
    outcome = pipeline.execute_probe(
        str(root), request, ripple_map=ripple_map)
    assert outcome.exit_code == 2
    assert "must stay inside the repository" in (outcome.error or "")


# 覆盖率桥或 artifact builder 抛沙箱导入泄漏时原样上抛,
# 由 CLI 映射为专用退出码。
def test_execute_probe_snapshot_reports_bridge_import_leak(monkeypatch):
    def leak(*args, **kwargs):
        raise SandboxImportLeakError("leak")

    monkeypatch.setattr(
        execution.coverage_bridge, "collect_head_coverage", leak)
    with pytest.raises(SandboxImportLeakError):
        execute_probe_snapshot(
            object(), "base", {}, selection=_selection())


def test_execute_probe_snapshot_reports_runner_import_leak(monkeypatch):
    monkeypatch.setattr(
        execution.coverage_bridge,
        "collect_head_coverage",
        lambda *args, **kwargs: _bridge(0),
    )

    def leak(*args, **kwargs):
        raise SandboxImportLeakError("runner leak")

    monkeypatch.setattr(execution.artifact_builder, "build_probe_artifact", leak)
    with pytest.raises(SandboxImportLeakError):
        execute_probe_snapshot(
            object(), "base", {}, selection=_selection())


def test_execute_probe_snapshot_returns_artifact(monkeypatch):
    bridge = _bridge(0)
    monkeypatch.setattr(
        execution.coverage_bridge,
        "collect_head_coverage",
        lambda *args, **kwargs: bridge,
    )
    monkeypatch.setattr(
        execution.artifact_builder, "build_probe_artifact", lambda *args, **kwargs: {"ok": True})
    result = execute_probe_snapshot(
        object(), "base", {}, selection=_selection())
    assert result.exit_code == 0
    assert result.artifact == {"ok": True}
    assert result.bridge is bridge
    assert result.error is None


# 覆盖率桥子进程成功但无输出 JSON 时视为 inconclusive error,不生成 artifact。
def test_execute_probe_snapshot_missing_head_output_is_error(monkeypatch):
    import types

    monkeypatch.setattr(
        "rippletest.probe.coverage_bridge.run_sandbox_pytest",
        lambda *args, **kwargs: types.SimpleNamespace(
            returncode=0, stdout="", stderr=""),
    )
    result = execute_probe_snapshot(
        object(), "base", {}, selection=_selection())
    assert result.exit_code == 2
    assert result.error_kind == execution.PROBE_ERROR_INCONCLUSIVE
    assert "output missing" in (result.error or "")


# 探针预算字段拒绝负值、零测试上限和零超时等非法下界。
def test_probe_budget_rejects_negative_or_zero_values():
    from rippletest.probe.budget import ProbeBudget
    for kwargs in (
        {"max_mutants": -1},
        {"max_tests_per_mutant": 0},
        {"per_mutant_timeout": 0},
        {"time_budget": -1},
    ):
        with pytest.raises(ValidationError):
            ProbeBudget(**kwargs)


# 缺失 checksum 的 artifact 在 freshness 校验阶段直接拒绝,
# 即使带越界 file_sha256 路径也不放行。
def test_probe_artifact_rejects_file_path_traversal(tmp_path):
    from rippletest.probe.artifacts import (
        verify_probe_freshness,
    )
    artifact = {
        "schema_version": 1, "base_ref": "b", "head_sha": "",
        "dirty": False, "source_rel": ".", "operator_tier": "core",
        "budget": {}, "summary": {
            "total_candidates": 0, "evaluated_mutants": 0,
            "killed": 0, "survived": 0, "inconclusive_test_cap": 0,
            "inconclusive_timeout": 0, "inconclusive_error": 0,
            "skipped_budget": 0, "evaluated_fraction": 0.0,
            "conditional_kill_rate": 0.0, "strict_kill_rate": 0.0,
            "inconclusive_rate": 0.0, "head_run_sec": 0.0,
            "probe_only_sec": 0.0,
        },
        "file_sha256": {"../outside.py": "abc"},
    }
    with pytest.raises(ValueError, match="checksum"):
        verify_probe_freshness(
            artifact, str(tmp_path), check_head=False)


# ProbeCluster 校验必需字段与 evaluation 结构;缺核心字段抛 ValidationError。
def test_probe_cluster_model_requires_core_fields():
    cluster = ProbeCluster.model_validate({
        "cluster_id": "calc.py:2",
        "path": "calc.py",
        "lineno": 2,
        "span": [2, 2],
        "evaluations": [{
            "mutant_id": "m_001",
            "byte_start": 1,
            "byte_end": 2,
            "status": "survived",
        }],
    })
    assert cluster.evaluations[0].mutant_id == "m_001"
    with pytest.raises(ValidationError):
        ProbeCluster.model_validate({"cluster_id": "x"})


# ProbeBudget 在 ProbeBudgetConfig 基础上只额外增加 operator_tier 字段。
def test_probe_budget_config_covers_dataclass_fields():
    from rippletest.probe.budget import ProbeBudget, ProbeBudgetConfig
    config_fields = set(ProbeBudgetConfig.model_fields)
    budget_fields = set(ProbeBudget.model_fields)
    assert config_fields < budget_fields
    assert budget_fields - config_fields == {"operator_tier"}
