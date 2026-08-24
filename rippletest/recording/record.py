import ast
import os
import sys
import tempfile
import threading
from dataclasses import dataclass

import pytest

from rippletest.core import astmap, dynscan, resolve, selection_api, store
from rippletest.core.map_codec import MapExtras
from rippletest.io import read_python_source
from rippletest.recording.plugin import RecordPlugin
from rippletest.runtime import pytest_args

# pytest.main、cwd、sys.path 和 PYTHONPATH 都是进程全局状态,
# 并发调用 record_map 会互相破坏;这里串行化,若需并行需改用子进程。
_RECORD_LOCK = threading.Lock()


@dataclass(frozen=True)
class RecordOutcome:
    exit_code: int
    map_path: str | None = None
    tests_count: int = 0
    read_deps_count: int = 0
    dynamic_files_count: int = 0
    workers: int = 0
    error: str | None = None


def _parsed_source(
    root: str,
    rel_path: str,
    cache: dict[str, tuple[str, ast.AST] | None],
) -> tuple[str, ast.AST] | None:
    if rel_path in cache:
        return cache[rel_path]
    try:
        source = read_python_source(os.path.join(root, rel_path))
        cache[rel_path] = (source, ast.parse(source))
    except (SyntaxError, OSError, ValueError):
        cache[rel_path] = None
    return cache[rel_path]


# 把各测试命中的行号映射为所在函数 qualname;无法解析的文件返回空映射,
# 未归属到函数的行丢弃,同时返回文件行映射供动态扫描与后续分析复用。
def lines_to_qualnames(
    root: str,
    line_map: dict[str, dict[str, set[int]]],
    source_cache: dict[str, tuple[str, ast.AST] | None] | None = None,
) -> tuple[dict[str, dict[str, set[str]]], dict[str, dict[int, str]]]:
    file_maps: dict[str, dict[int, str]] = {}
    qualified: dict[str, dict[str, set[str]]] = {}
    cache = source_cache if source_cache is not None else {}

    def mapping_for(rel_path: str) -> dict[int, str]:
        if rel_path not in file_maps:
            parsed = _parsed_source(root, rel_path, cache)
            if parsed is None:
                file_maps[rel_path] = {}
            else:
                source, tree = parsed
                file_maps[rel_path] = astmap.qualnames_by_line(
                    source, tree=tree)
        return file_maps[rel_path]

    for nodeid, per_file in line_map.items():
        entries: dict[str, set[str]] = {}
        for rel_path, lines in per_file.items():
            mapping = mapping_for(rel_path)
            entries[rel_path] = {
                mapping[line] for line in lines if line in mapping}
        qualified[nodeid] = entries
    return qualified, file_maps


# 收集/导入阶段读取的行按模块体 qualname 归属(而非函数),解析失败的文件跳过。
def import_time_qualnames(
    root: str,
    outside: dict[str, set[int]],
    source_cache: dict[str, tuple[str, ast.AST] | None] | None = None,
) -> dict[str, set[str]]:
    imported: dict[str, set[str]] = {}
    cache = source_cache if source_cache is not None else {}
    for rel_path, lines in outside.items():
        parsed = _parsed_source(root, rel_path, cache)
        if parsed is None:
            continue
        source, tree = parsed
        try:
            body_map = astmap.body_qualnames_by_line(source, tree=tree)
        except (SyntaxError, ValueError):
            continue
        names = {body_map[line] for line in lines if line in body_map}
        if names:
            imported[rel_path] = names
    return imported


# 扫描函数映射覆盖文件中的反射/动态调用标记,供选择阶段对相关变更做保守升级。
def scan_dynamic(
    root: str,
    funcmaps: dict[str, dict[int, str]],
    source_cache: dict[str, tuple[str, ast.AST] | None] | None = None,
) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    cache = source_cache if source_cache is not None else {}
    for rel_path in funcmaps:
        parsed = _parsed_source(root, rel_path, cache)
        if parsed is None:
            continue
        source, tree = parsed
        markers = dynscan.find_markers(source, tree=tree)
        if markers:
            found[rel_path] = markers
    return found


def record_map(
    root: str,
    *,
    path: str | None = None,
    source: str | None = None,
    allow_xdist: bool = True,
    allow_failing_tests: bool = False,
) -> RecordOutcome:
    try:
        source_rel = selection_api.normalize_source_rel(root, source or ".")
    except ValueError as error:
        return RecordOutcome(exit_code=2, error=str(error))
    ref = resolve.git_head_sha(root)
    if ref is None:
        return RecordOutcome(
            exit_code=2,
            error="not a git repository with a HEAD commit; "
                  "run from the repository root",
        )
    source_abs = (
        source
        if source and os.path.isabs(source)
        else os.path.join(root, source or ".")
    )
    os.makedirs(store.ripple_dir(root), exist_ok=True)
    # 修改 cwd/PYTHONPATH/sys.path 前保存旧值,finally 中恢复,
    # 任何路径都不能把进程级状态遗留到后续调用。
    with _RECORD_LOCK:
        previous_cwd = os.getcwd()
        source_real = os.path.realpath(source_abs)
        previous_pythonpath = os.environ.get("PYTHONPATH")
        source_added = (
            os.path.isdir(source_real)
            and source_real not in [os.path.realpath(p) for p in sys.path if p]
        )
        try:
            os.chdir(root)
            if os.path.isdir(source_real):
                if source_added:
                    sys.path.insert(0, source_real)
                entries = [source_real]
                if previous_pythonpath:
                    entries.append(previous_pythonpath)
                os.environ["PYTHONPATH"] = os.pathsep.join(entries)
            with tempfile.TemporaryDirectory(prefix="ripple-cov-") as coverage_dir:
                data_file = os.path.join(coverage_dir, "coverage")
                recorder = RecordPlugin(root, data_file, source_abs)
                arguments = [path] if path else []
                arguments.append("-q")
                exit_code = pytest.main(
                    [
                        *arguments,
                        *pytest_args.isolation_flags(
                            allow_xdist=allow_xdist, disable_cov=True),
                    ],
                    plugins=[recorder],
                )
        finally:
            os.chdir(previous_cwd)
            if source_added:
                try:
                    sys.path.remove(source_real)
                except ValueError:
                    pass
            if previous_pythonpath is None:
                os.environ.pop("PYTHONPATH", None)
            else:
                os.environ["PYTHONPATH"] = previous_pythonpath
    # pytest 退出码 1 表示存在失败用例:默认保留旧 map,避免把不完整覆盖
    # 写成可信基线;只有显式 --allow-failing-tests 才记录 partial map。
    if exit_code == 1 and not allow_failing_tests:
        return RecordOutcome(
            exit_code=1,
            error=(
                "pytest reported test failures (exit code 1); keeping existing "
                "map unchanged. Re-run with --allow-failing-tests to record "
                "a partial map explicitly."
            ),
        )
    if exit_code not in (0, 1):
        return RecordOutcome(
            exit_code=int(exit_code),
            error=(
                f"pytest exited {exit_code}; keeping existing map unchanged."
            ),
        )
    source_cache: dict[str, tuple[str, ast.AST] | None] = {}
    qualified, funcmaps = lines_to_qualnames(
        root, recorder.result, source_cache=source_cache)
    dynamic = scan_dynamic(root, funcmaps, source_cache=source_cache)
    import_time = import_time_qualnames(
        root, recorder.outside, source_cache=source_cache)
    # 存在失败用例或只录制子路径时 map 不是完整基线,标记 partial 后
    # incremental collection 不能假设 map 覆盖全套测试。
    partial = exit_code == 1 or bool(
        path and os.path.realpath(os.path.join(root, path))
        != os.path.realpath(root))
    try:
        extras = MapExtras(
            reads=recorder.reads,
            funcmaps=funcmaps,
            dynamic=dynamic,
            durations=recorder.durations,
            import_time=import_time,
            source=source_rel,
            outside_reads=recorder.outside_reads,
            partial=partial,
        )
        destination = store.save_map(
            root, qualified, ref=ref, extras=extras)
    except (OSError, RuntimeError, ValueError) as error:
        return RecordOutcome(
            exit_code=2, error=f"could not save map: {error}")
    read_count = sum(len(entries) for entries in recorder.reads.values())
    return RecordOutcome(
        exit_code=int(exit_code),
        map_path=destination,
        tests_count=len(qualified),
        read_deps_count=read_count,
        dynamic_files_count=len(dynamic),
        workers=recorder.workers,
    )
