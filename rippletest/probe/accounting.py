import ast
from collections.abc import Iterable
from dataclasses import dataclass

from rippletest.core import astmap
from rippletest.paths import normalize_relpath


@dataclass(frozen=True)
class ScopedStatement:
    path: str
    qualname: str
    span_start: int
    span_end: int
    diff_lines: tuple[int, ...]
    covering_tests: tuple[str, ...]
    enclosing_func_tested: bool


@dataclass(frozen=True)
class UnprobedChange:
    path: str
    lines: tuple[int, ...]
    reason: str


@dataclass(frozen=True)
class DiffAccounting:
    executed: tuple[ScopedStatement, ...]
    unexecuted_branch_in_tested_func: tuple[ScopedStatement, ...]
    unexecuted_function: tuple[ScopedStatement, ...]
    unprobed_changes: tuple[UnprobedChange, ...]


# 把变更文件归为 source/test_file/non_python/outside_source_root:
# 已收集测试文件或命名/目录符合测试规则的文件归为 test_file,
# 不在 source_rel 下的文件归为 outside_source_root,供 probe 区分覆盖范围。
def classify_file_role(
    relpath: str,
    source_rel: str,
    collected_test_files: set[str],
) -> str:
    rel = normalize_relpath(relpath)
    if not rel.endswith(".py"):
        return "non_python"
    if rel in collected_test_files:
        return "test_file"
    parts = rel.split("/")
    base = parts[-1]
    if (base == "conftest.py" or base.startswith("test_")
            or base.endswith("_test.py")):
        return "test_file"
    if parts and (parts[0] in ("tests", "test") or "tests" in parts[:-1]):
        return "test_file"
    source = normalize_relpath(source_rel).rstrip("/")
    if (source not in ("", ".")
            and not (rel == source or rel.startswith(source + "/"))):
        return "outside_source_root"
    return "source"


def _add_unprobed(
    grouped: dict[tuple[str, str], set[int]],
    path: str,
    lines: Iterable[int],
    reason: str,
) -> None:
    lines = set(lines)
    if lines:
        grouped.setdefault((path, reason), set()).update(lines)


def classify_new_side_changes(
    changed: dict[str, set[int]],
    sources: dict[str, str],
    line_hits: dict[str, dict[str, Iterable[int]]],
    outside_lines: dict[str, Iterable[int]],
    collected_test_files: set[str],
    source_rel: str = ".",
) -> DiffAccounting:
    changed_paths = set(changed)
    outside = {
        rel: set(lines)
        for rel, lines in outside_lines.items()
        if rel in changed_paths
    }
    file_line_tests: dict[str, dict[int, set[str]]] = {}
    for nodeid, files in line_hits.items():
        for rel, lines in files.items():
            if rel not in changed_paths:
                continue
            bucket = file_line_tests.setdefault(rel, {})
            for lineno in lines:
                bucket.setdefault(lineno, set()).add(nodeid)

    executed: list[ScopedStatement] = []
    branch_unexecuted: list[ScopedStatement] = []
    func_unexecuted: list[ScopedStatement] = []
    unprobed_grouped: dict[tuple[str, str], set[int]] = {}

    # 以新侧 diff 行号为坐标,把每个变更文件按语句 span 与行命中测试关联:
    # 有测试命中的 span 记 executed;无行命中但同函数被其他行测到记
    # branch_unexecuted;函数从未被测试覆盖记 func_unexecuted;无法归因记 unprobed。
    for path, diff_lines in sorted(changed.items()):
        role = classify_file_role(path, source_rel, collected_test_files)
        if role in ("non_python", "test_file", "outside_source_root"):
            _add_unprobed(unprobed_grouped, path, diff_lines, role)
            continue
        source = sources.get(path)
        if source is None:
            _add_unprobed(
                unprobed_grouped, path, diff_lines, "module_or_class_level")
            continue
        try:
            tree = ast.parse(source)
            spans = astmap.body_stmt_spans(source, tree=tree)
            body_qualnames_by_line = astmap.body_qualnames_by_line(
                source, tree=tree)
            qualnames_by_line = astmap.qualnames_by_line(source, tree=tree)
        except (SyntaxError, ValueError):
            _add_unprobed(
                unprobed_grouped, path, diff_lines, "module_or_class_level")
            continue

        line_tests = file_line_tests.get(path, {})
        qualname_tests: dict[str, set[str]] = {}
        for lineno, tests in line_tests.items():
            qualname = body_qualnames_by_line.get(lineno)
            if qualname:
                qualname_tests.setdefault(qualname, set()).update(tests)

        covered_lines: set[int] = set()
        seen_spans: set[tuple[int, int, str]] = set()
        for start, end, qualname in sorted(spans.values()):
            key = (start, end, qualname)
            if key in seen_spans:
                continue
            seen_spans.add(key)
            span_lines = set(range(start, end + 1))
            hit_diff = sorted(diff_lines & span_lines)
            if not hit_diff:
                continue
            covered_lines.update(hit_diff)
            covering: set[str] = set()
            for lineno in span_lines:
                covering |= line_tests.get(lineno, set())
            if covering:
                executed.append(ScopedStatement(
                    path=path,
                    qualname=qualname,
                    span_start=start,
                    span_end=end,
                    diff_lines=tuple(hit_diff),
                    covering_tests=tuple(sorted(covering)),
                    enclosing_func_tested=bool(
                        qualname_tests.get(qualname)),
                ))
                continue
            # 只由 import 阶段执行到的变更行不算测试覆盖,单独记为 import_time_only。
            if outside.get(path, set()) & span_lines:
                _add_unprobed(
                    unprobed_grouped, path, hit_diff, "import_time_only")
                continue
            function_tests = qualname_tests.get(qualname, set())
            statement = ScopedStatement(
                path=path,
                qualname=qualname,
                span_start=start,
                span_end=end,
                diff_lines=tuple(hit_diff),
                covering_tests=tuple(sorted(function_tests)),
                enclosing_func_tested=bool(function_tests),
            )
            if function_tests:
                branch_unexecuted.append(statement)
            else:
                func_unexecuted.append(statement)

        # 未被 span 覆盖的 diff 行按 AST 归属分类:函数体内无独立 span 的 header、
        # 装饰器/签名行、模块/类级行分别说明原因,便于报告定位。
        for lineno in sorted(diff_lines - covered_lines):
            if lineno in body_qualnames_by_line:
                reason = "structural_header"
            elif lineno in qualnames_by_line:
                reason = "decorator_or_signature"
            else:
                reason = "module_or_class_level"
            _add_unprobed(unprobed_grouped, path, [lineno], reason)

    executed.sort(key=lambda s: (s.path, s.span_start))
    branch_unexecuted.sort(key=lambda s: (s.path, s.span_start))
    func_unexecuted.sort(key=lambda s: (s.path, s.span_start))
    unprobed = tuple(
        UnprobedChange(path=path, lines=tuple(sorted(lines)), reason=reason)
        for (path, reason), lines in sorted(unprobed_grouped.items())
    )
    return DiffAccounting(
        executed=tuple(executed),
        unexecuted_branch_in_tested_func=tuple(branch_unexecuted),
        unexecuted_function=tuple(func_unexecuted),
        unprobed_changes=unprobed,
    )
