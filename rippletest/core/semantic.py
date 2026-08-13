import ast

from rippletest.core.astmap import is_docstring_stmt, is_type_checking_guard


class _DocstringRemover(ast.NodeTransformer):
    def _strip_scope(self, node):
        # 只剥离作用域首条 docstring 语句;若主体只剩它,用 Pass 占位保持
        # 合法的 body 结构供后续 AST 比较。
        body = node.body
        if body and is_docstring_stmt(body[0]):
            node.body = body[1:] or [ast.Pass()]
        return self.generic_visit(node)

    visit_Module = _strip_scope
    visit_FunctionDef = _strip_scope
    visit_AsyncFunctionDef = _strip_scope
    visit_ClassDef = _strip_scope


def _strip_docstrings(tree: ast.AST) -> ast.AST:
    return _DocstringRemover().visit(tree)


class _TypeOnlyRewriter(ast.NodeTransformer):
    def __init__(self) -> None:
        self._inside_function = 0
        self._loaded_frames: list[set[str]] = []

    def visit_If(self, node: ast.If) -> ast.AST:
        # TYPE_CHECKING 分支只对类型检查器可见;体替换为 Pass,但 orelse
        # 可能含运行期分支,仍需继续遍历。
        if is_type_checking_guard(node.test):
            node.body = [ast.Pass()]
            node.orelse = [self.visit(statement) for statement in node.orelse]
            return node
        return self.generic_visit(node)

    def _rewrite_function(self, node: ast.AST) -> ast.AST:
        references = {
            child.id
            for child in ast.walk(node)
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load)
        }
        # 进入函数作用域后记录函数体读取的名字,供 visit_AnnAssign 判断
        # 被后续引用的局部裸注解是保留占位还是直接移除。
        self._inside_function += 1
        self._loaded_frames.append(references)
        self.generic_visit(node)
        self._loaded_frames.pop()
        self._inside_function -= 1
        return node

    visit_FunctionDef = _rewrite_function
    visit_AsyncFunctionDef = _rewrite_function

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST:
        # 类/模块级注解可能进入 __annotations__ 或被框架读取,不属于可忽略的
        # 函数局部注解;遍历类体时重置函数深度。
        outer_depth = self._inside_function
        self._inside_function = 0
        self.generic_visit(node)
        self._inside_function = outer_depth
        return node

    def visit_AnnAssign(self, node: ast.AnnAssign):
        # 函数局部注解本身不参与运行期求值:带值声明降级为普通赋值以保留
        # 初始化副作用;裸声明在后续仍引用该名字或目标不是简单名时保留
        # 去注解占位,否则删除。
        if self._inside_function <= 0:
            return node
        if node.value is not None:
            return ast.Assign(targets=[node.target], value=node.value)
        referenced = (
            isinstance(node.target, ast.Name)
            and bool(self._loaded_frames)
            and node.target.id in self._loaded_frames[-1]
        )
        if referenced or not isinstance(node.target, ast.Name):
            return ast.AnnAssign(
                target=node.target,
                annotation=ast.Constant(value=None),
                value=None,
                simple=node.simple,
            )
        return None


def _strip_type_only_constructs(tree: ast.AST) -> ast.AST:
    return _TypeOnlyRewriter().visit(tree)


def is_semantic_change(old_src: str, new_src: str) -> bool:
    if old_src == new_src:
        return False
    # 先剥离 docstring 与可证明无语义影响的类型结构再比较 AST;语法错误
    # 按语义变更处理(fail-closed)。
    try:
        old_tree = ast.parse(old_src)
        new_tree = ast.parse(new_src)
    except SyntaxError:
        return True
    for tree in (old_tree, new_tree):
        _strip_docstrings(tree)
        _strip_type_only_constructs(tree)
    return ast.dump(old_tree) != ast.dump(new_tree)
