import ast
import os
import re
from typing import Any

from rippletest.core import astmap, imports
from rippletest.paths import IGNORED_DIRS, is_within
from rippletest.probe.accounting import classify_file_role
from rippletest.probe.schema import cluster_span, primary_evaluation
from rippletest.runtime import sandbox
from rippletest.runtime.cache import BoundedLRU
from rippletest.triage.agent.seed_context import (
    MAX_READ_LINES,
    MAX_REFERENCE_LINES,
    ToolError,
    redact_sensitive,
    safe_path,
)
from rippletest.triage.agent.source_cache import SourceSnapshotCache

_SNAPSHOT_PY_FILES_CACHE: BoundedLRU[
    str, tuple[tuple[str, str], ...]
] = BoundedLRU(64)


# 遍历 sandbox worktree 列出 .py 文件,排除忽略/敏感路径、真实路径逃出
# 仓库的条目和 probe 临时测试;结果按 snapshot_key 缓存避免重复 walk。
def _snapshot_py_files(
    root: str,
    snapshot_key: str,
) -> tuple[tuple[str, str], ...]:
    cached = _SNAPSHOT_PY_FILES_CACHE.get(snapshot_key)
    if cached is not None:
        return cached
    root_real = os.path.realpath(root)
    found: list[tuple[str, str]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames
            if not sandbox.is_excluded_from_untracked_scan(
                os.path.relpath(os.path.join(dirpath, d), root))
            and d not in IGNORED_DIRS)
        for name in sorted(filenames):
            if not name.endswith(".py") or name.startswith("test__ripple_probe_"):
                continue
            full = os.path.join(dirpath, name)
            real = os.path.realpath(full)
            if not is_within(real, root_real):
                continue
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            resolved_rel = os.path.relpath(
                real, root_real).replace(os.sep, "/")
            if (sandbox.is_excluded_from_untracked_scan(rel)
                    or sandbox.is_excluded_from_untracked_scan(resolved_rel)):
                continue
            found.append((rel, real))
    result = tuple(found)
    _SNAPSHOT_PY_FILES_CACHE.put(snapshot_key, result)
    return result


# 汇总 artifact durations/clusters 与当前 cluster covering_tests 涉及的测试
# 文件,供 test_file 归类与引用范围过滤使用。
def known_test_files(
    artifact: dict | None, cluster: dict | None = None,
) -> set[str]:
    files: set[str] = set()
    if isinstance(artifact, dict):
        for nodeid in (artifact.get("durations") or {}):
            if isinstance(nodeid, str) and nodeid:
                files.add(nodeid.split("::", 1)[0])
        for entry in (artifact.get("clusters") or []):
            if isinstance(entry, dict):
                for nodeid in (entry.get("covering_tests") or ()):
                    if isinstance(nodeid, str) and nodeid:
                        files.add(nodeid.split("::", 1)[0])
    if isinstance(cluster, dict):
        for nodeid in (cluster.get("covering_tests") or ()):
            if isinstance(nodeid, str) and nodeid:
                files.add(nodeid.split("::", 1)[0])
    return files


def _format_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    return astmap.function_signature(node)


def _find_symbol_node(
    tree: ast.Module, qualname: str,
) -> tuple[
    ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef, str
] | None:
    target = qualname.strip()
    if not target:
        return None
    found = astmap.find_qualified_node(tree, target)
    if found is None:
        return None
    node, found_qualname = found
    if not isinstance(
            node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        return None
    return node, found_qualname


def coerce_int(value, default: int) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class NavigationToolsMixin:
    sandbox: Any
    artifact: dict
    cluster: dict
    read_history: list[tuple[str, str]]
    _source_cache: SourceSnapshotCache

    def _source_lines(self, full: str, rel: str) -> list[str]:
        snapshot = self._source_cache.snapshot(full)
        if snapshot is None:
            raise ToolError(f"cannot read {rel}")
        return list(snapshot.lines)

    # 返回带行号的源码切片,最多 MAX_READ_LINES 行;同时把原始片段记入
    # read_history 供契约引用校验;输出经脱敏。
    def read_source(self, path: str, start_line: int = 1,
                    end_line: int | None = None) -> str:
        full, rel = safe_path(self.sandbox.worktree_root, path)
        lines = self._source_lines(full, rel)
        start = max(1, coerce_int(start_line, 1))
        default_end = start + MAX_READ_LINES - 1
        if end_line is None:
            end = default_end
        else:
            end = coerce_int(end_line, default_end)
        end = min(end, default_end, len(lines))
        if end < start:
            self.read_history.append((rel, ""))
            return ""
        out = [f"{ln:4d}: {lines[ln - 1]}"
               for ln in range(start, end + 1)]
        raw_slice = "\n".join(lines[start - 1: end])
        self.read_history.append((rel, raw_slice))
        return redact_sensitive("\n".join(out))

    # 合法标识符按词边界匹配避免子串误报,否则退化为子串搜索;scope=tests
    # 时只搜索归类为 test_file 的文件;结果最多 MAX_REFERENCE_LINES 条并脱敏。
    def find_references(self, symbol: str, scope: str = "all") -> str:
        if not isinstance(symbol, str) or not symbol:
            raise ToolError("symbol must be non-empty")
        if scope is None:
            scope = "all"
        if not isinstance(scope, str) or scope not in ("all", "tests"):
            raise ToolError(f"invalid scope: {scope!r}")
        root = self.sandbox.worktree_root
        snapshot_key = (
            getattr(self.sandbox, "snapshot_id", None)
            or os.path.realpath(root)
        )
        pattern = (re.compile(rf"\b{re.escape(symbol)}\b")
                   if symbol.isidentifier() else None)
        allowed_test_files = (
            known_test_files(self.artifact, self.cluster)
            if scope == "tests" else set()
        )
        matches = []
        for rel, real in _snapshot_py_files(root, snapshot_key):
            if scope == "tests" and classify_file_role(
                    rel, self.sandbox.source_rel,
                    allowed_test_files,
            ) != "test_file":
                continue
            try:
                lines = self._source_lines(real, rel)
            except ToolError:
                continue
            for lineno, line in enumerate(lines, 1):
                matched = (pattern.search(line) is not None
                           if pattern is not None
                           else symbol in line)
                if matched:
                    matches.append(
                        f"{rel}:{lineno}: {line.strip()[:200]}")
                    if len(matches) >= MAX_REFERENCE_LINES:
                        return redact_sensitive("\n".join(matches))
        return redact_sensitive("\n".join(matches))

    # 解析源码 AST 并定位 qualname 节点,返回签名/装饰器/docstring/直接
    # importer 与按 durations 排序的覆盖测试;未指定 qualname 时列顶层符号。
    def inspect_symbol(self, path: str, qualname: str | None = None) -> dict:
        full, rel = safe_path(self.sandbox.worktree_root, path)
        snapshot = self._source_cache.snapshot(full, parse=True)
        if snapshot is None:
            raise ToolError(f"cannot read {rel}")
        if not isinstance(snapshot.tree, ast.Module):
            raise ToolError(f"cannot parse {rel}")
        tree = snapshot.tree
        target_qualname = (qualname or self.cluster.get("qualname") or "").strip()
        if not target_qualname:
            top = [
                node.name for node in tree.body
                if isinstance(
                    node,
                    (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef),
                )
            ]
            return {"path": rel, "symbols": top[:50]}
        found = _find_symbol_node(tree, target_qualname)
        if found is None:
            raise ToolError(f"symbol {target_qualname!r} not found in {rel}")
        node, found_qualname = found
        start_line = int(getattr(node, "lineno", 1))
        end_line = int(getattr(node, "end_lineno", start_line))
        signature = (
            _format_signature(node)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            else f"class {node.name}"
        )
        decorators = []
        for dec in getattr(node, "decorator_list", ()):
            rendered = astmap.safe_unparse(dec)
            if rendered is not None:
                decorators.append(
                    redact_sensitive("@" + rendered, 200))
        importers: list[str] = []
        try:
            rev_graph = imports.imported_by_for_snapshot(
                self.sandbox.worktree_root,
                getattr(self.sandbox, "snapshot_id", None),
            )
            importers = list(rev_graph.get(rel, ())[:30])
        except OSError:
            importers = []
        durations = self.artifact.get("durations") or {}
        covering_set: set[str] = set()
        for c in (self.artifact.get("clusters") or []):
            if c.get("path") == rel and c.get("qualname") == found_qualname:
                covering_set.update(c.get("covering_tests") or ())
        if (rel == self.cluster.get("path")
                and found_qualname == self.cluster.get("qualname")):
            covering_set.update(self.cluster.get("covering_tests") or ())
        covering = sorted(
            covering_set,
            key=lambda t: (float(durations.get(t, 1e9)), t),
        )
        return {
            "path": rel,
            "qualname": found_qualname,
            "span": [start_line, end_line],
            "signature": redact_sensitive(signature, 300),
            "decorators": decorators,
            "docstring": redact_sensitive(ast.get_docstring(node) or "", 500),
            "importers": importers,
            "covering_tests": covering[:20],
        }

    # 从 artifact 汇总该文件的 survived clusters、未执行分支和未执行函数,
    # 不重新运行 probe。
    def inspect_file_gaps(self, path: str) -> dict:
        _, rel = safe_path(self.sandbox.worktree_root, path)
        survived = []
        for c in (self.artifact.get("clusters") or []):
            if c.get("path") != rel:
                continue
            primary = primary_evaluation(c) or {}
            survived.append({
                "cluster_id": c.get("cluster_id"),
                "qualname": c.get("qualname", ""),
                "span": list(cluster_span(c)),
                "operator": primary.get("operator", ""),
                "covering_tests_count": len(c.get("covering_tests") or ()),
            })
        branches = [
            {
                "qualname": b.get("qualname", ""),
                "span": list(b.get("span") or []),
                "diff_lines": list(b.get("diff_lines") or []),
                "has_gate_mutants": bool(b.get("gate_mutants")),
                "covering_tests_count": len(b.get("covering_tests") or ()),
            }
            for b in (self.artifact.get("unexecuted_branch_in_tested_func") or [])
            if b.get("path") == rel
        ]
        functions = [
            {
                "qualname": f.get("qualname", ""),
                "span": list(f.get("span") or []),
                "diff_lines": list(f.get("diff_lines") or []),
            }
            for f in (self.artifact.get("unexecuted_function") or [])
            if f.get("path") == rel
        ]
        return {
            "path": rel,
            "survived_clusters": survived,
            "unexecuted_branches": branches,
            "unexecuted_functions": functions,
        }
