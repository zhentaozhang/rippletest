"""Shared facade for eval harness helpers."""

from rippletest.core import store
from rippletest.eval.base_record import record_base_map
from rippletest.eval.resume import (
    EVAL_SCHEMA_VERSION,
    RESUME_FINGERPRINT_KEY,
    expand_manifest_cases,
    load_resume_rows,
    prepare_manifest_run,
    prepare_resume_state,
    resume_fingerprint,
    row_matches_fingerprint,
    row_reusable,
    run_manifest_cases,
    run_manifest_resumable,
    stamp_resume_fingerprint,
)
from rippletest.eval.workflow import (
    EVAL_VERDICT_NAIVE_TEST,
    EVAL_VERDICT_NO_GAP,
    NAIVE_TEST_PROMPT,
    budget_from_case,
    managed_eval_client,
    run_naive_b1_arm,
)
from rippletest.probe import execution
from rippletest.probe.budget import ProbeBudget
from rippletest.runtime.sandbox import SandboxWorktree

__all__ = [
    "EVAL_SCHEMA_VERSION",
    "EVAL_VERDICT_NAIVE_TEST",
    "EVAL_VERDICT_NO_GAP",
    "NAIVE_TEST_PROMPT",
    "RESUME_FINGERPRINT_KEY",
    "budget_from_case",
    "expand_manifest_cases",
    "load_resume_rows",
    "managed_eval_client",
    "prepare_base_map",
    "prepare_manifest_run",
    "prepare_resume_state",
    "probe_head_artifact",
    "record_base_map",
    "resume_fingerprint",
    "row_matches_fingerprint",
    "row_reusable",
    "run_manifest_cases",
    "run_manifest_resumable",
    "run_naive_b1_arm",
    "stamp_resume_fingerprint",
]


# 在临时 base worktree 中恢复或记录 base map,失败带 error_prefix 抛错;
# 关闭 worktree 前读取 map,避免返回后文件随 worktree 删除消失。
def prepare_base_map(
    repo: str,
    base_sha: str,
    source_rel: str = ".",
    *,
    map_cache_dir: str | None = None,
    error_prefix: str = "base record",
) -> dict:
    base_worktree = SandboxWorktree.for_ref(repo, base_sha, source_rel=source_rel)
    try:
        rc, out = record_base_map(
            repo, base_worktree.worktree_root, source_rel, map_cache_dir=map_cache_dir)
        if rc != 0:
            raise RuntimeError(
                f"{error_prefix} failed rc={rc}: {out[-300:]}")
        return store.load_map(base_worktree.worktree_root)
    finally:
        base_worktree.close()


# 以 base map 为基线在 head worktree 上选择受影响测试并执行 probe;
# artifact 未生成时用 error/退出码抛 RuntimeError,不返回半成品。
def probe_head_artifact(
    head_worktree: SandboxWorktree,
    base_map: dict,
    base_sha: str,
    source_rel: str,
    budget: ProbeBudget,
    *,
    error_prefix: str = "probe",
) -> dict:
    selection = execution.select_probe_tests(
        head_worktree, base_map, base_sha, source=source_rel)
    result = execution.execute_probe_snapshot(
        head_worktree, base_sha, base_map, selection=selection,
        source_rel=source_rel, budget=budget)
    if result.artifact is None:
        raise RuntimeError(
            result.error or f"{error_prefix} failed rc={result.exit_code}")
    return result.artifact
