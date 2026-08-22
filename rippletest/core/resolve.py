import ast
import io
import os
import subprocess
import tokenize
from collections.abc import Mapping
from dataclasses import dataclass, field

from rippletest.core import astmap
from rippletest.core.provenance import git_head_sha  # noqa: F401
from rippletest.io import read_python_source
from rippletest.runtime.sandbox_process import run_process


def _collect_type_checking_lines(tree: ast.AST) -> set[int]:
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and astmap.is_type_checking_guard(node.test):
            if not node.body:
                continue
            start = node.body[0].lineno
            end = getattr(node.body[-1], "end_lineno", start) or start
            lines.update(range(start, end + 1))
    return lines


def _collect_old_module_names(tree: ast.AST) -> tuple[set[str], set[str]]:
    loaded: set[str] = set()
    defined: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            loaded.add(node.id)
    for node in getattr(tree, "body", ()) or ():
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                defined.add(alias.asname or alias.name.split(".", 1)[0])
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    defined.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            defined.add(node.target.id)
    return loaded, defined


# 仅由常量及容器/一元运算组成的表达式无副作用;命中时类属性变更可按所属类
# 及其子类收窄,否则在 changed_functions 中保守升级为模块级。
def _is_pure_literal_expr(node: ast.AST | None) -> bool:
    if node is None:
        return True
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.UnaryOp) and isinstance(
            node.op, (ast.UAdd, ast.USub, ast.Not)):
        return _is_pure_literal_expr(node.operand)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(_is_pure_literal_expr(elt) for elt in node.elts)
    if isinstance(node, ast.Dict):
        return (
            all(_is_pure_literal_expr(k) for k in node.keys)
            and all(_is_pure_literal_expr(v) for v in node.values)
        )
    return False


def _class_literal_attr_lines(tree: ast.AST) -> dict[int, str]:
    """Map lines of pure-literal class attribute assignments to class name."""
    mapping: dict[int, str] = {}
    for node in getattr(tree, "body", ()) or ():
        if not isinstance(node, ast.ClassDef):
            continue
        if node.decorator_list or node.keywords:
            continue
        for stmt in node.body:
            if isinstance(stmt, ast.Assign):
                if (all(isinstance(t, ast.Name) for t in stmt.targets)
                        and _is_pure_literal_expr(stmt.value)):
                    end = getattr(stmt, "end_lineno", stmt.lineno) or stmt.lineno
                    for ln in range(stmt.lineno, end + 1):
                        mapping[ln] = node.name
            elif isinstance(stmt, ast.AnnAssign):
                if (isinstance(stmt.target, ast.Name)
                        and _is_pure_literal_expr(stmt.value)):
                    end = getattr(stmt, "end_lineno", stmt.lineno) or stmt.lineno
                    for ln in range(stmt.lineno, end + 1):
                        mapping[ln] = node.name
    return mapping


# 计算类的传递子类闭包:类字面量属性变化需连带选中继承该属性的子类测试。
def _class_subclasses(tree: ast.AST) -> dict[str, set[str]]:
    direct: dict[str, set[str]] = {}
    for node in getattr(tree, "body", ()) or ():
        if not isinstance(node, ast.ClassDef):
            continue
        for base in node.bases:
            base_name: str | None = None
            if isinstance(base, ast.Name):
                base_name = base.id
            elif isinstance(base, ast.Subscript) and isinstance(base.value, ast.Name):
                base_name = base.value.id
            if base_name:
                direct.setdefault(base_name, set()).add(node.name)
    closure: dict[str, set[str]] = {}
    for cls_name in direct:
        seen: set[str] = set()
        stack = list(direct[cls_name])
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            stack.extend(direct.get(cur, ()))
        closure[cls_name] = seen
    return closure


# 收集装饰器覆盖的源码行;装饰器可能改变函数注册/包装行为,非测试函数的
# 装饰器变化在 changed_functions 中按模块级回退。
def _collect_decorator_lines(
    source: str, tree: ast.AST | None = None,
) -> set[int]:
    if tree is None:
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            return set()
    covered: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (
                ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for decorator in node.decorator_list:
            first = getattr(decorator, "lineno", None)
            last = getattr(decorator, "end_lineno", first)
            if first is not None and last is not None:
                covered.update(range(first, last + 1))
    return covered


# 签名行覆盖 def 到函数体首行之前(含多行参数/返回注解);签名变化可能影响
# 所有调用方的参数绑定,非测试函数按模块级处理。
def _collect_signature_lines(
    source: str, tree: ast.AST | None = None,
) -> set[int]:
    if tree is None:
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            return set()
    covered: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        start = getattr(node, "lineno", None)
        if start is None:
            continue
        body = getattr(node, "body", None) or []
        first_body = getattr(body[0], "lineno", None) if body else None
        end = (
            first_body - 1
            if first_body is not None and first_body > start
            else start
        )
        covered.update(range(start, end + 1))
    return covered


def _collect_decorated_names(
    source: str, tree: ast.AST | None = None,
) -> set[str]:
    if tree is None:
        tree = ast.parse(source)
    names: set[str] = set()
    for node, qualname in astmap.iter_qualified_nodes(
            tree, kinds=(ast.FunctionDef, ast.AsyncFunctionDef)):
        if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.decorator_list):
            names.add(qualname)
    return names


def _decode_python_blob(blob: bytes) -> str:
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(blob).readline)
        return blob.decode(encoding)
    except (SyntaxError, LookupError, UnicodeDecodeError):
        return blob.decode("utf-8", errors="replace")


def git_show(ref: str, path: str, cwd: str) -> str | None:
    try:
        result = run_process(
            ["git", "show", f"{ref}:{path}"], cwd=cwd, timeout=30,
            text=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0 or not isinstance(result.stdout, bytes):
        return None
    return _decode_python_blob(result.stdout)


def git_show_many(
    ref: str,
    paths: list[str],
    cwd: str,
) -> dict[str, str | None]:
    """Fetch multiple blobs at ``ref`` in a single ``git cat-file --batch`` call."""
    if not paths:
        return {}
    if len(paths) < 3:
        return {p: git_show(ref, p, cwd) for p in paths}
    query = "".join(f"{ref}:{p}\n" for p in paths).encode("utf-8")
    try:
        proc = run_process(
            ["git", "cat-file", "--batch"],
            cwd=cwd,
            stdin_data=query,
            text=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return {p: git_show(ref, p, cwd) for p in paths}
    if proc.returncode != 0 or not isinstance(proc.stdout, bytes):
        return {p: git_show(ref, p, cwd) for p in paths}
    raw = proc.stdout
    pos = 0
    size_total = len(raw)
    out: dict[str, str | None] = {}
    for idx, path in enumerate(paths):
        nl = raw.find(b"\n", pos)
        if nl < 0:
            for rest_path in paths[idx:]:
                out[rest_path] = git_show(ref, rest_path, cwd)
            break
        header = raw[pos:nl].decode("utf-8", errors="replace")
        pos = nl + 1
        parts = header.split()
        if (len(parts) != 3 or parts[1] != "blob"
                or len(parts[0]) not in (40, 64)):
            out[path] = None
            continue
        try:
            blob_len = int(parts[2])
        except ValueError:
            out[path] = None
            continue
        if pos + blob_len > size_total:
            for rest_path in paths[idx:]:
                out[rest_path] = git_show(ref, rest_path, cwd)
            break
        blob = raw[pos: pos + blob_len]
        pos += blob_len
        if pos < size_total and raw[pos: pos + 1] == b"\n":
            pos += 1
        out[path] = _decode_python_blob(blob)
    return out


# 被 @lru_cache/@cache/@cached_property 装饰的函数体通常只在首个调用者下执行,
# 后续调用命中缓存不会进入函数体;若只按函数级命中选择测试,会漏掉复用该缓存
# 结果的其他测试,因此这里检测到 memoized 函数变化时升级为模块级回退。
_MEMO_DECORATORS = frozenset({"lru_cache", "cache", "cached_property"})


def _decorator_name(node: ast.AST) -> str | None:
    target = node.func if isinstance(node, ast.Call) else node
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return target.attr
    return None


def is_test_file(path: str) -> bool:
    normalized = path.replace("\\", "/")
    basename = os.path.basename(normalized)
    parts = normalized.split("/")
    return (
        basename.startswith("test_")
        or basename.endswith("_test.py")
        or "tests" in parts
        or "testing" in parts
        or "test" in parts
    )


def _is_test_function(qualname: str) -> bool:
    return qualname.split(".")[-1].startswith("test_")


def _collect_memoized_names(
    source: str, tree: ast.AST | None = None,
) -> set[str]:
    if not any(name in source for name in _MEMO_DECORATORS):
        return set()
    if tree is None:
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            return set()
    names: set[str] = set()
    for node, qualname in astmap.iter_qualified_nodes(
            tree, kinds=(ast.FunctionDef, ast.AsyncFunctionDef)):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if any(
                _decorator_name(dec) in _MEMO_DECORATORS
                for dec in node.decorator_list):
            names.add(qualname)
    return names


def _function_qualnames(tree: ast.AST) -> set[str]:
    return {
        qualname
        for _, qualname in astmap.iter_qualified_nodes(
            tree, kinds=(ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _simple_test_class_ranges(
    tree: ast.AST,
) -> list[tuple[str, int, int]]:
    ranges: list[tuple[str, int, int]] = []
    body = getattr(tree, "body", ()) or ()
    for node in body:
        if not isinstance(node, ast.ClassDef):
            continue
        if node.decorator_list or node.keywords:
            continue
        bases = [
            base for base in node.bases
            if not (isinstance(base, ast.Name) and base.id == "object")
        ]
        if bases:
            continue
        children = list(node.body)
        functions = [
            child for child in children
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        if not functions:
            continue
        if not all(
                isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                or astmap.is_docstring_stmt(child)
                or isinstance(child, ast.Pass)
                for child in children):
            continue
        if not all(child.name.startswith("test_") for child in functions):
            continue
        end = getattr(node, "end_lineno", node.lineno) or node.lineno
        ranges.append((node.name, node.lineno, end))
    return ranges


def _visible_def_qualnames(tree: ast.AST) -> set[str]:
    """Qualnames of defs/classes that are not nested inside a function."""
    names: set[str] = set()

    def walk(node: ast.AST, prefix: str, in_function: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qualname = f"{prefix}.{child.name}" if prefix else child.name
                if not in_function:
                    names.add(qualname)
                walk(child, qualname, True)
            elif isinstance(child, ast.ClassDef):
                qualname = f"{prefix}.{child.name}" if prefix else child.name
                if not in_function:
                    names.add(qualname)
                walk(child, qualname, in_function)
            else:
                walk(child, prefix, in_function)

    walk(tree, "", False)
    return names


def _multiline_string_lines(
    source: str, tree: ast.AST | None = None,
) -> set[int]:
    if tree is None:
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            return set()
    lines: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        last = getattr(node, "end_lineno", None)
        if last and last > node.lineno:
            lines.update(range(node.lineno, last + 1))
    return lines


@dataclass
class _SourceFacts:
    qualnames: dict[int, str] = field(default_factory=dict)
    decorated: set[str] = field(default_factory=set)
    decorator_lines: set[int] = field(default_factory=set)
    signature_lines: set[int] = field(default_factory=set)
    string_lines: set[int] = field(default_factory=set)
    memoized: set[str] = field(default_factory=set)
    functions: set[str] = field(default_factory=set)
    visible_defs: set[str] = field(default_factory=set)
    test_class_ranges: list[tuple[str, int, int]] = field(default_factory=list)
    type_checking_lines: set[int] = field(default_factory=set)
    class_literal_lines: dict[int, str] = field(default_factory=dict)
    class_subclasses: dict[str, set[str]] = field(default_factory=dict)
    loaded_names: set[str] = field(default_factory=set)
    defined_names: set[str] = field(default_factory=set)


# 单次 AST 遍历收集变更分析所需事实:函数行归属/签名/装饰器行、字符串与
# TYPE_CHECKING 行、memoized/可见定义、类字面量属性及子类闭包。
# need_old_names 仅旧侧使用,用于判断新增定义是否遮蔽旧模块中已有名字。
def _analyze_source(
    source: str,
    tree: ast.AST,
    *,
    need_old_names: bool = False,
) -> _SourceFacts:
    facts = _SourceFacts()
    memo_enabled = any(name in source for name in _MEMO_DECORATORS)

    def add_range(target: set[int], start: int | None,
                  end: int | None) -> None:
        if start is None:
            return
        if end is None:
            end = start
        if end >= start:
            target.update(range(start, end + 1))

    def visit_children(
        node: ast.AST, prefix: str, in_function: bool,
        is_module_body: bool,
    ) -> None:
        for child in ast.iter_child_nodes(node):
            visit_node(child, prefix, in_function, is_module_body)

    def visit_node(
        node: ast.AST, prefix: str, in_function: bool,
        is_module_body: bool,
    ) -> None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            last = getattr(node, "end_lineno", None)
            if last and last > node.lineno:
                facts.string_lines.update(range(node.lineno, last + 1))
        if isinstance(node, ast.If) and astmap.is_type_checking_guard(
                node.test):
            if node.body:
                start = node.body[0].lineno
                end = getattr(node.body[-1], "end_lineno", start) or start
                facts.type_checking_lines.update(range(start, end + 1))
        if (need_old_names
                and isinstance(node, ast.Name)
                and isinstance(node.ctx, ast.Load)):
            facts.loaded_names.add(node.id)
        # 定义节点记录可见性/装饰器/签名/行归属;函数体递归时带
        # in_function=True,以区分模块级定义与函数内嵌套定义。
        if isinstance(node, (ast.ClassDef, ast.FunctionDef,
                             ast.AsyncFunctionDef)):
            qualname = f"{prefix}.{node.name}" if prefix else node.name
            is_function = isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef))
            if not in_function:
                facts.visible_defs.add(qualname)
            if is_module_body and need_old_names:
                facts.defined_names.add(node.name)
            for decorator in node.decorator_list:
                first = getattr(decorator, "lineno", None)
                last = getattr(decorator, "end_lineno", first)
                if first is not None and last is not None:
                    add_range(facts.decorator_lines, first, last)
            if is_function:
                facts.functions.add(qualname)
                if node.decorator_list:
                    facts.decorated.add(qualname)
                    if memo_enabled and any(
                            _decorator_name(dec) in _MEMO_DECORATORS
                            for dec in node.decorator_list):
                        facts.memoized.add(qualname)
                lineno = node.lineno
                end = node.end_lineno or lineno
                start = min([
                    lineno, *(item.lineno for item in node.decorator_list)
                ])
                for line_number in range(start, end + 1):
                    facts.qualnames[line_number] = qualname
                body = node.body
                first_body = body[0].lineno if body else None
                sig_end = (
                    first_body - 1
                    if first_body is not None and first_body > lineno
                    else lineno
                )
                add_range(facts.signature_lines, lineno, sig_end)
                visit_children(node, qualname, True, False)
                return
            if isinstance(node, ast.ClassDef) and is_module_body:
                if not node.decorator_list and not node.keywords:
                    for stmt in node.body:
                        if isinstance(stmt, ast.Assign):
                            if (all(isinstance(t, ast.Name)
                                    for t in stmt.targets)
                                    and _is_pure_literal_expr(stmt.value)):
                                stmt_end = getattr(
                                    stmt, "end_lineno", stmt.lineno
                                ) or stmt.lineno
                                for ln in range(stmt.lineno, stmt_end + 1):
                                    facts.class_literal_lines[ln] = node.name
                        elif isinstance(stmt, ast.AnnAssign):
                            if (isinstance(stmt.target, ast.Name)
                                    and _is_pure_literal_expr(stmt.value)):
                                stmt_end = getattr(
                                    stmt, "end_lineno", stmt.lineno
                                ) or stmt.lineno
                                for ln in range(stmt.lineno, stmt_end + 1):
                                    facts.class_literal_lines[ln] = node.name
                    bases = [
                        base for base in node.bases
                        if not (isinstance(base, ast.Name)
                                and base.id == "object")
                    ]
                    if not bases:
                        children = list(node.body)
                        functions = [
                            child for child in children
                            if isinstance(
                                child, (ast.FunctionDef, ast.AsyncFunctionDef))
                        ]
                        if functions and all(
                                isinstance(child, (
                                    ast.FunctionDef, ast.AsyncFunctionDef))
                                or astmap.is_docstring_stmt(child)
                                or isinstance(child, ast.Pass)
                                for child in children) and all(
                                    child.name.startswith("test_")
                                    for child in functions):
                            class_end = getattr(
                                node, "end_lineno", node.lineno
                            ) or node.lineno
                            facts.test_class_ranges.append(
                                (node.name, node.lineno, class_end))
                for base in node.bases:
                    base_name: str | None = None
                    if isinstance(base, ast.Name):
                        base_name = base.id
                    elif (isinstance(base, ast.Subscript)
                            and isinstance(base.value, ast.Name)):
                        base_name = base.value.id
                    if base_name:
                        facts.class_subclasses.setdefault(
                            base_name, set()).add(node.name)
            visit_children(node, qualname, in_function, False)
            return
        if is_module_body and need_old_names:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    facts.defined_names.add(
                        alias.asname or alias.name.split(".", 1)[0])
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        facts.defined_names.add(target.id)
            elif (isinstance(node, ast.AnnAssign)
                    and isinstance(node.target, ast.Name)):
                facts.defined_names.add(node.target.id)
        visit_children(node, prefix, in_function, False)

    visit_children(tree, "", False, True)
    direct = facts.class_subclasses
    closure: dict[str, set[str]] = {}
    for cls_name in direct:
        seen: set[str] = set()
        stack = list(direct[cls_name])
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            stack.extend(direct.get(current, ()))
        closure[cls_name] = seen
    facts.class_subclasses = closure
    return facts


@dataclass
class _NewSide:
    source: str
    qualnames: dict[int, str]
    decorated: set[str]
    decorator_lines: set[int]
    signature_lines: set[int]
    source_lines: list[str]
    string_lines: set[int]
    memoized: set[str]
    functions: set[str]
    visible_defs: set[str]
    test_class_ranges: list[tuple[str, int, int]]
    type_checking_lines: set[int]
    class_literal_lines: dict[int, str]
    class_subclasses: dict[str, set[str]]
    syntax_error: bool = False

    @classmethod
    def parse(cls, source: str) -> "_NewSide":
        # 源码语法错误不抛出:标记 syntax_error 并返回空事实,由调用方按模块级
        # 保守回退。
        syntax_error = False
        try:
            tree = ast.parse(source)
            facts = _analyze_source(source, tree)
            source_lines = source.splitlines()
        except (SyntaxError, ValueError):
            syntax_error = True
            facts = _SourceFacts()
            source_lines = []
        return cls(
            source=source,
            qualnames=facts.qualnames,
            decorated=facts.decorated,
            decorator_lines=facts.decorator_lines,
            signature_lines=facts.signature_lines,
            source_lines=source_lines,
            string_lines=facts.string_lines,
            memoized=facts.memoized,
            functions=facts.functions,
            visible_defs=facts.visible_defs,
            test_class_ranges=facts.test_class_ranges,
            type_checking_lines=facts.type_checking_lines,
            class_literal_lines=facts.class_literal_lines,
            class_subclasses=facts.class_subclasses,
            syntax_error=syntax_error,
        )


# 优先复用已缓存的新侧源码；文件不存在或读取失败返回 (None, True)，
# 让调用方把缺失路径按模块级变更保守处理。
def _load_new_source(
    path: str,
    cwd: str,
    cached: tuple[str | None, str | None] | None,
) -> tuple[str | None, bool]:
    if cached is not None and cached[1] is not None:
        return cached[1], False
    full_path = os.path.join(cwd, path)
    if not os.path.exists(full_path):
        return None, True
    try:
        return read_python_source(full_path), False
    except OSError:
        return None, True


@dataclass
class _OldSide:
    mapping: dict[int, str]
    source: str | None
    exists: bool
    syntax_error: bool
    tree: ast.AST | None = None


# funcmap 仅在调用方确认与 ref 匹配时传入;否则从缓存/git 读取旧源码并重新
# 解析行归属,缺失或解析失败标记为模块级变更来源。
def _read_old_side(
    path: str,
    ref: str,
    cwd: str,
    funcmap: dict[int, str] | None,
    cached_old: str | None,
    *,
    source_cached: bool = False,
) -> _OldSide:
    if funcmap is not None:
        return _OldSide(funcmap, cached_old, True, False)
    if source_cached:
        source = cached_old
    else:
        source = (
            cached_old if cached_old is not None
            else git_show(ref, path, cwd)
        )
    if source is None:
        return _OldSide({}, None, False, True)
    try:
        tree = ast.parse(source)
        mapping = astmap.qualnames_by_line(source, tree=tree)
    except (SyntaxError, ValueError):
        return _OldSide({}, source, True, True)
    return _OldSide(mapping, source, True, False, tree)


def changed_functions(
    changes: dict[str, dict[str, set[int]]],
    ref: str,
    cwd: str,
    funcmaps: Mapping[str, dict[int, str]] | None = None,
    *,
    new_changes: dict[str, set[int]] | None = None,
    sources: Mapping[str, tuple[str | None, str | None]] | None = None,
    class_changes: dict[str, set[str]] | None = None,
) -> tuple[dict[str, set[str]], set[str]]:
    # diff 行号以 ref 对应的 old side 为坐标;只有调用方确认 map base 与本次
    # ref 一致时才会传入 baked funcmap,否则下面会从 git 读取旧源码重新计算。
    base_maps = funcmaps or {}
    function_changes: dict[str, set[str]] = {}
    module_changes: set[str] = set()

    for path, kinds in changes.items():
        if not path.endswith(".py"):
            continue
        cached = sources.get(path) if sources is not None else None
        cached_old = cached[0] if cached is not None else None
        cached_new = cached[1] if cached is not None else None

        old_side = _read_old_side(
            path, ref, cwd, base_maps.get(path), cached_old,
            source_cached=cached is not None)
        old_map = old_side.mapping
        old_source = old_side.source
        old_exists = old_side.exists
        module_change = old_side.syntax_error
        old_qualnames = set(old_map.values())
        functions: set[str] = set()
        classes: set[str] = set()
        if not old_exists:
            module_change = True

        old_tree: ast.AST | None = old_side.tree
        need_old_source = bool(kinds["mod"] or new_changes is not None)
        if old_source is None and old_exists and need_old_source:
            old_source = git_show(ref, path, cwd)
        if old_source is not None and old_tree is None:
            try:
                old_tree = ast.parse(old_source)
            except (SyntaxError, ValueError):
                old_tree = None

        test_file = is_test_file(path)
        old_facts: _SourceFacts | None = None
        if old_tree is not None and old_source is not None:
            try:
                old_facts = _analyze_source(
                    old_source, old_tree, need_old_names=True)
            except (SyntaxError, ValueError):
                old_facts = None
        old_decorator_lines = (
            old_facts.decorator_lines
            if old_facts is not None and kinds["mod"] else set()
        )
        old_signature_lines = (
            old_facts.signature_lines
            if old_facts is not None and kinds["mod"] else set()
        )
        old_type_checking_lines = (
            old_facts.type_checking_lines if old_facts is not None else set()
        )
        old_loaded_names = (
            old_facts.loaded_names if old_facts is not None else set()
        )
        old_defined_names = (
            old_facts.defined_names if old_facts is not None else set()
        )
        old_class_literal_lines = (
            old_facts.class_literal_lines if old_facts is not None else {}
        )
        old_class_subclasses = (
            old_facts.class_subclasses if old_facts is not None else {}
        )
        old_memoized = (
            old_facts.memoized if old_facts is not None else set()
        )
        old_test_class_names = (
            {name for name, _, _ in old_facts.test_class_ranges}
            if old_facts is not None and test_file else set()
        )
        old_lines = old_source.splitlines() if old_source is not None else []
        old_string_lines = (
            old_facts.string_lines
            if old_facts is not None and kinds["mod"] else set()
        )

        parsed_new: _NewSide | None = None
        if new_changes is not None:
            new_src_loaded, new_missing = _load_new_source(
                path, cwd, (cached_old, cached_new))
            if new_missing and new_changes is not None and new_changes.get(path):
                module_change = True
            if new_src_loaded is not None:
                parsed_new = _NewSide.parse(new_src_loaded)

        # 旧侧空白/注释行不影响执行;字符串行不能按文本跳过,否则会漏掉
        # 运行期字符串值变化(docstring 由 cosmetic 过滤单独处理)。
        # 无函数归属的顶层改动、非测试函数的装饰器/签名变化,以及 memoized
        # 函数变化都无法保证只影响单个函数,按模块级回退。
        for line in kinds["mod"]:
            if not old_exists:
                break
            if line in old_type_checking_lines:
                continue
            if old_source is not None:
                text = (
                    old_lines[line - 1].strip()
                    if 1 <= line <= len(old_lines) else "")
                if (line not in old_string_lines
                        and (not text or text.startswith("#"))):
                    continue
            mapped_qualname = old_map.get(line)
            test_function = (
                test_file
                and mapped_qualname is not None
                and _is_test_function(mapped_qualname)
            )
            if mapped_qualname is None:
                # 类字面量属性只影响该类及其子类;其余无归属的模块级改动
                # 无法定位影响面,保守升级为模块级回退。
                cls_name = old_class_literal_lines.get(line)
                if cls_name is not None and class_changes is not None:
                    classes.add(cls_name)
                    classes.update(old_class_subclasses.get(cls_name, ()))
                else:
                    module_change = True
            elif not test_function and line in old_decorator_lines:
                module_change = True
            elif not test_function and line in old_signature_lines:
                module_change = True
            if mapped_qualname is not None:
                functions.add(mapped_qualname)
                if mapped_qualname in old_memoized:
                    module_change = True

        if new_changes is None:
            for line in kinds["ins"]:
                inserted_qualname = old_map.get(line)
                if inserted_qualname is not None:
                    functions.add(inserted_qualname)
                    if inserted_qualname in old_memoized:
                        module_change = True
        else:
            added = new_changes.get(path, set())
            if added and parsed_new is not None:
                parsed = parsed_new
                if parsed.syntax_error:
                    module_change = True
                # 新侧同样跳过 TYPE_CHECKING、空白/注释行;新增测试、未遮蔽
                # 旧名字的新私有 helper、嵌套函数只按函数级,其余新增可见
                # 定义或签名/装饰器变化按模块级回退。
                for line in added:
                    if line in parsed.type_checking_lines:
                        continue
                    text = (
                        parsed.source_lines[line - 1].strip()
                        if 1 <= line <= len(parsed.source_lines)
                        else ""
                    )
                    if (line not in parsed.string_lines
                            and (not text or text.startswith("#"))):
                        continue
                    added_qualname = parsed.qualnames.get(line)
                    if added_qualname is None:
                        if test_file and any(
                                (name not in old_test_class_names
                                 and start <= line <= end)
                                or (name in old_test_class_names
                                    and start < line <= end)
                                for name, start, end
                                in parsed.test_class_ranges):
                            continue
                        cls_name = parsed.class_literal_lines.get(line)
                        if cls_name is not None and class_changes is not None:
                            classes.add(cls_name)
                            classes.update(
                                parsed.class_subclasses.get(cls_name, ()))
                            continue
                        module_change = True
                        continue
                    functions.add(added_qualname)
                    is_new_test = (
                        test_file
                        and added_qualname not in old_qualnames
                        and _is_test_function(added_qualname)
                    )
                    is_new_helper = (
                        test_file
                        and added_qualname not in old_qualnames
                        and "<locals>" not in added_qualname
                        and added_qualname in parsed.functions
                        and added_qualname not in parsed.decorated
                    )
                    is_private_non_shadowing = (
                        not test_file
                        and added_qualname not in old_qualnames
                        and "." not in added_qualname
                        and added_qualname.startswith("_")
                        and added_qualname in parsed.functions
                        and added_qualname not in parsed.decorated
                        and added_qualname not in old_loaded_names
                        and added_qualname not in old_defined_names
                    )
                    is_test_function = (
                        test_file and _is_test_function(added_qualname))
                    is_nested_function = (
                        added_qualname in parsed.functions
                        and added_qualname not in parsed.visible_defs
                    )
                    if not is_new_test and not is_nested_function and (
                            added_qualname in old_memoized
                            or added_qualname in parsed.memoized):
                        module_change = True
                    newly_exposed = (
                        added_qualname not in old_qualnames
                        and "<locals>" not in added_qualname
                        and added_qualname in parsed.visible_defs
                        and not is_new_test
                        and not is_new_helper
                        and not is_private_non_shadowing
                    )
                    signature_changed = (
                        line in parsed.signature_lines
                        and added_qualname in old_qualnames
                        and not is_test_function
                        and not is_nested_function
                    )
                    if ((not is_new_test and not is_test_function
                            and not is_nested_function
                            and line in parsed.decorator_lines)
                            or newly_exposed or signature_changed):
                        module_change = True

        if functions:
            function_changes[path] = functions
        if classes and class_changes is not None:
            class_changes[path] = classes
        if module_change:
            module_changes.add(path)

    return function_changes, module_changes
