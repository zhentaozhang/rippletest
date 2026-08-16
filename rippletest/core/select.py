from collections.abc import Iterable


class _ReasonBook:
    def __init__(self) -> None:
        self._reasons: dict[str, str] = {}

    def remember(self, nodeid: str, reason: str) -> None:
        if nodeid not in self._reasons:
            self._reasons[nodeid] = reason

    def as_dict(self) -> dict[str, str]:
        return dict(self._reasons)


class _InvertedMap:
    """Inverted index over map_tests for O(|hits|) selection lookups."""

    def __init__(
        self,
        map_tests: dict[str, dict[str, set[str]]],
        *,
        need_files: bool = False,
        need_functions: bool = False,
        need_classes: bool = False,
        need_test_files: bool = False,
    ) -> None:
        self.by_file: dict[str, set[str]] = {}
        self.by_file_func: dict[str, dict[str, set[str]]] = {}
        self.by_file_class: dict[str, dict[str, set[str]]] = {}
        self.by_test_file: dict[str, list[str]] = {}
        # 只构建调用方需要的维度和索引,避免大仓库为每个测试展开全部关系。
        if not (need_files or need_functions or need_classes
                or need_test_files):
            return
        for nodeid, execution in map_tests.items():
            if need_test_files:
                owner = _testnode_file(nodeid)
                self.by_test_file.setdefault(owner, []).append(nodeid)
            for path, functions in execution.items():
                if need_files:
                    self.by_file.setdefault(path, set()).add(nodeid)
                if not functions or not (need_functions or need_classes):
                    continue
                func_idx = (
                    self.by_file_func.setdefault(path, {})
                    if need_functions else None)
                cls_idx = (
                    self.by_file_class.setdefault(path, {})
                    if need_classes else None)
                for qualname in functions:
                    if func_idx is not None:
                        func_idx.setdefault(qualname, set()).add(nodeid)
                    if cls_idx is not None and "." in qualname:
                        cls_idx.setdefault(qualname.split(".", 1)[0], set()).add(
                            nodeid)


def _testnode_file(nodeid: str) -> str:
    return nodeid.split("::", 1)[0]


# 按 (文件, 函数 qualname) 匹配覆盖测试，同一测试命中多个变更函数时合并 reason。
def _record_function_hits(
    book: _ReasonBook,
    index: _InvertedMap,
    func_changes: dict[str, set[str]],
) -> None:
    for path, changes in func_changes.items():
        func_idx = index.by_file_func.get(path)
        if not func_idx:
            continue
        hits: dict[str, set[str]] = {}
        for qualname in changes:
            for nodeid in func_idx.get(qualname, ()):
                hits.setdefault(nodeid, set()).add(qualname)
        for nodeid, matched in hits.items():
            names = ", ".join(sorted(matched))
            book.remember(nodeid, f"{path}: {names}")


# 类级变更先按 map_tests 的类映射命中测试；再根据符号导入关系，为导入变更
# 类所在模块符号的测试文件补充类级原因。
def _record_class_hits(
    book: _ReasonBook,
    index: _InvertedMap,
    class_changes: dict[str, set[str]] | None,
    class_importers: dict[str, set[str]] | None,
) -> None:
    if not class_changes:
        return
    for path, classes in class_changes.items():
        cls_idx = index.by_file_class.get(path)
        if cls_idx:
            hits: dict[str, set[str]] = {}
            for cls_name in classes:
                for nodeid in cls_idx.get(cls_name, ()):
                    hits.setdefault(nodeid, set()).add(cls_name)
            for nodeid, matched in hits.items():
                names = ", ".join(sorted(matched))
                book.remember(nodeid, f"{path}: class {names}")
    if not class_importers:
        return
    for owner, paths in class_importers.items():
        nodeids = index.by_test_file.get(owner)
        if not nodeids:
            continue
        for path in paths:
            if path not in class_changes:
                continue
            names = ", ".join(sorted(class_changes[path]))
            for nodeid in nodeids:
                book.remember(
                    nodeid, f"imports {path}: class {names}")


# 模块级变更先命中 map_tests 中直接关联该文件的测试；再沿导入可达关系
# (tests_reaching_modules) 为导入该变更模块的测试文件补充原因。
def _record_module_hits(
    book: _ReasonBook,
    index: _InvertedMap,
    module_files: set[str],
    importers: dict[str, set[str]] | None,
) -> None:
    for path in module_files:
        for nodeid in index.by_file.get(path, ()):
            book.remember(nodeid, f"module-level change in {path}")
    if not importers:
        return
    for owner, imported_paths in importers.items():
        matched_paths = imported_paths & module_files
        if not matched_paths:
            continue
        nodeids = index.by_test_file.get(owner)
        if not nodeids:
            continue
        for path in sorted(matched_paths):
            for nodeid in nodeids:
                book.remember(
                    nodeid,
                    f"imports {path} (module-level change)")


def _record_data_hits(
    book: _ReasonBook,
    data_changes: Iterable[str],
    reads: dict[str, set[str]] | None,
    outside_reads: set[str] | None,
    all_nodeids: set[str],
    map_tests: dict[str, dict[str, set[str]]],
) -> None:
    paths = list(data_changes)
    if not paths:
        return
    changed = set(paths)
    readers_by_file: dict[str, set[str]] = {}
    for nodeid, dependencies in (reads or {}).items():
        for path in dependencies:
            if path in changed:
                readers_by_file.setdefault(path, set()).add(nodeid)
    outside = outside_reads or set()
    for path in paths:
        for nodeid in readers_by_file.get(path, ()):
            book.remember(nodeid, f"reads {path}")
        # 导入/收集阶段读取的数据文件没有具体测试归属,变更时只能保守
        # 选择全部已收集测试。
        if path in outside:
            for nodeid in set(all_nodeids) | set(map_tests):
                book.remember(nodeid, f"read at import time: {path}")


def select_tests(
    map_tests: dict[str, dict[str, set[str]]],
    func_changes: dict[str, set[str]],
    module_files: set[str],
    all_nodeids: set[str],
    data_changes: set[str] | None = None,
    reads: dict[str, set[str]] | None = None,
    importers: dict[str, set[str]] | None = None,
    run_all: str | None = None,
    outside_reads: set[str] | None = None,
    *,
    class_changes: dict[str, set[str]] | None = None,
    class_importers: dict[str, set[str]] | None = None,
) -> dict[str, str]:
    if run_all:
        return dict.fromkeys(all_nodeids, run_all)

    # 写入顺序即理由优先级:具体命中先写入且不会被后续通用理由覆盖,
    # “未测量过的新测试”最后补充。
    book = _ReasonBook()
    index = _InvertedMap(
        map_tests,
        need_files=bool(module_files),
        need_functions=bool(func_changes),
        need_classes=bool(class_changes),
        need_test_files=bool(importers or class_importers),
    )
    _record_function_hits(book, index, func_changes)
    _record_class_hits(book, index, class_changes, class_importers)
    _record_module_hits(book, index, module_files, importers)
    _record_data_hits(
        book,
        data_changes or (),
        reads,
        outside_reads,
        all_nodeids,
        map_tests,
    )
    measured = set(map_tests)
    for nodeid in all_nodeids:
        if nodeid not in measured:
            book.remember(nodeid, "new test (never measured)")
    return book.as_dict()


def escalate_dynamic(
    func_changes: dict[str, set[str]],
    module_files: set[str],
    dynamic: dict[str, list[str]],
) -> tuple[set[str], dict[str, list[str]]]:
    # 动态反射文件从函数级扩大为文件级:命中的模块加入 module_files,
    # 同时保留触发升级的 markers 供报告/调试。
    widened = set(module_files)
    markers: dict[str, list[str]] = {}
    for path in func_changes:
        if path in dynamic:
            widened.add(path)
            markers[path] = dynamic[path]
    return widened, markers


def recorded_seconds(
    durations: dict[str, float],
    nodeids: Iterable[str],
) -> float | None:
    try:
        return sum(float(durations[nodeid]) for nodeid in nodeids)
    except KeyError:
        return None
