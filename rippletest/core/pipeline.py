import json
import os
import subprocess
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal

from rippletest.core import (
    collection,
    provenance,
    pytestcfg,
    resolve,
    selection_api,
)
from rippletest.paths import is_excluded_from_untracked_scan
from rippletest.runtime import pytest_args
from rippletest.runtime.pytest_select_plugin import selected_file_args
from rippletest.runtime.sandbox_process import run_process, run_process_streaming

DEFAULT_RUN_TIMEOUT_SEC = 3600.0
EmptyRunAction = Literal["skip", "all", "fail"]


def normalize_empty_run_action(on_empty: str) -> EmptyRunAction:
    if on_empty == "fail":
        return "fail"
    if on_empty == "all":
        return "all"
    return "skip"


@dataclass(frozen=True)
class RunRequest:
    path: str | None = None
    since: str | None = None
    all_changes: bool = False
    trust_dynamic: bool = False
    on_empty: str = "skip"
    list_only: bool = False
    timeout: float = DEFAULT_RUN_TIMEOUT_SEC


@dataclass(frozen=True)
class RunPlanOutcome:
    ref: str
    plan: selection_api.SelectionPlan | None = None
    all_nodeids: frozenset[str] = frozenset()
    broken: frozenset[str] = frozenset()
    selected: dict[str, str] | None = None
    durations: dict[str, float] | None = None
    error: str | None = None


# 列出未被排除规则过滤的未跟踪 Python 文件；git 不可用或命令失败时返回空集合。
def _untracked_python_files(root: str) -> set[str]:
    try:
        proc = run_process(
            ["git", "-C", root, "ls-files", "--others",
             "--exclude-standard", "-z"],
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    if proc.returncode != 0:
        return set()
    found: set[str] = set()
    for raw in proc.stdout.split("\0"):
        rel = raw.strip().replace(os.sep, "/")
        if not rel or is_excluded_from_untracked_scan(rel):
            continue
        if rel.endswith(".py"):
            found.add(rel)
    return found


def collect_incrementally(
    root: str,
    ripple_map: dict,
    ref: str,
    prepared: selection_api.PreparedChanges | None = None,
    *,
    sandbox: Any = None,
) -> tuple[set[str], set[str]] | None:
    """Skip full-repo pytest --collect-only when map_tests is clean and fresh.

    Returns ``None`` to fall back to full collection whenever any conftest,
    pytest config, config/class/dynamic/import-time dependency changed, or
    collection-affecting source state is possible.
    """
    if ripple_map.get("partial"):
        return None
    map_tests = ripple_map.get("tests") or {}
    if not map_tests or ripple_map.get("dirty"):
        return None
    recorded_ref = ripple_map.get("ref")
    if not recorded_ref:
        return None
    if prepared is None:
        prepared = selection_api.prepare_changes(root, ripple_map, ref)
    if prepared.resolved_sha != recorded_ref:
        return None
    untracked = _untracked_python_files(root)
    touched = set(prepared.changed_paths) | untracked
    outside_reads = set(ripple_map.get("outside_reads") or ())
    for path in touched:
        if (pytestcfg.is_config_file(path)
                or os.path.basename(path) == "conftest.py"
                or path in outside_reads):
            return None
        if (path.endswith(".py") and not os.path.isfile(
                os.path.join(root, path))
                and not resolve.is_test_file(path)):
            return None
        if (path.endswith(".py") and path in untracked
                and not resolve.is_test_file(path)):
            return None
    # 类结构变更可能改变测试收集/参数化结果,不能只重收集脏测试文件,
    # 保守回退全量 pytest --collect-only。
    if prepared.class_changes:
        return None
    if prepared.run_all is not None:
        return None
    # 动态反射文件若发生函数级变更,测试集合可能随内容变化,同样回退全量收集。
    dynamic_files = ripple_map.get("dynamic") or {}
    for path in prepared.func_changes:
        if path in dynamic_files:
            return None
    if any(not resolve.is_test_file(p) for p in prepared.module_files):
        return None
    if not touched:
        return set(map_tests), set()

    # 增量收集只重收集被改动的测试文件以及读取了已改非 Python 数据的测试
    # 文件;其他已记录测试文件若仍存在直接复用 nodeid,删除的文件被丢弃。
    recorded_test_files = {
        nodeid.split("::", 1)[0] for nodeid in map_tests
    }
    reads = ripple_map.get("reads") or {}
    data_touched = {p for p in touched if not p.endswith(".py")}
    data_reader_files = {
        nodeid.split("::", 1)[0]
        for nodeid, deps in reads.items()
        if deps & data_touched
    }
    dirty_test_files = sorted(
        path for path in (touched | data_reader_files)
        if (path in recorded_test_files or resolve.is_test_file(path))
        and os.path.isfile(os.path.join(root, path))
    )
    dirty_set = set(dirty_test_files)
    existing_files = {
        path for path in recorded_test_files - dirty_set
        if os.path.isfile(os.path.join(root, path))
    }
    kept_nodeids = {
        nodeid for nodeid in map_tests
        if nodeid.split("::", 1)[0] in existing_files
    }
    if not dirty_test_files:
        return kept_nodeids, set()
    fresh_nodeids, broken = collection.collect_files(
        dirty_test_files, cwd=root, sandbox=sandbox)
    return kept_nodeids | fresh_nodeids, broken


_collect_incrementally = collect_incrementally


def plan_run(
    root: str,
    ripple_map: dict,
    request: RunRequest,
) -> RunPlanOutcome:
    ref = provenance.resolve_diff_ref(ripple_map, request.since)
    try:
        prepared = selection_api.prepare_changes(
            root,
            ripple_map,
            ref,
            all_changes=request.all_changes,
            trust_dynamic=request.trust_dynamic,
        )
        # 指定 path 时不能复用整仓 map 的 nodeid,直接走限定路径收集。
        collected = (
            _collect_incrementally(
                root, ripple_map, ref, prepared=prepared)
            if request.path is None else None
        )
        if collected is not None:
            all_nodeids, broken = collected
        else:
            all_nodeids, broken = selection_api.collect_suite(request.path, cwd=root)
        plan = selection_api.build_selection_plan(
            root,
            ripple_map,
            ref,
            all_nodeids,
            all_changes=request.all_changes,
            trust_dynamic=request.trust_dynamic,
            prepared_changes=prepared,
        )
    except (RuntimeError, OSError, ValueError,
            subprocess.TimeoutExpired) as error:
        return RunPlanOutcome(ref=ref, error=str(error))
    selected = dict(plan.selected)
    for path in sorted(broken):
        selected[path] = "collection error"
    return RunPlanOutcome(
        ref=ref,
        plan=plan,
        all_nodeids=frozenset(all_nodeids),
        broken=frozenset(broken),
        selected=selected,
        durations=dict(ripple_map.get("durations", {})),
    )


# 没有选中测试时按 on_empty 决定跳过(still None)或跑全部;list_only 只返回
# 计划不启动 pytest;有选中时注入 select 插件并传递选中文件参数。
def build_pytest_command(
    request: RunRequest,
    selected: dict[str, str],
) -> list[str] | None:
    if request.list_only:
        return None
    if not selected:
        if request.on_empty != "all":
            return None
        arguments = [request.path] if request.path else []
        return pytest_args.pytest_command(arguments)
    return pytest_args.pytest_command([
        "-p", "rippletest.runtime.pytest_select_plugin",
        *selected_file_args(selected)])


def _tool_parent_dir() -> str:
    return os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@contextmanager
def selected_pytest_env(
    root: str,
    source_rel: str = ".",
    selected: Iterable[str] | None = None,
) -> Iterator[dict[str, str]]:
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    paths: list[str] = []
    root_real = os.path.realpath(root)
    source_path = os.path.realpath(os.path.join(root_real, source_rel or "."))
    if os.path.isdir(source_path):
        paths.append(source_path)
    # 通过临时 JSON 文件传递选中 nodeids 避免命令行长度/转义问题;
    # PYTHONPATH 前置工作树 source 目录与工具包父目录,确保导入沙箱副本并找到插件。
    selection_path: str | None = None
    if selected is not None:
        values = sorted(str(entry) for entry in selected)
        fd, selection_path = tempfile.mkstemp(
            prefix="ripple-selected-", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(values, handle, ensure_ascii=False)
        env["RIPPLE_SELECTED_NODEIDS_FILE"] = selection_path
        paths.append(_tool_parent_dir())
    existing = env.get("PYTHONPATH", "")
    if existing:
        paths.append(existing)
    if paths:
        env["PYTHONPATH"] = os.pathsep.join(paths)
    try:
        yield env
    finally:
        if selection_path:
            try:
                os.remove(selection_path)
            except OSError:
                pass


def execute_pytest_command(
    command: list[str],
    *,
    cwd: str | None = None,
    timeout: float = DEFAULT_RUN_TIMEOUT_SEC,
    env: Mapping[str, str] | None = None,
) -> int:
    return run_process_streaming(
        command,
        cwd=cwd,
        env=dict(env) if env is not None else dict(
            os.environ, PYTHONDONTWRITEBYTECODE="1"),
        timeout=timeout,
    )
