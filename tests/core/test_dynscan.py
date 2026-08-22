from rippletest.core import dynscan, select


# 动态调用属性名不是字面量时标记 getattr();字面量和普通同名方法不标记。
def test_dynscan_flags_getattr_by_computed_name():
    src = "import sys\ndef d(a):\n    return getattr(sys, 'x' + a)()\n"
    markers = dynscan.find_markers(src)
    assert any(m.startswith("getattr()") for m in markers)


def test_dynscan_ignores_literal_getattr_and_static_code():
    static = "def f(x):\n    return getattr(x, 'attr')\n"
    assert dynscan.find_markers(static) == []
    assert dynscan.find_markers("def g():\n    return 1 + 1\n") == []


# 仅识别内置 getattr/globals 等调用,不把同名实例方法当作动态反射。
def test_dynscan_ignores_method_named_like_dynamic_builtin():
    src = (
        "class Engine:\n"
        "    def eval(self):\n"
        "        return 1\n\n"
        "def run(engine):\n"
        "    return engine.eval()\n"
    )
    assert dynscan.find_markers(src) == []


# eval 与自定义 __getattr__ 属于动态行为,必须产生 marker。
def test_dynscan_flags_eval_and_dunder_getattr():
    assert dynscan.find_markers("y = eval('1')\n")
    assert dynscan.find_markers("class C:\n    def __getattr__(self, n):\n        return n\n")


def test_dynscan_flags_importlib_import_module():
    assert dynscan.find_markers(
        "import importlib\ndef load(name):\n    return importlib.import_module(name)\n"
    )
    assert dynscan.find_markers(
        "from importlib import import_module\ndef load(name):\n    return import_module(name)\n"
    )


# 文件含动态标记且有函数变更时升级为文件级,并保留 marker 原因。
def test_escalate_widens_dynamic_file_to_file_level():
    func_changes = {"reg.py": {"handle_shout"}}
    dynamic = {"reg.py": ["getattr() @L10"]}
    module_files, escalated = select.escalate_dynamic(func_changes, set(), dynamic)
    assert module_files == {"reg.py"}
    assert escalated == {"reg.py": ["getattr() @L10"]}


def test_escalate_leaves_static_file_method_level():
    func_changes = {"calc.py": {"mul"}}
    module_files, escalated = select.escalate_dynamic(func_changes, set(), {})
    assert module_files == set()
    assert escalated == {}


def test_computed_global_names_are_flagged():
    source = "def inspect_names():\n    return globals()['value']\n"
    markers = dynscan.find_markers(source)
    assert any("globals" in entry for entry in markers)


def test_local_namespace_lookup_is_flagged():
    source = "def snapshot():\n    return locals()\n"
    markers = dynscan.find_markers(source)
    assert any("locals" in entry for entry in markers)


def test_plain_arithmetic_has_no_dynamic_markers():
    source = "def combine(x, y):\n    return x + y\n"
    assert dynscan.find_markers(source) == []
