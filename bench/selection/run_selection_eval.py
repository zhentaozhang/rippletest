#!/usr/bin/env python3
"""Selection benchmark for rippletest (Track A).

For each manifest row (repo, base, head):
  1. record a map at base in an isolated worktree
  2. run the full pytest suite at head in an isolated worktree
  3. compute ripple's selection at head in another isolated worktree
  4. run only the selected tests in another isolated worktree
  5. write one JSONL row with failures, misses, timings and selection info

No LLM or network access is required.
"""

import argparse
import ast
import functools
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from bench.common import (  # noqa: E402
    add_worktree,
    append_row,
    base_env,
    load_done,
    load_manifest,
    percentile,
    record_base,
    remove_worktree,
    resolve_commit,
    run_git,
)
from rippletest.core import provenance, selection_api, store  # noqa: E402
from rippletest.core import resolve as core_resolve  # noqa: E402
from rippletest.io import read_python_source  # noqa: E402
from rippletest.runtime.pytest_select_plugin import (  # noqa: E402
    selected_file_args,
)


# 将可选的基准 patch 以二进制方式应用到隔离 worktree;缺失或应用失败直接抛错。
def _apply_patch(worktree: str, patch_path: str) -> None:
    if not os.path.isfile(patch_path):
        raise ValueError(f"patch file does not exist: {patch_path}")
    proc = run_git(
        worktree, "apply", "--whitespace=nowarn", "--binary", patch_path)
    if proc.returncode != 0:
        raise RuntimeError(
            f"git apply failed for {patch_path}: {proc.stderr.strip()}")


# 探测解释器是否安装 hypothesis;是则固定 seed 以降低基准结果随机性,
# 结果按解释器路径缓存。
@functools.lru_cache(maxsize=16)
def _determinism_args(python_executable: str) -> tuple[str, ...]:
    try:
        proc = subprocess.run(
            [python_executable, "-c", "import hypothesis"],
            capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return ()
    if proc.returncode == 0:
        return ("--hypothesis-seed=0",)
    return ()


# 在指定 worktree 运行 pytest 并由基准插件写 JSON 结果;selected nodeids
# 写入临时 JSON 交给插件过滤,并用 selected_file_args 限制收集范围,
# 超时统一记为 124;插件结果缺失时用空字段兜底。
def _run_pytest(
    cwd: str,
    *,
    nodeids: list[str] | None,
    pytest_args: list[str],
    pythonpath: list[str],
    python_executable: str,
    env_extra: dict[str, str],
    result_path: str,
    timeout: float,
) -> dict[str, Any]:
    # 显式传入空 selected 列表时无需启动 pytest,直接返回空结果。
    if nodeids is not None and not nodeids:
        return {
            "returncode": 0,
            "elapsed": 0.0,
            "collected": [],
            "outcomes": {},
            "durations": {},
            "collection_errors": [],
        }
    env = base_env(
        extra_pythonpath=[PLUGIN_DIR, *pythonpath],
        env_extra=env_extra,
    )
    env["RIPPLE_EVAL_RESULT_PATH"] = result_path
    if nodeids is not None:
        selected_path = result_path + ".selected.json"
        with open(selected_path, "w", encoding="utf-8") as handle:
            json.dump(sorted(set(nodeids)), handle, ensure_ascii=False)
        env["RIPPLE_EVAL_SELECTED_PATH"] = selected_path
    cmd = [
        python_executable,
        "-m",
        "pytest",
        "-p",
        "no:cacheprovider",
        "-p",
        "ripple_eval_pytest_plugin",
        *pytest_args,
    ]
    if nodeids is not None:
        cmd.extend(selected_file_args(nodeids))
    start = time.perf_counter()
    timed_out = False
    returncode = 0
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        returncode = proc.returncode
    except subprocess.TimeoutExpired:
        timed_out = True
        returncode = 124
    elapsed = time.perf_counter() - start
    payload: dict[str, Any] = {}
    try:
        with open(result_path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, json.JSONDecodeError):
        payload = {}
    payload["returncode"] = returncode
    payload["elapsed"] = elapsed
    payload["timed_out"] = timed_out
    payload.setdefault("collected", [])
    payload.setdefault("outcomes", {})
    payload.setdefault("durations", {})
    payload.setdefault("collection_errors", [])
    return payload


# 对比旧 map/旧源码与当前工作树,为变更行打细类标签;标签仅用于基准
# 统计 escalation 原因,不影响 ripple 的正式选择逻辑。
def _change_types(
    path: str,
    plan: Any,
    ripple_map: dict[str, Any],
    root: str,
) -> list[str]:
    ref = str(ripple_map.get("ref") or "")
    old_map = (ripple_map.get("funcmaps") or {}).get(path) or {}
    old_qualnames = set(old_map.values())
    old_decorators: set[int] = set()
    old_signatures: set[int] = set()
    old_source = core_resolve.git_show(ref, path, root) if ref else None
    if old_source:
        try:
            old_tree = ast.parse(old_source)
            old_decorators = core_resolve._collect_decorator_lines(
                old_source, old_tree)
            old_signatures = core_resolve._collect_signature_lines(
                old_source, old_tree)
        except (SyntaxError, ValueError):
            pass
    try:
        new_source = read_python_source(os.path.join(root, path))
    except OSError:
        new_source = ""
    new_side = core_resolve._NewSide.parse(new_source) if new_source else None
    labels: list[str] = []
    for line in sorted(
            (plan.changed.get(path) or {}).get("mod") or set()):
        qualname = old_map.get(line)
        if qualname is None or line in old_decorators or line in old_signatures:
            labels.append("module_or_signature_before")
        else:
            labels.append("function_body")
    for line in sorted(plan.new_changed.get(path) or set()):
        qualname = new_side.qualnames.get(line) if new_side else None
        text = (
            new_side.source_lines[line - 1].strip()
            if new_side is not None and 1 <= line <= len(new_side.source_lines)
            else ""
        )
        if new_side is not None and line in new_side.string_lines:
            labels.append("docstring_or_string")
            continue
        if not text or text.startswith("#"):
            labels.append("comment_or_blank")
            continue
        if qualname is None:
            labels.append("module_level_or_unmapped")
        elif qualname not in old_qualnames:
            labels.append("new_symbol")
        elif new_side is not None and line in new_side.signature_lines:
            labels.append("signature_change")
        elif new_side is not None and line in new_side.decorator_lines:
            labels.append("decorator_change")
        else:
            labels.append("function_body")
    unique = sorted(set(labels))
    return unique or ["no_python_lines"]


def _is_function_only_change(types: list[str]) -> bool:
    return bool(types) and all(
        item in ("function_body", "comment_or_blank", "docstring_or_string")
        for item in types)


# 归纳文件被升级为文件级执行的原因(dynamic/import_time/memoized/
# non_python/deleted/pytest_config/签名或模块级变化),无其他原因时标记
# function_only_escalation 兜底。
def _escalation_reasons(
    path: str,
    plan: Any,
    ripple_map: dict[str, Any],
    root: str,
) -> list[str]:
    import_time = ripple_map.get("import_time") or {}
    old_memoized = set()
    ref = str(ripple_map.get("ref") or "")
    old_source = core_resolve.git_show(ref, path, root) if ref else None
    if old_source:
        try:
            old_memoized = core_resolve._collect_memoized_names(old_source)
        except (SyntaxError, ValueError):
            old_memoized = set()
    try:
        new_source = read_python_source(os.path.join(root, path))
    except OSError:
        new_source = ""
    new_side = core_resolve._NewSide.parse(new_source) if new_source else None
    reasons: list[str] = []
    if plan.escalated.get(path):
        reasons.append("dynamic")
    changed_functions = set(plan.func_changes.get(path, set()))
    if changed_functions & set(import_time.get(path, [])):
        reasons.append("import_time")
    memoized = old_memoized | (
        set(new_side.memoized) if new_side is not None else set())
    if changed_functions & memoized:
        reasons.append("memoized")
    if not path.endswith(".py"):
        reasons.append("non_python")
    elif not os.path.exists(os.path.join(root, path)):
        reasons.append("deleted_file")
    if path in plan.config_changes:
        reasons.append("pytest_config")
    change_types = _change_types(path, plan, ripple_map, root)
    if not _is_function_only_change(change_types):
        reasons.append("true_module_or_signature")
    if not reasons:
        reasons.append("function_only_escalation")
    return reasons


def _change_scope(plan: Any, ripple_map: dict[str, Any], root: str) -> str:
    if not plan.changed:
        return "no_changes"
    types: list[str] = []
    for path in plan.changed:
        if not path.endswith(".py"):
            types.append("non_python")
            continue
        types.extend(_change_types(path, plan, ripple_map, root))
    if not types:
        return "non_python"
    if _is_function_only_change(types):
        return "function_only"
    if all(item in ("function_body", "comment_or_blank",
                    "docstring_or_string") for item in types):
        return "function_only"
    return "module_or_signature"


def _escalation_map(
    plan: Any,
    ripple_map: dict[str, Any],
    root: str,
) -> dict[str, list[str]]:
    return {
        path: _escalation_reasons(path, plan, ripple_map, root)
        for path in sorted(plan.module_files)
    }


def _change_type_map(
    plan: Any,
    ripple_map: dict[str, Any],
    root: str,
) -> dict[str, list[str]]:
    return {
        path: _change_types(path, plan, ripple_map, root)
        for path in sorted(plan.changed)
        if path.endswith(".py")
    }


# 把 base record 失败归类为 timeout/missing_dependency/base_tests_failed/
# record_failed。
def _classify_record_error(returncode: int, output: str) -> str:
    if "timed out" in output.lower() or returncode == 124:
        return "timeout"
    if "ModuleNotFoundError" in output:
        return "missing_dependency"
    if "pytest reported test failures" in output:
        return "base_tests_failed"
    return "record_failed"


# 汇总选中运行中失败的测试;若某文件在选中运行中收集失败,把完整运行里
# 该文件的失败测试也计作已选中,避免收集错误造成虚假漏选。
def _selected_failures(
    selected_args: list[str],
    selected_result: dict[str, Any],
    full_failed: set[str],
) -> set[str]:
    failed = {
        nodeid
        for nodeid, outcome in selected_result.get("outcomes", {}).items()
        if outcome == "failed"
    }
    collection_errors = set(selected_result.get("collection_errors", []))
    for nodeid in full_failed:
        file_part = nodeid.split("::", 1)[0]
        if file_part in selected_args and file_part in collection_errors:
            failed.add(nodeid)
    return failed


# 单个基准用例的完整流程:隔离 worktree 上记录 base map,构造 head 的
# full/selected 两个 worktree,分别跑完整套件和 ripple 选择结果;所有
# worktree 在 finally 中清理。
def _case_row(
    case: dict[str, Any],
    *,
    base_sha: str,
    head_sha: str,
    repo: str,
    trust_dynamic: bool | None = None,
) -> dict[str, Any]:
    work_root = tempfile.mkdtemp(prefix="ripple-bench-")
    base_wt = os.path.join(work_root, "base")
    full_wt = os.path.join(work_root, "head_full")
    select_wt = os.path.join(work_root, "head_select")
    added: list[str] = []
    row: dict[str, Any] = {
        "case_id": case["case_id"],
        "repo": repo,
        "base": base_sha,
        "head": head_sha,
        "category": case.get("category", "unknown"),
        "rule": case.get("rule") or case.get("category", "unknown"),
        "origin": case.get("origin", "real"),
        "status": "error",
        "error": None,
    }
    timeout = float(case.get("timeout", 600.0))
    pytest_args = case.get("pytest_args") or ["-q"]
    if not isinstance(pytest_args, list):
        pytest_args = [str(pytest_args)]
    pythonpath = case.get("pythonpath") or []
    if not isinstance(pythonpath, list):
        pythonpath = [str(pythonpath)]
    python_executable = str(case.get("python") or sys.executable)
    pytest_args = [*pytest_args, *_determinism_args(python_executable)]
    env_extra = case.get("env") or {}
    if not isinstance(env_extra, dict):
        env_extra = {}
    env_extra = {
        str(key): str(value) for key, value in env_extra.items()
    }
    use_trust_dynamic = bool(
        case.get("trust_dynamic", False)
        if trust_dynamic is None else trust_dynamic)
    patch_path = case.get("patch")
    row["trust_dynamic"] = use_trust_dynamic
    if patch_path:
        row["patch"] = str(patch_path)
    try:
        add_worktree(repo, base_wt, base_sha)
        added.append(base_wt)
        record_rc, record_sec, record_out = record_base(
            base_wt,
            source_rel=case.get("source_rel"),
            timeout=timeout,
            pythonpath=pythonpath,
            python_executable=python_executable,
            env_extra=env_extra,
        )
        row["record_returncode"] = record_rc
        row["record_sec"] = round(record_sec, 4)
        map_path = os.path.join(base_wt, ".ripple", "map.json")
        if record_rc != 0 or not os.path.isfile(map_path):
            row["status"] = "base_record_failed"
            row["error"] = record_out[-500:] or None
            row["error_kind"] = _classify_record_error(record_rc, record_out)
            return row
        row["map_bytes"] = os.path.getsize(map_path)
        ripple_map = store.load_map(base_wt)

        add_worktree(repo, full_wt, head_sha)
        added.append(full_wt)
        add_worktree(repo, select_wt, head_sha)
        added.append(select_wt)
        # 可选 patch 同时应用到 full 和 select worktree,保证对照公平。
        if patch_path:
            _apply_patch(full_wt, str(patch_path))
            _apply_patch(select_wt, str(patch_path))

        full_result = _run_pytest(
            full_wt,
            nodeids=None,
            pytest_args=pytest_args,
            pythonpath=pythonpath,
            python_executable=python_executable,
            env_extra=env_extra,
            result_path=os.path.join(work_root, "full.json"),
            timeout=timeout,
        )
        if full_result.get("timed_out"):
            row["status"] = "timeout"
            row["error"] = "full pytest timed out"
            return row
        full_collected = set(full_result.get("collected", []))
        collected_order = {
            nodeid: idx
            for idx, nodeid in enumerate(full_result.get("collected", []))
        }
        raw_full_failed = {
            nodeid
            for nodeid, outcome in full_result.get("outcomes", {}).items()
            if outcome == "failed"
        }
        # 完整运行出现失败时重跑这些失败用例一次,只把两次都失败的视为
        # 真实失败,过滤 flaky 用例以稳定漏选统计。
        flaky_tests: set[str] = set()
        if raw_full_failed:
            verify_result = _run_pytest(
                full_wt,
                nodeids=sorted(
                    raw_full_failed,
                    key=lambda nodeid: (
                        collected_order.get(nodeid, len(collected_order)),
                        nodeid)),
                pytest_args=pytest_args,
                pythonpath=pythonpath,
                python_executable=python_executable,
                env_extra=env_extra,
                result_path=os.path.join(work_root, "verify_failures.json"),
                timeout=timeout,
            )
            if (not verify_result.get("timed_out")
                    and verify_result.get("returncode") in (0, 1)):
                verify_outcomes = verify_result.get("outcomes", {})
                flaky_tests = {
                    nodeid for nodeid in raw_full_failed
                    if verify_outcomes.get(nodeid) != "failed"
                }
        full_failed = raw_full_failed - flaky_tests
        row["flaky_tests"] = sorted(flaky_tests)
        full_collection_errors = set(
            full_result.get("collection_errors", []))

        # 以完整收集到的 nodeid 作为全集运行 ripple 选择;收集失败的
        # 文件直接纳入选中原因,防止因无法收集而漏掉失败。
        ref = provenance.resolve_diff_ref(ripple_map, None)
        selection_start = time.perf_counter()
        plan = selection_api.build_selection_plan(
            select_wt,
            ripple_map,
            ref,
            full_collected,
            all_changes=bool(case.get("all_changes", False)),
            trust_dynamic=use_trust_dynamic,
        )
        selection_sec = time.perf_counter() - selection_start
        row["selection_sec"] = round(selection_sec, 4)
        selected_reasons = dict(plan.selected)
        for broken_path in sorted(full_collection_errors):
            selected_reasons.setdefault(broken_path, "collection error")
        selected_args = sorted(
            selected_reasons,
            key=lambda nodeid: (collected_order.get(nodeid, len(collected_order)),
                                nodeid),
        )
        row["selected_count"] = len(selected_args)
        row["total_count"] = len(full_collected)
        row["selected_ratio"] = (
            round(len(selected_args) / len(full_collected), 4)
            if full_collected else 0.0
        )
        row["selected"] = selected_args
        row["selection_reasons"] = selected_reasons
        row["changed"] = {
            path: {
                kind: sorted(lines) for kind, lines in kinds.items()
            }
            for path, kinds in sorted(plan.changed.items())
        }
        row["func_changes"] = {
            path: sorted(names)
            for path, names in sorted(plan.func_changes.items())
        }
        row["module_files"] = sorted(plan.module_files)
        row["change_types"] = _change_type_map(
            plan, ripple_map, select_wt)
        row["escalation_reasons"] = _escalation_map(
            plan, ripple_map, select_wt)
        row["change_scope"] = _change_scope(
            plan, ripple_map, select_wt)
        row["escalated"] = dict(sorted(plan.escalated.items()))
        row["cosmetic"] = sorted(plan.cosmetic)
        row["config_changes"] = sorted(plan.config_changes)

        # 运行选中集合,漏选判定同时比较失败测试与收集错误。
        selected_result = _run_pytest(
            select_wt,
            nodeids=selected_args,
            pytest_args=pytest_args,
            pythonpath=pythonpath,
            python_executable=python_executable,
            env_extra=env_extra,
            result_path=os.path.join(work_root, "selected.json"),
            timeout=timeout,
        )
        if selected_result.get("timed_out"):
            row["status"] = "timeout"
            row["error"] = "selected pytest timed out"
            return row
        selected_failed = _selected_failures(
            selected_args, selected_result, full_failed)
        missed_failures = sorted(full_failed - selected_failed)
        missed_collections = sorted(
            full_collection_errors
            - set(selected_result.get("collection_errors", [])))
        missed = sorted(set(missed_failures) | set(missed_collections))
        full_elapsed = full_result.get("elapsed", 0.0)
        selected_elapsed = selected_result.get("elapsed", 0.0)
        # break_even_runs 是摊销 base record 成本所需重复运行次数;
        # amortized_ratio_5/10 把 record 成本按 5/10 次运行摊薄后与完整耗时比。
        end_to_end_elapsed = record_sec + selection_sec + selected_elapsed
        break_even_runs = None
        if full_elapsed > selected_elapsed:
            break_even_runs = math.ceil(
                record_sec / (full_elapsed - selected_elapsed))
        row.update({
            "full_sec": round(full_elapsed, 4),
            "selected_sec": round(selected_elapsed, 4),
            "end_to_end_sec": round(end_to_end_elapsed, 4),
            "runtime_ratio": (
                round(selected_elapsed / full_elapsed, 4)
                if full_elapsed else 0.0
            ),
            "end_to_end_ratio": (
                round(end_to_end_elapsed / full_elapsed, 4)
                if full_elapsed else 0.0
            ),
            "break_even_runs": break_even_runs,
            "amortized_ratio_5": (
                round((record_sec / 5 + selection_sec + selected_elapsed)
                      / full_elapsed, 4)
                if full_elapsed else 0.0
            ),
            "amortized_ratio_10": (
                round((record_sec / 10 + selection_sec + selected_elapsed)
                      / full_elapsed, 4)
                if full_elapsed else 0.0
            ),
            "full_returncode": full_result.get("returncode"),
            "selected_returncode": selected_result.get("returncode"),
            "full_count": len(full_collected),
            "failed_all": sorted(full_failed),
            "failed_selected": sorted(selected_failed),
            "collection_errors": sorted(full_collection_errors),
            "missed_failures": missed_failures,
            "missed_collection_errors": missed_collections,
            "missed": missed,
            "miss_reason": case.get("miss_reason"),
            "status": "missed_failures" if missed else "ok",
        })
        # 完整运行退出码异常(非 0/1/5)且没有失败/收集错误时标记
        # full_run_error,避免误报为通过。
        if (full_result.get("returncode") not in (0, 1, 5)
                and not full_failed and not full_collection_errors):
            row["status"] = "full_run_error"
        return row
    except subprocess.TimeoutExpired:
        row["status"] = "timeout"
        row["error"] = "git worktree operation timed out"
        return row
    except Exception as exc:  # noqa: BLE001
        row["error"] = f"{type(exc).__name__}: {exc}"
        return row
    finally:
        for path in reversed(added):
            remove_worktree(repo, path)
        shutil.rmtree(work_root, ignore_errors=True)


# 仅 ok/missed_failures 行进入成功率统计;error/timeout 等只计入
# by_status 和 error_cases。失败总数同时包含失败测试和收集错误。
def _summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ok_rows = [
        row for row in rows if row.get("status") in ("ok", "missed_failures")]
    def _full_failed_count(row: dict[str, Any]) -> int:
        return (
            len(row.get("failed_all", []))
            + len(row.get("collection_errors", [])))

    failed_cases = [row for row in ok_rows if row.get("missed")]
    rows_with_failures = [
        row for row in ok_rows if _full_failed_count(row) > 0]
    total_failed = sum(_full_failed_count(row) for row in ok_rows)
    missed_total = sum(len(row.get("missed", [])) for row in ok_rows)
    selected_ratios = [
        float(row["selected_ratio"]) for row in ok_rows
        if row.get("selected_ratio") is not None]
    runtime_ratios = [
        float(row["runtime_ratio"]) for row in ok_rows
        if row.get("runtime_ratio") is not None]
    end_to_end_ratios = [
        float(row["end_to_end_ratio"]) for row in ok_rows
        if row.get("end_to_end_ratio") is not None]
    amortized5 = [
        float(row["amortized_ratio_5"]) for row in ok_rows
        if row.get("amortized_ratio_5") is not None]
    amortized10 = [
        float(row["amortized_ratio_10"]) for row in ok_rows
        if row.get("amortized_ratio_10") is not None]
    break_even = [
        float(row["break_even_runs"]) for row in ok_rows
        if row.get("break_even_runs") is not None]
    summary: dict[str, Any] = {
        "cases": len(rows),
        "ok_cases": len(ok_rows),
        "error_cases": len(rows) - len(ok_rows),
        "failed_cases": len(rows_with_failures),
        "missed_failure_cases": len(failed_cases),
        "missed_failures": missed_total,
        "total_failed": total_failed,
        "failed_tests": total_failed,
        "false_omission_rate": (
            round(missed_total / total_failed, 4)
            if total_failed else None),
        "selected_ratio_p50": round(percentile(selected_ratios, 50), 4),
        "selected_ratio_p95": round(percentile(selected_ratios, 95), 4),
        "runtime_ratio_p50": round(percentile(runtime_ratios, 50), 4),
        "runtime_ratio_p95": round(percentile(runtime_ratios, 95), 4),
        "end_to_end_ratio_p50": round(
            percentile(end_to_end_ratios, 50), 4),
        "end_to_end_ratio_p95": round(
            percentile(end_to_end_ratios, 95), 4),
        "amortized_ratio_5_p50": round(percentile(amortized5, 50), 4),
        "amortized_ratio_10_p50": round(percentile(amortized10, 50), 4),
        "break_even_runs_p50": (
            round(percentile(break_even, 50), 4) if break_even else None),
        "missed_upper_95": (
            round(3.0 / total_failed, 4)
            if missed_total == 0 and total_failed else None),
        "by_category": {},
        "by_rule": {},
        "by_repo": {},
        "by_status": {},
        "by_change_type": {},
        "by_escalation_reason": {},
    }
    # 维度统计按每行涉及的每个 change_type/escalation_reason 各计一次,
    # 用于观察各类变更的选择比例与漏选情况。
    for row in ok_rows:
        for types in (row.get("change_types") or {}).values():
            for change_type in types:
                bucket = summary["by_change_type"].setdefault(change_type, {
                    "cases": 0,
                    "selected_ratios": [],
                    "missed_failures": 0,
                })
                bucket["cases"] += 1
                if row.get("selected_ratio") is not None:
                    bucket["selected_ratios"].append(
                        float(row["selected_ratio"]))
                bucket["missed_failures"] += len(row.get("missed", []))
        for reasons in (row.get("escalation_reasons") or {}).values():
            for reason in reasons:
                bucket = summary["by_escalation_reason"].setdefault(reason, {
                    "cases": 0,
                    "selected_ratios": [],
                    "missed_failures": 0,
                })
                bucket["cases"] += 1
                if row.get("selected_ratio") is not None:
                    bucket["selected_ratios"].append(
                        float(row["selected_ratio"]))
                bucket["missed_failures"] += len(row.get("missed", []))
    for key in ("by_change_type", "by_escalation_reason"):
        for bucket in summary[key].values():
            ratios = bucket.pop("selected_ratios")
            bucket["selected_ratio_p50"] = round(percentile(ratios, 50), 4)
    for row in rows:
        status = str(row.get("status", "error"))
        summary["by_status"][status] = summary["by_status"].get(status, 0) + 1
        category = str(row.get("category", "unknown"))
        bucket = summary["by_category"].setdefault(category, {
            "cases": 0,
            "missed_failures": 0,
            "missed_failure_cases": 0,
            "failed_cases": 0,
            "failed_tests": 0,
            "selected_ratios": [],
            "runtime_ratios": [],
            "end_to_end_ratios": [],
        })
        bucket["cases"] += 1
        if row.get("status") not in ("ok", "missed_failures"):
            continue
        bucket["missed_failures"] += len(row.get("missed", []))
        if row.get("missed"):
            bucket["missed_failure_cases"] += 1
        if _full_failed_count(row) > 0:
            bucket["failed_cases"] += 1
        bucket["failed_tests"] += _full_failed_count(row)
        if row.get("selected_ratio") is not None:
            bucket["selected_ratios"].append(float(row["selected_ratio"]))
        if row.get("runtime_ratio") is not None:
            bucket["runtime_ratios"].append(float(row["runtime_ratio"]))
        if row.get("end_to_end_ratio") is not None:
            bucket["end_to_end_ratios"].append(
                float(row["end_to_end_ratio"]))
    for bucket in summary["by_category"].values():
        selected = bucket.pop("selected_ratios")
        runtime = bucket.pop("runtime_ratios")
        end_to_end = bucket.pop("end_to_end_ratios")
        bucket["selected_ratio_p50"] = round(percentile(selected, 50), 4)
        bucket["runtime_ratio_p50"] = round(percentile(runtime, 50), 4)
        bucket["end_to_end_ratio_p50"] = round(
            percentile(end_to_end, 50), 4)
    for row in rows:
        rule = str(row.get("rule") or row.get("category") or "unknown")
        bucket = summary["by_rule"].setdefault(rule, {
            "cases": 0, "failed_cases": 0, "failed_tests": 0,
            "missed_failures": 0, "selected_ratios": [],
            "runtime_ratios": [],
        })
        bucket["cases"] += 1
        if row.get("status") not in ("ok", "missed_failures"):
            continue
        bucket["missed_failures"] += len(row.get("missed", []))
        failed = _full_failed_count(row)
        if failed:
            bucket["failed_cases"] += 1
        bucket["failed_tests"] += failed
        if row.get("selected_ratio") is not None:
            bucket["selected_ratios"].append(float(row["selected_ratio"]))
        if row.get("runtime_ratio") is not None:
            bucket["runtime_ratios"].append(float(row["runtime_ratio"]))
    for bucket in summary["by_rule"].values():
        selected = bucket.pop("selected_ratios")
        runtime = bucket.pop("runtime_ratios")
        bucket["selected_ratio_p50"] = round(percentile(selected, 50), 4)
        bucket["runtime_ratio_p50"] = round(percentile(runtime, 50), 4)
    for row in rows:
        repo_name = os.path.basename(
            str(row.get("repo") or "").rstrip("/")) or "unknown"
        bucket = summary["by_repo"].setdefault(repo_name, {
            "cases": 0, "failed_tests": 0, "missed_failures": 0,
            "selected_ratios": [], "runtime_ratios": [],
            "record_secs": [], "break_even_runs": [], "amortized5": [],
        })
        bucket["cases"] += 1
        if row.get("status") not in ("ok", "missed_failures"):
            continue
        bucket["failed_tests"] += _full_failed_count(row)
        bucket["missed_failures"] += len(row.get("missed", []))
        if row.get("selected_ratio") is not None:
            bucket["selected_ratios"].append(float(row["selected_ratio"]))
        if row.get("runtime_ratio") is not None:
            bucket["runtime_ratios"].append(float(row["runtime_ratio"]))
        if row.get("record_sec") is not None:
            bucket["record_secs"].append(float(row["record_sec"]))
        if row.get("break_even_runs") is not None:
            bucket["break_even_runs"].append(float(row["break_even_runs"]))
        if row.get("amortized_ratio_5") is not None:
            bucket["amortized5"].append(float(row["amortized_ratio_5"]))
    for bucket in summary["by_repo"].values():
        selected = bucket.pop("selected_ratios")
        runtime = bucket.pop("runtime_ratios")
        record = bucket.pop("record_secs")
        break_even_values = bucket.pop("break_even_runs")
        amort5 = bucket.pop("amortized5")
        bucket["selected_ratio_p50"] = round(percentile(selected, 50), 4)
        bucket["runtime_ratio_p50"] = round(percentile(runtime, 50), 4)
        bucket["record_sec_p50"] = round(percentile(record, 50), 4)
        bucket["break_even_runs_p50"] = (
            round(percentile(break_even_values, 50), 4)
            if break_even_values else None)
        bucket["amortized_ratio_5_p50"] = round(percentile(amort5, 50), 4)
    return summary


def _format_omission_rate(summary: dict[str, Any]) -> Any:
    rate = summary["false_omission_rate"]
    return "n/a (0 failing tests)" if rate is None else rate


def _format_optional(value: Any) -> Any:
    return "n/a" if value is None else value


def _render_report(summary: dict[str, Any]) -> str:
    lines = [
        "# Selection benchmark summary",
        "",
        f"- cases: {summary['cases']}",
        f"- ok cases: {summary['ok_cases']}",
        f"- error cases: {summary['error_cases']}",
        f"- cases with full-suite failures: {summary['failed_cases']}",
        f"- failed tests (full suite): {summary['total_failed']}",
        f"- missed failure cases: {summary['missed_failure_cases']}",
        f"- missed failures: {summary['missed_failures']}",
        f"- false omission rate: {_format_omission_rate(summary)}",
        f"- selected ratio p50/p95: {summary['selected_ratio_p50']} / "
        f"{summary['selected_ratio_p95']}",
        f"- runtime ratio p50/p95: {summary['runtime_ratio_p50']} / "
        f"{summary['runtime_ratio_p95']}",
        f"- end-to-end ratio p50/p95: "
        f"{summary['end_to_end_ratio_p50']} / "
        f"{summary['end_to_end_ratio_p95']}",
        f"- amortized ratio after 5/10 runs: "
        f"{summary['amortized_ratio_5_p50']} / "
        f"{summary['amortized_ratio_10_p50']}",
        f"- break-even runs p50: "
        f"{_format_optional(summary['break_even_runs_p50'])}",
        f"- 0-miss 95% upper bound (Rule of Three, per failed test): "
        f"{_format_optional(summary['missed_upper_95'])}",
        "",
        "## By category",
        "",
        "| category | cases | failed cases | failed tests | missed failures | "
        "selected p50 | runtime p50 | end-to-end p50 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for category, bucket in sorted(summary["by_category"].items()):
        lines.append(
            f"| {category} | {bucket['cases']} | "
            f"{bucket['failed_cases']} | {bucket['failed_tests']} | "
            f"{bucket['missed_failures']} | "
            f"{bucket['selected_ratio_p50']} | "
            f"{bucket['runtime_ratio_p50']} | "
            f"{bucket['end_to_end_ratio_p50']} |")
    lines.extend([
        "",
        "## By rule",
        "",
        "| rule | cases | failed cases | failed tests | missed failures | "
        "selected p50 | runtime p50 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ])
    for rule, bucket in sorted(summary["by_rule"].items()):
        lines.append(
            f"| {rule} | {bucket['cases']} | "
            f"{bucket['failed_cases']} | {bucket['failed_tests']} | "
            f"{bucket['missed_failures']} | "
            f"{bucket['selected_ratio_p50']} | "
            f"{bucket['runtime_ratio_p50']} |")
    lines.extend([
        "",
        "## By repo",
        "",
        "| repo | cases | failed tests | missed failures | selected p50 | "
        "runtime p50 | record sec p50 | break-even runs p50 | N=5 p50 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ])
    for repo_name, bucket in sorted(summary["by_repo"].items()):
        lines.append(
            f"| {repo_name} | {bucket['cases']} | "
            f"{bucket['failed_tests']} | {bucket['missed_failures']} | "
            f"{bucket['selected_ratio_p50']} | "
            f"{bucket['runtime_ratio_p50']} | "
            f"{bucket['record_sec_p50']} | "
            f"{_format_optional(bucket['break_even_runs_p50'])} | "
            f"{bucket['amortized_ratio_5_p50']} |")
    for title, key in (
            ("By change type", "by_change_type"),
            ("By escalation reason", "by_escalation_reason")):
        lines.extend([
            "",
            f"## {title}",
            "",
            "| key | cases | missed failures | selected p50 |",
            "|---|---:|---:|---:|",
        ])
        for name, bucket in sorted(summary[key].items()):
            lines.append(
                f"| {name} | {bucket['cases']} | "
                f"{bucket['missed_failures']} | "
                f"{bucket['selected_ratio_p50']} |")
    lines.extend([
        "",
        "## By status",
        "",
        "| status | count |",
        "|---|---:|",
    ])
    for status, count in sorted(summary["by_status"].items()):
        lines.append(f"| {status} | {count} |")
    lines.append("")
    return "\n".join(lines)


# 并发执行 manifest 用例并通过共享锁逐行追加结果;resume 时跳过输出中
# 已完成的 case_id,非 resume 模式会清空已有输出。
def run_manifest(
    manifest_path: str,
    out_path: str,
    *,
    jobs: int = 4,
    resume: bool = False,
    timeout: float = 600.0,
    trust_dynamic: bool | None = None,
) -> list[dict[str, Any]]:
    cases = load_manifest(manifest_path)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    done = load_done(out_path) if resume else set()
    if not resume and os.path.exists(out_path):
        os.remove(out_path)
    pending = [
        case for case in cases if str(case["case_id"]) not in done]
    write_lock = threading.Lock()
    results: list[dict[str, Any]] = []

    # 单个 case 异常也落一条 status=error 行,保证并发评测不因个别仓库/ref 失败中断。
    def _execute(case: dict[str, Any]) -> dict[str, Any]:
        try:
            repo = str(case["repo"])
            if not os.path.isdir(repo):
                raise ValueError(f"repo does not exist: {repo}")
            base_sha = resolve_commit(repo, str(case["base"]))
            head_sha = resolve_commit(repo, str(case["head"]))
            row = _case_row(
                {**case, "timeout": case.get("timeout", timeout)},
                base_sha=base_sha,
                head_sha=head_sha,
                repo=repo,
                trust_dynamic=trust_dynamic,
            )
        except Exception as exc:  # noqa: BLE001
            row = {
                "case_id": case["case_id"],
                "repo": case.get("repo"),
                "base": case.get("base"),
                "head": case.get("head"),
                "category": case.get("category", "unknown"),
                "origin": case.get("origin", "real"),
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
            }
        append_row(out_path, row, write_lock)
        return row

    if pending:
        with ThreadPoolExecutor(max_workers=max(1, int(jobs))) as pool:
            futures = [pool.submit(_execute, case) for case in pending]
            for future in as_completed(futures):
                results.append(future.result())

    if resume and os.path.isfile(out_path):
        with open(out_path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--report", help="optional markdown summary path")
    parser.add_argument("--summary-json", help="optional JSON summary path")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=600.0)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument(
        "--trust-dynamic", action="store_true", default=None,
        help="override manifest trust_dynamic: disable dynamic file widening")
    args = parser.parse_args(argv)

    rows = run_manifest(
        args.manifest,
        args.out,
        jobs=args.jobs,
        resume=args.resume,
        timeout=args.timeout,
        trust_dynamic=args.trust_dynamic,
    )
    summary = _summarize(rows)
    if args.report:
        with open(args.report, "w", encoding="utf-8") as handle:
            handle.write(_render_report(summary))
    if args.summary_json:
        with open(args.summary_json, "w", encoding="utf-8") as handle:
            json.dump(summary, handle, indent=1, ensure_ascii=False)
            handle.write("\n")
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0 if summary["error_cases"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
