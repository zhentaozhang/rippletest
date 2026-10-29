import ast
import os
import re
import threading
from typing import Any

from rippletest.core import astmap
from rippletest.triage.agent._seed_primitives import (
    AVAILABLE_FIXTURES_HEADER,
    TEST_FILE_IMPORTS_HEADER,
    ToolError,
    safe_path,
)
from rippletest.triage.agent.source_cache import SourceSnapshotCache

SEED_CACHE_LOCK = threading.Lock()
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


# 只按限定名查找函数或异步函数;qualname 为空或找不到时返回 None,
# 调用方退回 fallback span,而不是误取其它同名节点。
def _find_function_node(tree: ast.AST, qualname: str):
    if not qualname:
        return None
    found = astmap.find_qualified_node(
        tree, qualname,
        kinds=(ast.FunctionDef, ast.AsyncFunctionDef))
    return found[0] if found is not None else None


def _numbered_source(source: str, start: int = 1,
                     end: int | None = None) -> str:
    lines = source.splitlines()
    if end is None:
        end = len(lines)
    output = []
    for lineno in range(max(1, start), min(end, len(lines)) + 1):
        output.append(f"{lineno:4d}: {lines[lineno - 1]}")
    return "\n".join(output)


# 只保留与目标 span 相交的 hunk(保留 diff header);用新侧起点和行数
# 判断交集,没有任何相交 hunk 时回退完整 diff 以免丢失上下文。
def diff_for_span(diff: str, span: tuple[int, int]) -> str:
    header: list[str] = []
    hunks: list[dict] = []
    current: dict[str, Any] | None = None
    for line in diff.splitlines():
        if line.startswith("@@"):
            if current is not None:
                hunks.append(current)
            match = _HUNK_RE.match(line)
            if match:
                start = int(match.group(1))
                count = int(match.group(2) or "1")
            else:
                start, count = 0, 1
            current = {
                "start": start,
                "end": start + max(count, 1) - 1,
                "lines": [line],
            }
        elif current is None:
            header.append(line)
        else:
            current["lines"].append(line)
    if current is not None:
        hunks.append(current)
    if not hunks:
        return diff
    selected = [
        hunk for hunk in hunks
        if hunk["start"] <= span[1] and hunk["end"] >= span[0]
    ] or hunks
    lines = header + [
        line for hunk in selected for line in hunk["lines"]
    ]
    return "\n".join(lines)


# 通过快照缓存读取并解析源码;定位到函数时包含装饰器行并返回 docstring,
# 定位失败时按 fallback_span 输出带行号的源码和空 docstring。
def function_source(root: str, relpath: str, qualname: str,
                     fallback_span: tuple[int, int],
                     cache: dict | None = None,
                     snapshot_key: str | None = None) -> tuple[str, str]:
    full, _ = safe_path(root, relpath)
    scope_key = snapshot_key or os.path.realpath(root)
    if cache is not None:
        snapshots = SourceSnapshotCache(cache, lock=SEED_CACHE_LOCK)
    else:
        snapshots = SourceSnapshotCache()
    snapshot = snapshots.snapshot(full, parse=True, scope=scope_key)
    if snapshot is None:
        return "", ""
    source, tree = snapshot.source, snapshot.tree
    node = None
    if tree is not None:
        try:
            node = _find_function_node(tree, qualname)
        except Exception:  # noqa: BLE001
            node = None
    if node is None:
        return _numbered_source(source, *fallback_span), ""
    start = min([node.lineno] + [item.lineno for item in node.decorator_list])
    end = getattr(node, "end_lineno", None) or node.lineno
    return _numbered_source(source, start, end), ast.get_docstring(node) or ""


def test_qualname(nodeid: str) -> str:
    parts = nodeid.split("::")[1:]
    return ".".join(part.split("[", 1)[0] for part in parts if part)


# 只收集顶层 fixture 函数的位置参数名;解析失败或非模块时返回空列表,
# 装饰器兼容 fixture 及其属性、调用形式。
def _fixture_signatures(
    source: str,
    label: str,
    tree: ast.AST | None = None,
) -> list[str]:
    if tree is None:
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return []
    if not isinstance(tree, ast.Module):
        return []
    signatures: list[str] = []
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        decorated = any(
            (isinstance(item, ast.Name) and item.id == "fixture")
            or (isinstance(item, ast.Attribute) and item.attr == "fixture")
            or (isinstance(item, ast.Call) and (
                (isinstance(item.func, ast.Name)
                 and item.func.id == "fixture")
                or (isinstance(item.func, ast.Attribute)
                    and item.func.attr == "fixture")
            ))
            for item in node.decorator_list
        )
        if decorated:
            arguments = [arg.arg for arg in node.args.args]
            signatures.append(
                f"{label}: {node.name}({', '.join(arguments)})")
    return signatures


# 缓存键包含 scope 与测试文件路径;只抽取文件前 60 行的 import(最多 12 条)
# 和沿目录向上的 conftest fixture(最多 15 条),限制注入 prompt 的长度。
def test_scaffolding(
    root: str,
    test_file: str,
    *,
    cache: dict | None = None,
    snapshot_key: str | None = None,
) -> str:
    scope_key = snapshot_key or os.path.realpath(root)
    cache_key = ("scaffolding", scope_key, test_file)
    if cache is not None:
        with SEED_CACHE_LOCK:
            cached = cache.get(cache_key)
        if cached is not None:
            return cached
    parts: list[str] = []
    source_cache = (
        SourceSnapshotCache(cache, lock=SEED_CACHE_LOCK)
        if cache is not None else SourceSnapshotCache()
    )
    try:
        full, _ = safe_path(root, test_file)
        snapshot = source_cache.snapshot(full, parse=True)
        if snapshot is None:
            return ""
        test_text = snapshot.source
    except ToolError:
        return ""
    imports = []
    for line in test_text.splitlines()[:60]:
        stripped = line.strip()
        if stripped.startswith(("import ", "from ")):
            imports.append(line)
        if len(imports) >= 12:
            break
    if imports:
        parts.append(TEST_FILE_IMPORTS_HEADER + "\n" + "\n".join(imports))
    fixtures = _fixture_signatures(test_text, test_file, tree=snapshot.tree)
    directories = test_file.replace("\\", "/").split("/")[:-1]
    # 从测试文件所在目录逐级向上查找 conftest,传入 cache 时按文件复用签名。
    for depth in range(len(directories), -1, -1):
        candidate = "/".join([*directories[:depth], "conftest.py"])
        candidate_abs = os.path.join(root, *candidate.split("/"))
        if not os.path.isfile(candidate_abs):
            continue
        fix_key = ("fixtures", scope_key, candidate)
        cached_fix: list[str] | None = None
        if cache is not None:
            with SEED_CACHE_LOCK:
                cached_fix = cache.get(fix_key)
        if cached_fix is None:
            candidate_snapshot = source_cache.snapshot(
                candidate_abs, parse=True)
            cached_fix = (
                _fixture_signatures(
                    candidate_snapshot.source,
                    candidate,
                    tree=candidate_snapshot.tree,
                )
                if candidate_snapshot is not None else []
            )
            if cache is not None:
                with SEED_CACHE_LOCK:
                    cache[fix_key] = cached_fix
        if cached_fix:
            fixtures.extend(cached_fix)
    if fixtures:
        parts.append(
            AVAILABLE_FIXTURES_HEADER + "\n" + "\n".join(fixtures[:15]))
    result = "\n".join(parts)
    if cache is not None:
        with SEED_CACHE_LOCK:
            cache[cache_key] = result
    return result


def _stmt_span(node: ast.AST) -> tuple[int, int]:
    start = int(getattr(node, "lineno", 0) or 0)
    end = int(getattr(node, "end_lineno", start) or start)
    return start, end


# 为目标行收集控制流守卫(if/for/while/except)和此前赋值且会被目标行
# 读取的语句;输出为 # 注释行,最多 max_lines 条,可直接拼入 prompt。
def reaching_slice_summary(
    root: str,
    relpath: str,
    qualname: str,
    target_lineno: int,
    *,
    cache: dict[Any, Any] | None = None,
    snapshot_key: str | None = None,
    max_lines: int = 12,
) -> str:
    """Compute a concise control+data backward slice for target_lineno."""
    if target_lineno <= 0 or not qualname:
        return ""
    try:
        full, _ = safe_path(root, relpath)
    except ToolError:
        return ""
    scope_key = snapshot_key or os.path.realpath(root)
    snapshots = (
        SourceSnapshotCache(cache, lock=SEED_CACHE_LOCK)
        if cache is not None else SourceSnapshotCache()
    )
    snapshot = snapshots.snapshot(full, parse=True, scope=scope_key)
    if snapshot is None or snapshot.tree is None:
        return ""
    fn_node = _find_function_node(snapshot.tree, qualname)
    if fn_node is None:
        return ""

    guards: list[tuple[int, str]] = []
    target_reads: set[str] = set()
    defs_before: list[tuple[int, set[str]]] = []

    for node in ast.walk(fn_node):
        start, end = _stmt_span(node)
        if not start:
            continue
        if isinstance(node, ast.If) and start <= target_lineno <= end:
            body_lo = _stmt_span(node.body[0])[0] if node.body else 0
            body_hi = _stmt_span(node.body[-1])[1] if node.body else 0
            else_lo = _stmt_span(node.orelse[0])[0] if node.orelse else 0
            else_hi = _stmt_span(node.orelse[-1])[1] if node.orelse else 0
            if node.body and body_lo <= target_lineno <= body_hi:
                cond = astmap.safe_unparse(node.test) or "..."
                guards.append((start, f"if {cond}"))
            elif node.orelse and else_lo <= target_lineno <= else_hi:
                cond = astmap.safe_unparse(node.test) or "..."
                guards.append((start, f"else (not ({cond}))"))
        elif isinstance(node, (ast.For, ast.AsyncFor)) and start < target_lineno <= end:
            tgt = astmap.safe_unparse(node.target) or "_"
            iter_source = astmap.safe_unparse(node.iter) or "..."
            guards.append((start, f"for {tgt} in {iter_source}"))
        elif isinstance(node, ast.While) and start < target_lineno <= end:
            cond = astmap.safe_unparse(node.test) or "..."
            guards.append((start, f"while {cond}"))
        elif isinstance(node, ast.ExceptHandler) and start < target_lineno <= end:
            exc_type = astmap.safe_unparse(node.type) if node.type else "Exception"
            guards.append((start, f"except {exc_type}"))

        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if start <= target_lineno <= end:
                target_reads.add(node.id)
        if start < target_lineno and isinstance(
                node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            assigned: set[str] = set()
            if isinstance(node, ast.Assign):
                for tgt_node in node.targets:
                    for sub in ast.walk(tgt_node):
                        if isinstance(sub, ast.Name):
                            assigned.add(sub.id)
            elif isinstance(node.target, ast.Name):
                assigned.add(node.target.id)
            if assigned:
                defs_before.append((start, assigned))

    lines = snapshot.lines
    entries: list[tuple[int, str]] = []
    seen_ln: set[int] = set()
    for ln, label in sorted(guards):
        if ln not in seen_ln:
            seen_ln.add(ln)
            entries.append((ln, f"L{ln}: {label}"))
    for ln, assigned in sorted(defs_before):
        if (assigned & target_reads) and ln not in seen_ln:
            seen_ln.add(ln)
            snippet = lines[ln - 1].strip() if 1 <= ln <= len(lines) else ""
            if snippet:
                entries.append((ln, f"L{ln}: {snippet[:100]}"))
    if not entries:
        return ""
    entries.sort(key=lambda item: item[0])
    rendered = [text for _, text in entries[:max_lines]]
    return (
        f"# reaching constraints for L{target_lineno}:\n"
        + "\n".join(f"#   {item}" for item in rendered)
    )
