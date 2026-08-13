import ast


# 静态标记可能绕过导入/调用图谱的反射用法:eval/exec/__import__/
# globals/locals、import_module,getattr/setattr/delattr(第二参数非字面量
# 时无法确定属性名)以及 __getattr__/__getattribute__;保留行号以便回退。
class _DynamicCallFinder(ast.NodeVisitor):
    BUILTINS = frozenset({"eval", "exec", "__import__", "globals", "locals"})
    ATTRIBUTE_BUILTINS = frozenset({"getattr", "setattr", "delattr"})
    MAGIC_METHODS = frozenset({"__getattr__", "__getattribute__"})

    def __init__(self) -> None:
        self.markers: set[str] = set()

    def visit_Call(self, node: ast.Call) -> None:
        callee = node.func
        name = None
        attribute_style = False
        if isinstance(callee, ast.Name):
            name = callee.id
        elif isinstance(callee, ast.Attribute):
            name = callee.attr
            attribute_style = True
        if name in self.ATTRIBUTE_BUILTINS:
            literal_second = (
                len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
            )
            if not literal_second:
                self.markers.add(f"{name}() @L{node.lineno}")
        elif name in self.BUILTINS and not attribute_style:
            self.markers.add(f"{name}() @L{node.lineno}")
        elif name == "import_module":
            self.markers.add(f"import_module() @L{node.lineno}")
        self.generic_visit(node)

    def _visit_definition(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> None:
        if node.name in self.MAGIC_METHODS:
            self.markers.add(f"{node.name} @L{node.lineno}")
        self.generic_visit(node)

    visit_FunctionDef = _visit_definition
    visit_AsyncFunctionDef = _visit_definition


# 解析失败返回空列表,由调用方结合源码可解析性决定是否需要文件级回退。
def find_markers(source: str, tree: ast.AST | None = None) -> list[str]:
    try:
        parsed = tree if tree is not None else ast.parse(source)
    except SyntaxError:
        return []
    finder = _DynamicCallFinder()
    finder.visit(parsed)
    return sorted(finder.markers)
