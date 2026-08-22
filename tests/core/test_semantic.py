from rippletest.core import semantic


def test_semantic_comment_only_change_is_cosmetic():
    old = "def f(x):\n    return x + 1  # add one\n"
    new = "def f(x):\n    return x + 1  # adds one to x\n"
    assert semantic.is_semantic_change(old, new) is False


def test_semantic_docstring_and_format_changes_are_cosmetic():
    old = 'def f(x):\n    """Old doc."""\n    return x+1\n'
    new = 'def f(x):\n    """A much longer, rewritten docstring."""\n    return x + 1\n'
    assert semantic.is_semantic_change(old, new) is False


def test_semantic_blank_line_change_is_cosmetic():
    old = "def f():\n    return 1\ndef g():\n    return 2\n"
    new = "def f():\n    return 1\n\n\ndef g():\n    return 2\n"
    assert semantic.is_semantic_change(old, new) is False


def test_semantic_real_code_change_is_semantic():
    old = "def f(x):\n    return x + 1\n"
    new = "def f(x):\n    return x + 2\n"
    assert semantic.is_semantic_change(old, new) is True


# 取消注释会引入新代码,必须视为语义变更而不是格式变化。
def test_semantic_uncommenting_is_semantic_not_cosmetic():
    old = "def f():\n    # x = compute()\n    return 0\n"
    new = "def f():\n    x = compute()\n    return 0\n"
    assert semantic.is_semantic_change(old, new) is True


# 无法解析的源码保守视为语义变化。
def test_semantic_unparseable_is_conservative():
    assert semantic.is_semantic_change("def f(:\n", "def f():\n    pass\n") is True



# 纯 TYPE_CHECKING 分支和局部类型注解变化视为非语义。
def test_type_only_type_checking_import_is_cosmetic():
    old = ("from typing import TYPE_CHECKING\n"
           "if TYPE_CHECKING:\n    from a import B\n"
           "def f(x):\n    return x\n")
    new = ("from typing import TYPE_CHECKING\n"
           "if TYPE_CHECKING:\n    from a import B\n    from c import D\n"
           "def f(x):\n    return x\n")
    assert semantic.is_semantic_change(old, new) is False


def test_type_only_qualified_type_checking_is_cosmetic():
    old = "import typing\nif typing.TYPE_CHECKING:\n    x = 1\ny = 2\n"
    new = "import typing\nif typing.TYPE_CHECKING:\n    x = 99\ny = 2\n"
    assert semantic.is_semantic_change(old, new) is False


def test_type_only_local_annotation_change_is_cosmetic():
    old = "def f():\n    x: int = 5\n    return x\n"
    new = "def f():\n    x: str = 5\n    return x\n"
    assert semantic.is_semantic_change(old, new) is False


def test_type_only_bare_local_annotation_add_is_cosmetic():
    old = "def f(items):\n    return items\n"
    new = "def f(items):\n    seen: list\n    return items\n"
    assert semantic.is_semantic_change(old, new) is False


# 值变化、dataclass 字段、函数签名、not TYPE_CHECKING 与 else 分支
# 仍影响运行时或元数据,保持语义变更。
def test_type_only_local_value_change_is_still_semantic():
    old = "def f():\n    x: int = 5\n    return x\n"
    new = "def f():\n    x: int = 6\n    return x\n"
    assert semantic.is_semantic_change(old, new) is True


def test_type_only_dataclass_field_change_is_kept_semantic():
    old = ("from dataclasses import dataclass\n@dataclass\n"
           "class C:\n    x: int\n")
    new = ("from dataclasses import dataclass\n@dataclass\n"
           "class C:\n    x: str\n")
    assert semantic.is_semantic_change(old, new) is True


def test_type_only_signature_annotation_change_is_kept_semantic():
    old = "def f(x: int) -> int:\n    return x\n"
    new = "def f(x: str) -> str:\n    return x\n"
    assert semantic.is_semantic_change(old, new) is True


def test_type_only_not_type_checking_branch_is_kept_semantic():
    old = "if not TYPE_CHECKING:\n    x = 1\n"
    new = "if not TYPE_CHECKING:\n    x = 2\n"
    assert semantic.is_semantic_change(old, new) is True


def test_type_only_type_checking_else_branch_is_kept_semantic():
    old = "if TYPE_CHECKING:\n    x = 1\nelse:\n    x = 2\n"
    new = "if TYPE_CHECKING:\n    x = 1\nelse:\n    x = 3\n"
    assert semantic.is_semantic_change(old, new) is True
