import json
import os
import tempfile
import time
from dataclasses import dataclass

from rippletest.core import diff, selection_api
from rippletest.io import read_python_source
from rippletest.probe.accounting import (
    DiffAccounting,
    ScopedStatement,
    UnprobedChange,
    classify_file_role,
    classify_new_side_changes,
)
from rippletest.runtime.sandbox import (
    SandboxWorktree,
    raise_for_import_leak,
    run_sandbox_pytest,
)

__all__ = [
    "HeadCoverageBridgeResult",
    "ScopedStatement",
    "UnprobedChange",
    "classify_file_role",
    "collect_head_coverage",
]


@dataclass
class HeadCoverageBridgeResult:
    exit_code: int
    head_run_sec: float
    failed_nodeids: list[str]
    durations: dict[str, float]
    executed: list[ScopedStatement]
    unexecuted_branch_in_tested_func: list[ScopedStatement]
    unexecuted_function: list[ScopedStatement]
    unprobed_changes: list[UnprobedChange]
    cosmetic_files: list[str]


# 读取变更 Python 文件的新侧源码;读取失败的文件跳过,
# 记账阶段会把它当作无法归因的 unprobed 改动。
def _read_sources(
    root: str,
    changed: dict[str, set[int]],
) -> dict[str, str]:
    sources: dict[str, str] = {}
    for path in changed:
        if not path.endswith(".py"):
            continue
        try:
            sources[path] = read_python_source(os.path.join(root, path))
        except OSError:
            continue
    return sources


def _to_bridge_lists(
    accounting: DiffAccounting,
) -> tuple[list[ScopedStatement], list[ScopedStatement],
           list[ScopedStatement], list[UnprobedChange]]:
    return (
        list(accounting.executed),
        list(accounting.unexecuted_branch_in_tested_func),
        list(accounting.unexecuted_function),
        list(accounting.unprobed_changes),
    )


def collect_head_coverage(
    sandbox: SandboxWorktree,
    ref: str,
    selected_nodeids: set[str],
    *,
    source_rel: str | None = None,
    collected_test_files: set[str] | None = None,
    timeout: float = 600.0,
    target_pkgs: tuple[str, ...] = (),
    expect_relpaths: tuple[str, ...] = (),
    new_changed: dict[str, set[int]] | None = None,
    cosmetic_files: set[str] | None = None,
) -> HeadCoverageBridgeResult:
    source_rel = source_rel if source_rel is not None else sandbox.source_rel
    collected_test_files = collected_test_files or set()
    root = getattr(sandbox, "worktree_root", None)
    changed: dict[str, set[int]] | None = None
    cosmetic: set[str] | None = None
    # 调用方已按 selection plan 算过新侧变更与 cosmetic 时直接复用,
    # 两者缺一就回退到 git diff + cosmetic 判定重新计算。
    if new_changed is not None and cosmetic_files is not None:
        changed = {
            path: set(lines)
            for path, lines in new_changed.items()
            if path not in cosmetic_files
        }
        cosmetic = set(cosmetic_files)
    elif root:
        try:
            changed = diff.changed_lines_new_side(ref, cwd=root)
            cosmetic = selection_api.cosmetic_python_changes(changed, ref, root)
            for path in cosmetic:
                changed.pop(path, None)
        except (OSError, RuntimeError):
            changed = None
            cosmetic = None
    payload: dict = {
        "line_hits": {}, "outside_lines": {},
        "durations": {}, "failed_nodeids": [],
    }
    exit_code = 0
    elapsed = 0.0
    # 没有选中测试时保持空 payload/rc=0;有选中节点时只跑一次 head 测试
    # 并收集行覆盖、外部 import-time 行、失败节点与耗时。
    if selected_nodeids:
        with tempfile.TemporaryDirectory(prefix="ripple-head-") as tmp:
            out_path = os.path.join(tmp, "head.json")
            start = time.perf_counter()
            proc = run_sandbox_pytest(
                sandbox, [], timeout=timeout,
                selected_nodeids=sorted(selected_nodeids),
                record_head_out=out_path,
                focus_files=sorted(changed) if changed else None,
                target_pkgs=target_pkgs,
                expect_relpaths=expect_relpaths,
            )
            elapsed = time.perf_counter() - start
            raise_for_import_leak(proc)
            exit_code = proc.returncode
            if not os.path.exists(out_path):
                detail = (proc.stdout + proc.stderr)[-1000:].strip()
                raise RuntimeError(
                    "head coverage output missing after pytest exit "
                    f"(rc={proc.returncode})"
                    + (f": {detail}" if detail else ""))
            with open(out_path, encoding="utf-8") as fh:
                payload = json.load(fh)
    # head 运行失败时不做事后归因,直接保留 rc/失败节点/耗时供上层
    # 区分测试回归(head_run_failed)与其他 inconclusive 错误。
    if exit_code != 0:
        return HeadCoverageBridgeResult(
            exit_code=exit_code,
            head_run_sec=elapsed,
            failed_nodeids=list(payload.get("failed_nodeids", [])),
            durations=dict(payload.get("durations", {})),
            executed=[],
            unexecuted_branch_in_tested_func=[],
            unexecuted_function=[],
            unprobed_changes=[],
            cosmetic_files=[],
        )

    root_dir = str(root or "")
    if changed is None or cosmetic is None:
        changed = diff.changed_lines_new_side(ref, cwd=root_dir)
        cosmetic = selection_api.cosmetic_python_changes(
            changed, ref, root_dir)
        for path in cosmetic:
            changed.pop(path, None)
    accounting = classify_new_side_changes(
        changed=changed,
        sources=_read_sources(root_dir, changed),
        line_hits=payload.get("line_hits", {}),
        outside_lines=payload.get("outside_lines", {}),
        collected_test_files=collected_test_files,
        source_rel=source_rel,
    )
    executed, branches, functions, unprobed = _to_bridge_lists(accounting)
    return HeadCoverageBridgeResult(
        exit_code=exit_code,
        head_run_sec=elapsed,
        failed_nodeids=list(payload.get("failed_nodeids", [])),
        durations=dict(payload.get("durations", {})),
        executed=executed,
        unexecuted_branch_in_tested_func=branches,
        unexecuted_function=functions,
        unprobed_changes=unprobed,
        cosmetic_files=sorted(cosmetic),
    )
