import ast
import json
import os
from dataclasses import dataclass
from pathlib import Path

from rippletest.io import read_python_source, write_bytes_file
from rippletest.paths import IGNORED_DIRS
from rippletest.runtime.cache import BoundedLRU

_IMPORT_INDEX_VERSION = 1
_IMPORT_INDEX_REL = os.path.join(".ripple", "import_index.json")

_FILE_AST_CACHE: BoundedLRU[tuple[str, int, int], ast.AST | None] = (
    BoundedLRU(2048)
)


class _ModuleNameIndex:
    def __init__(self, files: set[str]) -> None:
        self._files = files

    def package_boundary(self, rel: str) -> int:
        # 向上查找连续的 __init__.py;缺失处即为包根,避免把普通目录当包。
        parts = rel.split("/")[:-1]
        boundary = len(parts)
        while boundary > 0:
            probe = "/".join([*parts[:boundary], "__init__.py"])
            if probe not in self._files:
                break
            boundary -= 1
        return boundary

    def package_parts(self, rel: str) -> list[str]:
        parts = rel.split("/")[:-1]
        return parts[self.package_boundary(rel):]

    def names_for(self, rel: str) -> set[str]:
        # 同时登记完整点分路径和从包根开始的相对路径,兼容以仓库根或包根
        # 作为 sys.path 根部的导入写法。
        stems = rel[:-3].split("/")
        if stems and stems[-1] == "__init__":
            stems = stems[:-1]
        names = {".".join(stems)} if stems else set()
        boundary = self.package_boundary(rel)
        suffix = stems[boundary:]
        if suffix:
            names.add(".".join(suffix))
        return names


class _UnifiedImportCollector(ast.NodeVisitor):
    """Collect both module-level import names and (module, symbol) edges in 1 pass."""

    def __init__(self, package: list[str]) -> None:
        self._package = package
        self._raw_modules: set[str] = set()
        self.sym_edges: set[tuple[str, str]] = set()

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._raw_modules.add(alias.name)
            self.sym_edges.add((alias.name, "*"))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        if node.level:
            # 相对导入按当前文件所在包回溯 level-1 层;回溯越界时模块前缀为空,
            # 不会解析成包外模块。
            climb = node.level - 1
            if climb <= len(self._package):
                prefix = (
                    self._package[: len(self._package) - climb]
                    if climb else self._package
                )
                resolved_mod = ".".join(
                    [*prefix, module] if module else prefix)
            else:
                resolved_mod = ""
            keep = len(self._package) - (node.level - 1)
            sym_prefix = self._package[: max(0, keep)]
            sym_base = ".".join(
                [*sym_prefix, *([node.module] if node.module else [])])
        else:
            resolved_mod = module
            sym_base = module

        # 同时记录模块级边和具体符号重导出边,供模块可达性及符号级
        # 重导出追踪复用同一套遍历结果。
        if resolved_mod:
            self._raw_modules.add(resolved_mod)
        for alias in node.names:
            if alias.name == "*":
                if sym_base:
                    self.sym_edges.add((sym_base, "*"))
                continue
            if resolved_mod or not node.level:
                self._raw_modules.add(
                    f"{resolved_mod}.{alias.name}"
                    if resolved_mod else alias.name)
            if sym_base:
                self.sym_edges.add((f"{sym_base}.{alias.name}", "*"))
                self.sym_edges.add((sym_base, alias.name))

    def finish_modules(self) -> list[str]:
        expanded = set(self._raw_modules)
        for dotted in list(self._raw_modules):
            segments = dotted.split(".")
            for length in range(1, len(segments)):
                expanded.add(".".join(segments[:length]))
        return sorted(expanded)


@dataclass(frozen=True)
class RepoImportData:
    universe: frozenset[str]
    graph: dict[str, set[str]]
    reverse_bindings: dict[str, list[tuple[str, str, bool]]]


_REPO_DATA_CACHE: BoundedLRU[str, tuple[tuple, RepoImportData]] = (
    BoundedLRU(32)
)
_GRAPH_BY_SNAPSHOT: BoundedLRU[tuple[str, str], dict[str, set[str]]] = (
    BoundedLRU(32)
)
_IMPORTED_BY_SNAPSHOT: BoundedLRU[
    tuple[str, str], dict[str, tuple[str, ...]]
] = BoundedLRU(32)


def _scan_python_files(
    root: str,
) -> tuple[list[str], list[tuple[str, int, int]]]:
    """Discover Python files and their stat signatures in one scandir walk."""
    found: list[tuple[str, int, int]] = []
    stack: list[tuple[str, str]] = [("", root)]
    while stack:
        prefix, folder = stack.pop()
        try:
            with os.scandir(folder) as entries:
                children = list(entries)
        except OSError:
            continue
        subdirs: list[tuple[str, str]] = []
        for entry in children:
            name = entry.name
            if (name in IGNORED_DIRS
                    or name.endswith((".egg-info", ".dist-info"))):
                continue
            rel = f"{prefix}/{name}" if prefix else name
            try:
                if entry.is_dir(follow_symlinks=False):
                    subdirs.append((rel, entry.path))
                elif name.endswith(".py") and entry.is_file():
                    info = entry.stat()
                    found.append((rel, info.st_mtime_ns, info.st_size))
            except OSError:
                continue
        stack.extend(subdirs)
    found.sort(key=lambda item: item[0])
    discovered = [rel for rel, _, _ in found]
    return discovered, found


# 带 stat_sig 时按 (路径, mtime, size) 复用 AST 缓存；解析失败不写缓存，
# 返回 None 由调用方按不可解析处理。
def _read_tree(path: Path, stat_sig: tuple[int, int] | None = None) -> ast.AST | None:
    if stat_sig is not None:
        key = (str(path), stat_sig[0], stat_sig[1])
        cached = _FILE_AST_CACHE.get(key)
        if cached is not None:
            return cached
    try:
        tree: ast.AST | None = ast.parse(read_python_source(str(path)))
    except (OSError, SyntaxError, ValueError):
        return None
    if stat_sig is not None:
        _FILE_AST_CACHE.put((str(path), stat_sig[0], stat_sig[1]), tree)
    return tree


# 仅当磁盘索引版本与结构匹配时复用；文件缺失、损坏或旧版本均返回空字典，
# 由上层重新扫描导入图。
def _load_disk_index(root: str) -> dict[str, list]:
    index_path = os.path.join(root, _IMPORT_INDEX_REL)
    if not os.path.isfile(index_path):
        return {}
    try:
        with open(index_path, encoding="utf-8") as fh:
            data = json.load(fh)
        if (isinstance(data, dict)
                and data.get("version") == _IMPORT_INDEX_VERSION
                and isinstance(data.get("files"), dict)):
            return data["files"]
    except (OSError, ValueError, TypeError):
        pass
    return {}


# 仅在仓库已有 .ripple 目录时写盘；写入失败忽略，磁盘索引只是可选加速缓存。
def _save_disk_index(root: str, entries: dict[str, list]) -> None:
    ripple_dir = os.path.join(root, ".ripple")
    if not os.path.isdir(ripple_dir):
        return
    index_path = os.path.join(root, _IMPORT_INDEX_REL)
    payload = json.dumps(
        {"version": _IMPORT_INDEX_VERSION, "files": entries},
        ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")
    try:
        write_bytes_file(index_path, payload, fsync=False)
    except OSError:
        pass


def load_repo_import_data(
    root: str,
    extra_files: set[str] | tuple[str, ...] = (),
) -> RepoImportData:
    discovered, scanned = _scan_python_files(root)
    discovered_set = set(discovered)
    extras = tuple(sorted(
        rel for rel in extra_files
        if isinstance(rel, str) and rel.endswith(".py")
        and rel not in discovered_set
    ))
    # 内存缓存键是 (realpath, 文件 stat 签名 + extra_files);文件增删改或
    # 额外文件集合变化都会重新扫描,避免复用过期导入图。
    signature = (tuple(scanned), extras)
    cache_key = os.path.realpath(root)
    cached = _REPO_DATA_CACHE.get(cache_key)
    if cached is not None and cached[0] == signature:
        return cached[1]

    universe = set(discovered) | set(extras)
    index = _ModuleNameIndex(universe)
    module_owners: dict[str, set[str]] = {}
    for rel in sorted(universe):
        for module_name in index.names_for(rel):
            module_owners.setdefault(module_name, set()).add(rel)

    disk_entries = _load_disk_index(root)
    new_disk_entries: dict[str, list] = {}
    disk_dirty = False
    stat_by_rel = {rel: (mtime, size) for rel, mtime, size in scanned}

    graph: dict[str, set[str]] = {}
    reverse_bindings: dict[str, list[tuple[str, str, bool]]] = {}

    for rel in discovered:
        mtime, size = stat_by_rel.get(rel, (-1, -1))
        pkg_parts = index.package_parts(rel)
        pkg_key = ".".join(pkg_parts)
        disk_row = disk_entries.get(rel)
        # 磁盘缓存行字段为 [mtime_ns, size, pkg_key, mod_names, sym_edges];
        # pkg_key 参与比较,因为包结构变化会改变相对导入解析结果。
        if (isinstance(disk_row, list) and len(disk_row) == 5
                and disk_row[0] == mtime and disk_row[1] == size
                and disk_row[2] == pkg_key):
            mod_names = disk_row[3]
            sym_edges = disk_row[4]
            new_disk_entries[rel] = disk_row
        else:
            disk_dirty = True
            tree = _read_tree(Path(root) / rel, (mtime, size))
            if tree is None:
                mod_names = []
                sym_edges = []
            else:
                collector = _UnifiedImportCollector(pkg_parts)
                collector.visit(tree)
                mod_names = collector.finish_modules()
                sym_edges = [
                    [mod, sym] for mod, sym in sorted(collector.sym_edges)]
            new_disk_entries[rel] = [
                mtime, size, pkg_key, mod_names, sym_edges]

        targets: set[str] = set()
        for module_name in mod_names:
            targets.update(module_owners.get(module_name, ()))
        targets.discard(rel)
        graph[rel] = targets

        # __init__.py 作为 barrel 重导出时可沿链继续透传具体符号名;
        # 普通模块导入则按模块依赖扩散。
        is_barrel = rel.endswith("/__init__.py") or rel == "__init__.py"
        seen_bindings: set[tuple[str, str]] = set()
        for mod_name, sym in sym_edges:
            for owner in module_owners.get(mod_name, ()):
                if owner != rel and (owner, sym) not in seen_bindings:
                    seen_bindings.add((owner, sym))
                    reverse_bindings.setdefault(owner, []).append(
                        (rel, sym, is_barrel))

    if disk_dirty or len(new_disk_entries) != len(disk_entries):
        _save_disk_index(root, new_disk_entries)

    repo_data = RepoImportData(
        universe=frozenset(universe),
        graph=graph,
        reverse_bindings=reverse_bindings,
    )
    _REPO_DATA_CACHE.put(cache_key, (signature, repo_data))
    return repo_data


def import_graph(
    root: str,
    extra_files: set[str] | tuple[str, ...] = (),
) -> dict[str, set[str]]:
    return load_repo_import_data(root, extra_files=extra_files).graph


def import_graph_for_snapshot(
    root: str,
    snapshot_id: str | None = None,
) -> dict[str, set[str]]:
    """Return an import graph reusable for an immutable sandbox snapshot."""
    if not snapshot_id:
        return import_graph(root)
    key = (os.path.realpath(root), str(snapshot_id))
    cached = _GRAPH_BY_SNAPSHOT.get(key)
    if cached is not None:
        return cached
    graph = import_graph(root)
    _GRAPH_BY_SNAPSHOT.put(key, graph)
    return graph


def imported_by_for_snapshot(
    root: str,
    snapshot_id: str | None = None,
) -> dict[str, tuple[str, ...]]:
    """Return reverse importer map (target -> sorted importers) for a snapshot."""
    if snapshot_id:
        key = (os.path.realpath(root), str(snapshot_id))
        cached = _IMPORTED_BY_SNAPSHOT.get(key)
        if cached is not None:
            return cached
    graph = import_graph_for_snapshot(root, snapshot_id)
    rev: dict[str, list[str]] = {}
    for mod, deps in graph.items():
        for dep in deps:
            rev.setdefault(dep, []).append(mod)
    frozen = {dep: tuple(sorted(mods)) for dep, mods in rev.items()}
    if snapshot_id:
        _IMPORTED_BY_SNAPSHOT.put(
            (os.path.realpath(root), str(snapshot_id)), frozen)
    return frozen


def _enclosing_conftests(
    module_rel: str, universe: set[str] | frozenset[str],
) -> list[str]:
    parts = module_rel.split("/")[:-1]
    found: list[str] = []
    for depth in range(len(parts) + 1):
        candidate = "/".join([*parts[:depth], "conftest.py"])
        if candidate in universe and candidate != module_rel:
            found.append(candidate)
    return found


# 每个测试从自身文件及所在路径链上的 conftest 出发沿导入图做可达性遍历，
# visited 同时用于防环；返回 test_file -> 可达文件集合。
def reachable_files_by_test(
    root: str,
    test_files: set[str],
    extra_files: set[str] | tuple[str, ...] = (),
) -> dict[str, set[str]]:
    data = load_repo_import_data(root, extra_files=extra_files)
    edges = data.graph
    universe = data.universe
    result: dict[str, set[str]] = {}
    for test_file in test_files:
        visited: set[str] = set()
        frontier = [test_file, *_enclosing_conftests(test_file, universe)]
        while frontier:
            current = frontier.pop()
            if current in visited:
                continue
            visited.add(current)
            frontier.extend(edges.get(current, ()))
        result[test_file] = visited
    return result


def tests_reaching_modules(
    root: str,
    test_files: set[str],
    changed_files: set[str],
    *,
    data: RepoImportData | None = None,
) -> dict[str, set[str]]:
    """Map test files to changed modules they reach, via reverse traversal."""
    targets = tuple(sorted(
        rel for rel in changed_files
        if isinstance(rel, str) and rel.endswith(".py")))
    if not targets or not test_files:
        return {}
    if data is None:
        data = load_repo_import_data(root, extra_files=set(targets))
    reverse_edges: dict[str, set[str]] = {}
    for importer, imported_files in data.graph.items():
        for imported in imported_files:
            reverse_edges.setdefault(imported, set()).add(importer)

    # 用位掩码在一次反向遍历中合并多个变更目标的到达关系,
    # 避免为每个目标重复遍历整张导入图。
    impact: dict[str, int] = {}
    pending: list[str] = []
    for index, target in enumerate(targets):
        impact[target] = 1 << index
        pending.append(target)
    while pending:
        node = pending.pop()
        mask = impact[node]
        for importer in reverse_edges.get(node, ()):
            previous = impact.get(importer, 0)
            merged = previous | mask
            if merged != previous:
                impact[importer] = merged
                pending.append(importer)

    result: dict[str, set[str]] = {}
    for test_file in test_files:
        mask = impact.get(test_file, 0)
        for conftest in _enclosing_conftests(test_file, data.universe):
            mask |= impact.get(conftest, 0)
        if not mask:
            continue
        result[test_file] = {
            target for index, target in enumerate(targets)
            if mask & (1 << index)
        }
    return result


def tests_importing_symbols(
    root: str,
    test_files: set[str],
    changed_symbols: dict[str, set[str]],
    *,
    data: RepoImportData | None = None,
) -> dict[str, set[str]]:
    """Map each test file to changed source paths whose changed symbols it imports.

    Penetrates ``__init__.py`` barrel re-exports: ``from pkg import Other`` will
    not match a change to ``(pkg/sub.py, Target)``, whereas ``import pkg``,
    ``from pkg import *``, or ``from pkg import Target`` will match.
    """
    if not changed_symbols or not test_files:
        return {}
    if data is None:
        data = load_repo_import_data(root, extra_files=set(changed_symbols))
    reverse_bindings = data.reverse_bindings
    universe = data.universe
    roots_by_node: dict[str, set[str]] = {}
    for test_file in test_files:
        roots_by_node.setdefault(test_file, set()).add(test_file)
        for conftest in _enclosing_conftests(test_file, universe):
            roots_by_node.setdefault(conftest, set()).add(test_file)

    result: dict[str, set[str]] = {}
    for src_path, syms in changed_symbols.items():
        if not syms:
            continue
        tainted: dict[str, set[str]] = {src_path: set(syms)}
        pending: list[tuple[str, str]] = [
            (src_path, sym) for sym in sorted(syms)]
        while pending:
            target_file, symbol = pending.pop()
            for rel, imported_sym, is_barrel in reverse_bindings.get(
                    target_file, ()):
                # barrel 重导出保留具体符号名继续向上传播;普通模块命中该
                # 符号后转为 *,表示模块级依赖需扩散到导入它的测试。
                if imported_sym == "*" or symbol == "*":
                    add_sym = "*"
                elif imported_sym == symbol:
                    add_sym = imported_sym if is_barrel else "*"
                else:
                    continue
                current = tainted.setdefault(rel, set())
                if add_sym not in current:
                    current.add(add_sym)
                    pending.append((rel, add_sym))
        hit_tests: set[str] = set()
        for node in tainted:
            hit_tests.update(roots_by_node.get(node, ()))
        for test_file in hit_tests:
            result.setdefault(test_file, set()).add(src_path)
    return result
