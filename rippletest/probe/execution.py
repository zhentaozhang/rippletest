import subprocess
from dataclasses import dataclass
from typing import Literal

from rippletest.core import pipeline as core_pipeline
from rippletest.core import selection_api
from rippletest.core.selection_api import SelectionPlan
from rippletest.probe import artifact_builder, coverage_bridge
from rippletest.probe.budget import ProbeBudget
from rippletest.probe.coverage_bridge import HeadCoverageBridgeResult
from rippletest.runtime.sandbox import (
    TIMEOUT_RC,
    SandboxImportLeakError,
    SandboxWorktree,
)

ProbeErrorKind = Literal[
    "head_run_failed", "sandbox_import_leak", "inconclusive_error"
]
PROBE_ERROR_HEAD_RUN: ProbeErrorKind = "head_run_failed"
PROBE_ERROR_IMPORT_LEAK: ProbeErrorKind = "sandbox_import_leak"
PROBE_ERROR_INCONCLUSIVE: ProbeErrorKind = "inconclusive_error"


@dataclass(frozen=True)
class ProbeSelection:
    plan: SelectionPlan
    all_nodeids: set[str]
    selected: set[str]
    broken: set[str]
    collected_test_files: set[str]


@dataclass(frozen=True)
class ProbeRunResult:
    exit_code: int
    bridge: HeadCoverageBridgeResult | None = None
    artifact: dict | None = None
    error: str | None = None
    error_kind: ProbeErrorKind | None = None


def select_probe_tests(
    sandbox_wt: SandboxWorktree,
    ripple_map: dict,
    ref: str,
    *,
    path: str | None = None,
    source: str | None = None,
) -> ProbeSelection:
    # 与 core pipeline 共用增量收集/选择计划;selected 合并 broken 文件,
    # 让收集失败的测试文件也在 head run 中报出错误而不是静默漏掉。
    prepared = selection_api.prepare_changes(
        sandbox_wt.worktree_root, ripple_map, ref, source=source)
    collected = (
        core_pipeline.collect_incrementally(
            sandbox_wt.worktree_root, ripple_map, ref,
            prepared=prepared, sandbox=sandbox_wt)
        if path is None else None
    )
    if collected is not None:
        all_nodeids, broken = collected
    else:
        all_nodeids, broken = selection_api.collect_suite(path, sandbox=sandbox_wt)
    plan = selection_api.build_selection_plan(
        sandbox_wt.worktree_root, ripple_map, ref, all_nodeids,
        source=source, prepared_changes=prepared)
    selected = set(plan.selected) | set(broken)
    collected_files = {
        nodeid.split("::", 1)[0]
        for nodeid in (set(all_nodeids) | selected)
    }
    return ProbeSelection(
        plan=plan,
        all_nodeids=set(all_nodeids),
        selected=selected,
        broken=set(broken),
        collected_test_files=collected_files,
    )


def execute_probe_snapshot(
    sandbox_wt: SandboxWorktree,
    ref: str,
    ripple_map: dict,
    *,
    selection: ProbeSelection | None = None,
    path: str | None = None,
    source: str | None = None,
    source_rel: str | None = None,
    budget: ProbeBudget | None = None,
    timeout: float = 600.0,
) -> ProbeRunResult:
    if selection is None:
        selection = select_probe_tests(
            sandbox_wt, ripple_map, ref, path=path, source=source)
    if source_rel is None:
        source_rel = selection.plan.source_rel
    # 超时/运行错误映射为 ProbeRunResult 的 inconclusive 结果;
    # head rc=1 归为测试回归 head_run_failed,其他非零 rc 归为 inconclusive;
    # import leak 直接上抛由外层 sandbox/CLI 处理。
    try:
        bridge = coverage_bridge.collect_head_coverage(
            sandbox_wt, ref, set(selection.selected),
            source_rel=source_rel,
            collected_test_files=set(selection.collected_test_files),
            timeout=timeout,
            new_changed=getattr(selection.plan, "new_changed", None),
            cosmetic_files=getattr(selection.plan, "cosmetic", None),
        )
    except SandboxImportLeakError:
        raise
    except subprocess.TimeoutExpired as exc:
        return ProbeRunResult(
            exit_code=TIMEOUT_RC,
            error=str(exc),
            error_kind=PROBE_ERROR_INCONCLUSIVE,
        )
    except RuntimeError as exc:
        return ProbeRunResult(
            exit_code=2,
            error=str(exc),
            error_kind=PROBE_ERROR_INCONCLUSIVE,
        )
    if bridge.exit_code != 0:
        if bridge.failed_nodeids:
            error = "regression failed: " + ", ".join(bridge.failed_nodeids)
        else:
            error = f"head run failed with exit code {bridge.exit_code}"
        error_kind = (
            PROBE_ERROR_HEAD_RUN if bridge.exit_code == 1
            else PROBE_ERROR_INCONCLUSIVE
        )
        return ProbeRunResult(
            exit_code=bridge.exit_code,
            bridge=bridge,
            error=error,
            error_kind=error_kind,
        )
    artifact = artifact_builder.build_probe_artifact(
        sandbox_wt, ref, bridge, budget=budget,
        source_rel=source_rel)
    return ProbeRunResult(exit_code=0, bridge=bridge, artifact=artifact)
