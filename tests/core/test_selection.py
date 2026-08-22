import os
import subprocess

from rippletest.core import astmap, diff, resolve, select

SOURCE = '''\
import os


CONST = 1


def top():
    return CONST


class Calc:
    def add(self, a, b):
        return a + b

    @staticmethod
    def helper():
        x = 1
        return x
'''


def test_qualname_module_level_lines_absent():
    m = astmap.qualnames_by_line(SOURCE)
    assert 1 not in m
    assert 4 not in m


def test_qualname_function_and_method():
    m = astmap.qualnames_by_line(SOURCE)
    assert m[8] == "top"
    assert m[13] == "Calc.add"
    assert m[17] == "Calc.helper"
    assert m[18] == "Calc.helper"


def test_qualname_decorator_belongs_to_function():
    m = astmap.qualnames_by_line(SOURCE)
    assert m[16] == "Calc.helper"


MAP = {
    "t_add": {"calc.py": {"add"}, "test_calc.py": {"t_add"}},
    "t_mul": {"calc.py": {"mul"}, "test_calc.py": {"t_mul"}},
}


def test_select_function_hit():
    sel = select.select_tests(MAP, {"calc.py": {"mul"}}, set(), {"t_add", "t_mul"})
    assert set(sel) == {"t_mul"}


def test_select_module_fallback_runs_all_touching_file():
    sel = select.select_tests(MAP, {}, {"calc.py"}, {"t_add", "t_mul"})
    assert set(sel) == {"t_add", "t_mul"}


def test_select_new_test_always_runs():
    sel = select.select_tests(MAP, {}, set(), {"t_add", "t_mul", "t_brand_new"})
    assert set(sel) == {"t_brand_new"}


def test_select_unrelated_change_runs_nothing():
    sel = select.select_tests(MAP, {"calc.py": {"sub"}}, set(), {"t_add", "t_mul"})
    assert sel == {}


READS = {
    "t_tax": {"tax.json"},
    "t_other": {"other.yaml"},
}


# 数据依赖只命中记录了读取该文件的测试;未被任何测试读取的文件变化不选测试。
def test_select_data_dep_picks_only_readers():
    sel = select.select_tests(
        {"t_tax": {}, "t_other": {}}, {}, set(), {"t_tax", "t_other"},
        data_changes={"tax.json"}, reads=READS,
    )
    assert set(sel) == {"t_tax"}
    assert sel["t_tax"] == "reads tax.json"


def test_select_unread_data_file_runs_nothing():
    sel = select.select_tests(
        {"t_tax": {}, "t_other": {}}, {}, set(), {"t_tax", "t_other"},
        data_changes={"nobody_reads_this.json"}, reads=READS,
    )
    assert sel == {}


def test_diff_marks_binary_file_changes():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        root = str(d)
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        path = os.path.join(root, "data.bin")
        with open(path, "wb") as fh:
            fh.write(b"\x00\x01")
        subprocess.run(["git", "add", "-A"], cwd=root, check=True)
        subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-qm", "base"],
            cwd=root, check=True)
        with open(path, "wb") as fh:
            fh.write(b"\x00\x02")
        old_side, new_side = diff.diff_lines("HEAD", cwd=root)
    assert "data.bin" in old_side
    assert old_side["data.bin"] == {"mod": set(), "ins": set()}
    assert "data.bin" in new_side


# 显式固定 git 配置,验证 diff 解析不受用户全局前缀/外部 diff 设置影响。
def test_diff_ignores_user_gitconfig_prefix_and_external_diff(
        tmp_path, monkeypatch):
    root = str(tmp_path / "repo")
    os.makedirs(root)
    with open(os.path.join(root, "calc.py"), "w", encoding="utf-8") as fh:
        fh.write("def f():\n    return 1\n")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-qm", "base"],
        cwd=root, check=True,
    )
    with open(os.path.join(root, "calc.py"), "w", encoding="utf-8") as fh:
        fh.write("def f():\n    return 2\n")
    config = tmp_path / "gitconfig"
    config.write_text(
        "[diff]\n"
        "  noprefix = true\n"
        "  mnemonicPrefix = true\n"
        "  external = false\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    old_side, new_side = diff.diff_lines("HEAD", cwd=root)
    assert "calc.py" in old_side
    assert old_side["calc.py"]["mod"] == {2}
    assert new_side["calc.py"] == {2}


# 仓库外读取无法可靠归属到具体测试,保守选中全部测试并记录原因。
def test_select_outside_read_runs_all_tests():
    sel = select.select_tests(
        {"t_tax": {}, "t_other": {}}, {}, set(), {"t_tax", "t_other"},
        data_changes={"settings.json"}, reads=READS,
        outside_reads={"settings.json"},
    )
    assert set(sel) == {"t_tax", "t_other"}
    assert "read at import time" in sel["t_tax"]



FUNCMAPS = {"calc.py": {12: "mul", 13: "mul"}}


# ref 无法解析但存在烘焙 funcmap 时直接按行映射函数,避免无谓调用 git。
def test_resolve_uses_baked_funcmaps_without_git():
    changes = {"calc.py": {"mod": {13}, "ins": set()}}
    fc, mf = resolve.changed_functions(
        changes, ref="deadbeef", cwd="/no/such/dir", funcmaps=FUNCMAPS)
    assert fc == {"calc.py": {"mul"}}
    assert mf == set()


def test_resolve_baked_module_level_mod_falls_back_to_file():
    changes = {"calc.py": {"mod": {1}, "ins": set()}}
    fc, mf = resolve.changed_functions(
        changes, ref="deadbeef", cwd="/no/such/dir", funcmaps=FUNCMAPS)
    assert fc == {}
    assert mf == {"calc.py"}


def test_resolve_pure_insertion_uses_new_side_mapping(tmp_path):
    (tmp_path / "calc.py").write_text(
        "def a():\n    x = 1\n    return x\n\n"
        "def b():\n    return 2\n",
        encoding="utf-8",
    )
    old_map = {
        1: "a", 2: "a", 3: "a",
        5: "b", 6: "b",
    }
    fc, mf = resolve.changed_functions(
        {"calc.py": {"mod": set(), "ins": {2, 3}}},
        ref="deadbeef",
        cwd=str(tmp_path),
        funcmaps={"calc.py": old_map},
        new_changes={"calc.py": {2}},
    )
    assert fc == {"calc.py": {"a"}}
    assert mf == set()


def test_resolve_changed_memoized_function_falls_back_to_module(tmp_path):
    for decorator in (
        "@lru_cache(maxsize=None)",
        "@cache()",
        "@functools.lru_cache",
        "@cached_property",
    ):
        old = (
            "from functools import lru_cache, cache, cached_property\n\n"
            f"{decorator}\n"
            "def cached_fn(x):\n"
            "    return x + 1\n"
        )
        new = old.replace("return x + 1", "return x + 2")
        (tmp_path / "mod.py").write_text(new, encoding="utf-8")
        funcmap = astmap.qualnames_by_line(old)
        fc, mf = resolve.changed_functions(
            {"mod.py": {"mod": {5}, "ins": set()}},
            ref="deadbeef",
            cwd=str(tmp_path),
            funcmaps={"mod.py": funcmap},
            sources={"mod.py": (old, new)},
        )
        assert fc == {"mod.py": {"cached_fn"}}
        assert mf == {"mod.py"}, decorator


def test_resolve_changed_uncached_function_stays_method_level(tmp_path):
    old = "def plain(x):\n    return x + 1\n"
    new = old.replace("x + 1", "x + 2")
    (tmp_path / "mod.py").write_text(new, encoding="utf-8")
    fc, mf = resolve.changed_functions(
        {"mod.py": {"mod": {2}, "ins": set()}},
        ref="deadbeef",
        cwd=str(tmp_path),
        funcmaps={"mod.py": astmap.qualnames_by_line(old)},
        sources={"mod.py": (old, new)},
    )
    assert fc == {"mod.py": {"plain"}}
    assert mf == set()


def test_resolve_new_file_is_module_level(tmp_path):
    (tmp_path / "newmod.py").write_text(
        "def fresh():\n    return 1\n", encoding="utf-8")
    fc, mf = resolve.changed_functions(
        {"newmod.py": {"mod": set(), "ins": {1, 2}}},
        ref="deadbeef",
        cwd=str(tmp_path),
        funcmaps={},
        new_changes={"newmod.py": {1, 2}},
    )
    assert "newmod.py" in mf
    assert "fresh" in fc.get("newmod.py", set())
