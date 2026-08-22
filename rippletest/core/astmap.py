import ast
from collections.abc import Iterable, Iterator, Sequence

from rippletest.io import read_python_source

_SCOPE_NODES = (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
_FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)


def iter_qualified_nodes(
    tree: ast.AST,
    *,
    kinds: tuple[type[ast.AST], ...] = _SCOPE_NODES,
    descend_wrappers: bool = True,
) -> Iterator[tuple[ast.AST, str]]:
    # qualname 按嵌套 Class/Function 用 '.' 拼接;descend_wrappers=False 只沿
    # 作用域体的直接子项查找,不进入 if/try 等包装语句内的定义。
    def walk(node: ast.AST, prefix: str) -> Iterator[tuple[ast.AST, str]]:
        if descend_wrappers:
            children: Iterable[ast.AST] = ast.iter_child_nodes(node)
        else:
            children = getattr(node, "body", ()) or ()
        for child in children:
            if isinstance(child, _SCOPE_NODES):
                qualname = f"{prefix}.{child.name}" if prefix else child.name
                if isinstance(child, kinds):
                    yield child, qualname
                yield from walk(child, qualname)
            elif descend_wrappers:
                yield from walk(child, prefix)

    yield from walk(tree, "")


def find_qualified_node(
    tree: ast.AST,
    qualname: str,
    *,
    kinds: tuple[type[ast.AST], ...] = _SCOPE_NODES,
    descend_wrappers: bool = True,
) -> tuple[ast.AST, str] | None:
    for node, found_qualname in iter_qualified_nodes(
            tree, kinds=kinds, descend_wrappers=descend_wrappers):
        if found_qualname == qualname:
            return node, found_qualname
    return None


def safe_unparse(node: ast.AST | None) -> str | None:
    if node is None:
        return None
    try:
        return ast.unparse(node)
    except Exception:  # noqa: BLE001
        return None


def function_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
    args_str = safe_unparse(node.args) or "..."
    ret = safe_unparse(node.returns)
    ret_str = f" -> {ret}" if ret is not None else ""
    return f"{prefix}{node.name}({args_str}){ret_str}"


# 把每个行号映射到最内层函数 qualname;body_only 跳过装饰器和签名行,
# 供 import-time/行覆盖归属使用,全量映射则从装饰器行覆盖到 end_lineno。
def _build_line_map(
    source: str,
    *,
    body_only: bool,
    tree: ast.AST | None = None,
) -> dict[int, str]:
    parsed = tree if tree is not None else ast.parse(source)
    mapping: dict[int, str] = {}
    for node, qualname in iter_qualified_nodes(parsed, kinds=_FUNCTION_NODES):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        lineno = node.lineno
        end = node.end_lineno or lineno
        if body_only:
            body = node.body
            first_body = body[0].lineno if body else lineno
            start = max(lineno, first_body)
        else:
            decorators = node.decorator_list
            start = min([lineno, *(item.lineno for item in decorators)])
        for line_number in range(start, end + 1):
            mapping[line_number] = qualname
    return mapping


def qualnames_by_line(
    source: str,
    *,
    tree: ast.AST | None = None,
) -> dict[int, str]:
    return _build_line_map(source, body_only=False, tree=tree)


def body_qualnames_by_line(
    source: str,
    *,
    tree: ast.AST | None = None,
) -> dict[int, str]:
    return _build_line_map(source, body_only=True, tree=tree)


def qualnames_from_file(path: str) -> dict[int, str]:
    return qualnames_by_line(read_python_source(path))


def top_level_function_names(source: str) -> list[str]:
    tree = ast.parse(source)
    return [
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


# include_methods 时返回 pytest 风格的 Class::test_x,顶层函数只返回函数名。
def test_function_names(
    source: str,
    *,
    include_methods: bool = False,
) -> set[str]:
    tree = ast.parse(source)
    found: set[str] = set()
    for node in tree.body:
        if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name.startswith("test_")):
            found.add(node.name)
        elif include_methods and isinstance(node, ast.ClassDef):
            for child in node.body:
                if (isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and child.name.startswith("test_")):
                    found.add(f"{node.name}::{child.name}")
    return found


_TRY_NODES = (ast.Try,) + (
    (ast.TryStar,) if hasattr(ast, "TryStar") else ())
_HEADER_NODES = (
    ast.If, ast.While, ast.For, ast.AsyncFor,
    ast.With, ast.AsyncWith,
)


def is_type_checking_guard(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id == "TYPE_CHECKING"
    if isinstance(node, ast.Attribute):
        return node.attr == "TYPE_CHECKING"
    return False


def is_docstring_stmt(stmt: ast.AST) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


# 为 changed-line 记账生成语句级 span:start 行 -> (start, end, 所在函数);
# 复合语句只把 header(行号到首条子语句前一行)作为独立 span,主体递归拆分;
# TYPE_CHECKING 只走 else 分支,docstring 与无值 AnnAssign 视为非执行语句跳过。
class _StatementSpanBuilder:
    def __init__(self) -> None:
        self.spans: dict[int, tuple[int, int, str]] = {}

    def emit(self, start: int, end: int, qualname: str) -> None:
        self.spans[start] = (start, max(end, start), qualname)

    @staticmethod
    def header_end(node: ast.AST, body: Sequence[ast.AST]) -> int:
        # 用首条子语句行号 - 1 界定多行 header;body 为空时退回 end_lineno/当前行。
        first: int | None = None
        if body:
            first = getattr(body[0], "lineno", None)
            if first is None and hasattr(body[0], "pattern"):
                first = getattr(body[0].pattern, "lineno", None)
        lineno: int = getattr(node, "lineno", 1)
        if first is None:
            end_lineno = getattr(node, "end_lineno", None)
            first = end_lineno if isinstance(end_lineno, int) else lineno
        return first - 1 if first > lineno else lineno

    def visit_block(self, statements: Iterable[ast.stmt], qualname: str) -> None:
        for index, statement in enumerate(statements):
            if index == 0 and is_docstring_stmt(statement):
                continue
            self.visit_statement(statement, qualname)

    # match_case 头部 span 从 pattern 所在行开始，到 body 首行前结束(包含
    # guard 行)；body 为空或与 header 同行时退化为单行 span。
    def visit_case(self, case: ast.match_case, qualname: str) -> None:
        start = getattr(case.pattern, "lineno", None)
        if start is None:
            start = getattr(case, "lineno", None)
        if start is None:
            first = case.body[0].lineno if case.body else 1
            start = max(1, first - 1)
        if case.guard is not None:
            start = min(start, case.guard.lineno)
        first = case.body[0].lineno if case.body else start
        end = first - 1 if first > start else start
        self.emit(start, end, qualname)
        self.visit_block(case.body, qualname)

    def visit_handler(self, handler: ast.ExceptHandler,
                      qualname: str) -> None:
        self.emit(
            handler.lineno,
            self.header_end(handler, handler.body),
            qualname,
        )
        self.visit_block(handler.body, qualname)

    def visit_statement(self, statement: ast.stmt, qualname: str) -> None:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
            child_qual = (
                qualname + "." + statement.name if qualname else statement.name
            )
            self.visit_block(statement.body, child_qual)
            return
        if isinstance(statement, ast.ClassDef):
            nested_qual = (
                qualname + "." + statement.name if qualname else statement.name
            )
            for member in statement.body:
                if isinstance(member, (
                        ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    self.visit_statement(member, nested_qual)
            return
        if isinstance(statement, ast.If):
            # TYPE_CHECKING 分支运行时不执行,只继续扫描 else 分支。
            if is_type_checking_guard(statement.test):
                self.visit_block(statement.orelse, qualname)
                return
            self.emit(
                statement.lineno,
                self.header_end(statement, statement.body),
                qualname,
            )
            self.visit_block(statement.body, qualname)
            self.visit_block(statement.orelse, qualname)
            return
        if isinstance(statement, ast.Match):
            self.emit(
                statement.lineno,
                self.header_end(statement, statement.cases),
                qualname,
            )
            for case in statement.cases:
                self.visit_case(case, qualname)
            return
        if isinstance(statement, _TRY_NODES):
            self.visit_block(statement.body, qualname)
            for handler in statement.handlers:
                self.visit_handler(handler, qualname)
            self.visit_block(statement.orelse, qualname)
            self.visit_block(statement.finalbody, qualname)
            return
        if isinstance(statement, _HEADER_NODES):
            self.emit(
                statement.lineno,
                self.header_end(statement, statement.body),
                qualname,
            )
            self.visit_block(statement.body, qualname)
            if isinstance(statement, (ast.While, ast.For, ast.AsyncFor)):
                self.visit_block(statement.orelse, qualname)
            return
        if isinstance(statement, ast.AnnAssign) and statement.value is None:
            return
        if isinstance(statement, ast.Expr) and is_docstring_stmt(statement):
            return
        start = statement.lineno
        end = getattr(statement, "end_lineno", None) or start
        self.emit(start, end, qualname)

    def scan_scope(self, node: ast.AST, stack: list[str]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                self.scan_scope(child, [*stack, child.name])
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qualname = ".".join([*stack, child.name])
                self.visit_block(child.body, qualname)
            else:
                self.scan_scope(child, stack)


def body_stmt_spans(
    source: str,
    *,
    tree: ast.AST | None = None,
) -> dict[int, tuple[int, int, str]]:
    tree = tree if tree is not None else ast.parse(source)
    builder = _StatementSpanBuilder()
    builder.scan_scope(tree, [])
    return builder.spans
