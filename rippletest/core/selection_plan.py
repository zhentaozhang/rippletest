import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field

from rippletest.core import (
    astmap,
    diff,
    imports,
    provenance,
    pytestcfg,
    resolve,
    select,
    semantic,
)
from rippletest.io import read_python_source


class _SourceLocation:
    def __init__(self, root: str, source: str) -> None:
        self.original = source
        self.root_real = os.path.realpath(root)
        candidate = (
            source if os.path.isabs(source) else os.path.join(root, source))
        self.real = os.path.realpath(candidate)

    def relative(self) -> str:
        # 用 realpath 计算并检查包含关系,避免符号链接或 ../ 让 --source 逃出仓库。
        value = os.path.normpath(
            os.path.relpath(self.real, self.root_real)).replace(os.sep, "/")
        if value == ".." or value.startswith("../") or os.path.isabs(value):
            raise ValueError(
                f"source must stay inside the repository: {self.original!r}")
        return value


def normalize_source_rel(root: str, source: str) -> str:
    return _SourceLocation(root, source).relative()


# 未显式提供 --source 时沿用 map 记录；显式值规范化后优先，与 map 记录不一致
# 且记录非 "." 时追加 warning。
def resolve_source_rel(
    root: str,
    ripple_map: dict,
    explicit: str | None = None,
    *,
    warnings: list[str] | None = None,
) -> str:
    recorded = ripple_map.get("source") or "."
    if explicit is None:
        return recorded
    chosen = normalize_source_rel(root, explicit)
    if recorded not in (".", chosen) and warnings is not None:
        warnings.append(
            f"--source {chosen!r} differs from recorded map source "
            f"{recorded!r}; using --source.")
    return chosen


def cosmetic_python_changes(
    changed: Mapping[str, object],
    ref: str,
    root: str,
    *,
    source_cache: dict[str, tuple[str | None, str | None]] | None = None,
) -> set[str]:
    cosmetic: set[str] = set()
    py_paths = [path for path in changed if path.endswith(".py")]
    old_by_path = resolve.git_show_many(ref, py_paths, root)
    for path in py_paths:
        old_source = old_by_path.get(path)
        try:
            new_source = read_python_source(os.path.join(root, path))
        except OSError:
            new_source = None
        if source_cache is not None:
            source_cache[path] = (old_source, new_source)
        # 任一侧源码不可得时不判为 cosmetic,保守当作真实变更。
        if old_source is None or new_source is None:
            continue
        if not semantic.is_semantic_change(old_source, new_source):
            cosmetic.add(path)
    return cosmetic


_DYNAMIC_LINE_RE = re.compile(r"@L(\d+)\b")


def _relevant_dynamic_markers(
    path: str,
    markers: list[str],
    changed_functions: set[str],
    *,
    root: str,
    ref: str,
    dirty: bool = False,
    source_cache: dict[str, tuple[str | None, str | None]] | None = None,
) -> list[str]:
    # marker 形如 @L<line>;只有该行所属函数在本次变更函数中(或无法归属到
    # 函数)时才需要升级。dirty/旧源码缺失/解析失败时无法定位,保守保留全部。
    if not changed_functions:
        return []
    if dirty:
        return list(markers)
    source = None
    if source_cache is not None:
        cached = source_cache.get(path)
        if cached is not None:
            source = cached[0]
    if source is None:
        source = resolve.git_show(ref, path, root)
    if source is None:
        return list(markers)
    try:
        line_map = astmap.qualnames_by_line(source)
    except SyntaxError:
        return list(markers)
    relevant: list[str] = []
    for marker in markers:
        match = _DYNAMIC_LINE_RE.search(marker)
        if match is None:
            relevant.append(marker)
            continue
        qualname = line_map.get(int(match.group(1)))
        if qualname is None or qualname in changed_functions:
            relevant.append(marker)
    return relevant


def _changed_config_files(changed, ref: str, root: str) -> set[str]:
    changed_configs: set[str] = set()
    cfg_paths = [path for path in changed if pytestcfg.is_config_file(path)]
    old_by_path = resolve.git_show_many(ref, cfg_paths, root)
    for path in cfg_paths:
        old_text = old_by_path.get(path)
        try:
            with open(
                    os.path.join(root, path),
                    encoding="utf-8",
                    errors="replace") as handle:
                new_text = handle.read()
        except OSError:
            new_text = None
        if pytestcfg.is_pytest_section_changed(path, old_text, new_text):
            changed_configs.add(path)
    return changed_configs


@dataclass(frozen=True)
class SelectionPlan:
    changed: dict[str, dict[str, set[int]]]
    cosmetic: set[str]
    func_changes: dict[str, set[str]]
    module_files: set[str]
    data_changes: set[str]
    reads: dict[str, set[str]]
    escalated: dict[str, list[str]]
    config_changes: set[str]
    selected: dict[str, str]
    source_rel: str = "."
    ref_matched_baked_funcmaps: bool = False
    warnings: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    new_changed: dict[str, set[int]] = field(default_factory=dict)


@dataclass(frozen=True)
class PreparedChanges:
    changed_paths: tuple[str, ...]
    warnings: tuple[str, ...]
    notes: tuple[str, ...]
    source_rel: str
    changed: dict[str, dict[str, set[int]]]
    new_changed: dict[str, set[int]]
    cosmetic: set[str]
    source_cache: dict[str, tuple[str | None, str | None]]
    func_changes: dict[str, set[str]]
    module_files: set[str]
    class_changes: dict[str, set[str]]
    data_changes: set[str]
    escalated: dict[str, list[str]]
    config_changes: set[str]
    run_all: str | None
    baked_usable: bool
    resolved_sha: str | None


def prepare_changes(
    root: str,
    ripple_map: dict,
    ref: str,
    *,
    all_changes: bool = False,
    trust_dynamic: bool = False,
    source: str | None = None,
) -> PreparedChanges:
    warnings: list[str] = []
    notes: list[str] = []
    source_rel = resolve_source_rel(
        root, ripple_map, source, warnings=warnings)
    changed, new_changed = diff.diff_lines(ref, cwd=root)
    changed_paths = tuple(sorted(set(changed) | set(new_changed)))

    cosmetic: set[str] = set()
    source_cache: dict[str, tuple[str | None, str | None]] = {}
    if not all_changes:
        cosmetic = cosmetic_python_changes(
            changed, ref, root, source_cache=source_cache)
        for path in list(cosmetic):
            changed.pop(path, None)
            new_changed.pop(path, None)
    else:
        py_paths = sorted({
            path for path in (set(changed) | set(new_changed))
            if path.endswith(".py")
        })
        old_by_path = resolve.git_show_many(ref, py_paths, root)
        for path in py_paths:
            source_cache[path] = (old_by_path.get(path), None)

    recorded_import_time = ripple_map.get("import_time")
    resolved_sha = provenance.resolve_commit(root, ref)
    # baked funcmap 的行号绑定录制时的 base 树;只有 map 含 import_time、
    # 录制 ref 与本次 diff 基准解析到同一个 commit 且 map 非 dirty 时才能
    # 直接复用,否则从 git 重算。
    recorded_ref = ripple_map.get("ref")
    baked_usable = (
        recorded_import_time is not None
        and resolved_sha is not None
        and resolved_sha == recorded_ref
        and not ripple_map.get("dirty")
    )
    if baked_usable:
        baked_maps = ripple_map.get("funcmaps")
    else:
        baked_maps = None
        if (recorded_import_time is not None
                and recorded_ref
                and resolved_sha != recorded_ref):
            shown = resolved_sha[:8] if resolved_sha else "?"
            notes.append(
                f"--since {ref} ({shown}) differs from map base "
                f"({recorded_ref[:8]}); resolving changed functions from git "
                "instead of baked funcmaps.")

    class_changes: dict[str, set[str]] = {}
    func_changes, module_files = resolve.changed_functions(
        changed,
        ref,
        root,
        baked_maps,
        new_changes=new_changed,
        sources=source_cache if source_cache else None,
        class_changes=class_changes,
    )
    # 录制时在导入阶段或 pytest hook 中执行过的函数,后续测试不会再次进入其
    # 函数体;只按函数级命中会漏选,因此变化时升级为模块级回退。
    import_time = recorded_import_time or {}
    for path, functions in func_changes.items():
        if functions & import_time.get(path, set()):
            module_files.add(path)
    # 被删除的 .py 文件没有新源码可分析,按模块级变化保守回退。
    for path in changed:
        if path.endswith(".py") and not os.path.exists(
                os.path.join(root, path)):
            module_files.add(path)

    data_changes = {
        path for path in changed if not path.endswith(".py")
    }
    escalated: dict[str, list[str]] = {}
    # 动态反射文件按函数级选择不可靠;命中本次变更函数的 marker 触发文件级回退。
    if not trust_dynamic:
        dynamic_map = ripple_map.get("dynamic", {}) or {}
        marker_ref = str(ripple_map.get("ref") or ref)
        map_dirty = bool(ripple_map.get("dirty"))
        marker_cache = source_cache if marker_ref == str(ref) else None
        relevant_dynamic = {}
        for path, markers in dynamic_map.items():
            if path not in func_changes:
                continue
            relevant = _relevant_dynamic_markers(
                path,
                list(markers),
                set(func_changes.get(path, ())),
                root=root,
                ref=marker_ref,
                dirty=map_dirty,
                source_cache=marker_cache,
            )
            if relevant:
                relevant_dynamic[path] = relevant
        module_files, escalated = select.escalate_dynamic(
            func_changes, module_files, relevant_dynamic)

    config_changes = _changed_config_files(changed, ref, root)
    run_all = (
        f"pytest config changed: {', '.join(sorted(config_changes))}"
        if config_changes else None
    )
    return PreparedChanges(
        changed_paths=changed_paths,
        warnings=tuple(warnings),
        notes=tuple(notes),
        source_rel=source_rel,
        changed=changed,
        new_changed=new_changed,
        cosmetic=cosmetic,
        source_cache=source_cache,
        func_changes=func_changes,
        module_files=module_files,
        class_changes=class_changes,
        data_changes=data_changes,
        escalated=escalated,
        config_changes=config_changes,
        run_all=run_all,
        baked_usable=baked_usable,
        resolved_sha=resolved_sha,
    )


def build_selection_plan(
    root: str,
    ripple_map: dict,
    ref: str,
    all_nodeids: set[str],
    all_changes: bool = False,
    trust_dynamic: bool = False,
    source: str | None = None,
    *,
    prepared_changes: PreparedChanges | None = None,
) -> SelectionPlan:
    prepared = prepared_changes or prepare_changes(
        root, ripple_map, ref, all_changes=all_changes,
        trust_dynamic=trust_dynamic, source=source)
    changed = prepared.changed
    new_changed = prepared.new_changed
    func_changes = prepared.func_changes
    module_files = set(prepared.module_files)
    class_changes = prepared.class_changes
    import_scope = set(module_files)

    # 只有存在模块级/类级变化且未触发全量时才构建导入图,避免普通小 diff
    # 也扫描全仓库 AST。
    importers = None
    class_importers = None
    if (import_scope or class_changes) and not prepared.run_all:
        known_tests = set(all_nodeids) | set(ripple_map["tests"])
        test_roots = {
            nodeid.split("::", 1)[0] for nodeid in known_tests}
        import_data = imports.load_repo_import_data(
            root, extra_files=set(import_scope) | set(class_changes))
        if import_scope:
            importers = imports.tests_reaching_modules(
                root, test_roots, import_scope, data=import_data)
        if class_changes:
            class_importers = imports.tests_importing_symbols(
                root, test_roots, class_changes, data=import_data)

    selected = select.select_tests(
        ripple_map["tests"],
        func_changes,
        module_files,
        all_nodeids,
        prepared.data_changes,
        ripple_map.get("reads", {}),
        importers=importers,
        run_all=prepared.run_all,
        outside_reads=ripple_map.get("outside_reads"),
        class_changes=class_changes or None,
        class_importers=class_importers,
    )
    selected = {
        nodeid: reason
        for nodeid, reason in selected.items()
        if nodeid in all_nodeids
    }
    return SelectionPlan(
        changed=changed,
        cosmetic=prepared.cosmetic,
        func_changes=func_changes,
        module_files=module_files,
        data_changes=prepared.data_changes,
        reads=ripple_map.get("reads", {}),
        escalated=prepared.escalated,
        config_changes=prepared.config_changes,
        selected=selected,
        source_rel=prepared.source_rel,
        ref_matched_baked_funcmaps=prepared.baked_usable,
        warnings=prepared.warnings,
        notes=prepared.notes,
        new_changed=new_changed,
    )
