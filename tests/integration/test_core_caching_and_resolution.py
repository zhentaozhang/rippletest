import os

from rippletest.core import imports, pipeline, resolve, select
from rippletest.probe import operators
from rippletest.triage.agent._seed_source import reaching_slice_summary
from tests.helpers import commit, git, write


# TYPE_CHECKING 块只影响类型检查,其增删不应导致测试选择升级或语义变化。
def test_resolve_ignores_type_checking_lines(tmp_path):
    root = str(tmp_path / "repo")
    write(root, {
        "mod.py": (
            "from __future__ import annotations\n"
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from pathlib import Path\n\n"
            "def compute(x: int) -> int:\n"
            "    return x + 1\n"
        ),
    })
    git(root, "init", "-q")
    base = commit(root, "base")
    write(root, {
        "mod.py": (
            "from __future__ import annotations\n"
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from decimal import Decimal\n"
            "    from pathlib import Path\n\n"
            "def compute(x: int) -> int:\n"
            "    return x + 2\n"
        ),
    })
    from rippletest.core import diff
    old_c, new_c = diff.diff_lines(base, cwd=root)
    fn_changes, mod_changes = resolve.changed_functions(
        old_c, base, root, new_changes=new_c)
    assert fn_changes == {"mod.py": {"compute"}}
    assert mod_changes == set()


# 开启 PEP 563 后注解仍参与运行时类型信息,注解变更必须升级为语义变化。
def test_resolve_escalates_pep563_annotation_changes(tmp_path):
    root = str(tmp_path / "repo")
    write(root, {
        "mod.py": (
            "from __future__ import annotations\n\n"
            "def compute(x: int) -> int:\n"
            "    return x + 1\n"
        ),
    })
    git(root, "init", "-q")
    base = commit(root, "base")
    write(root, {
        "mod.py": (
            "from __future__ import annotations\n\n"
            "def compute(x: int | float) -> int | float:\n"
            "    return x + 1\n"
        ),
    })
    from rippletest.core import diff
    old_c, new_c = diff.diff_lines(base, cwd=root)
    fn_changes, mod_changes = resolve.changed_functions(
        old_c, base, root, new_changes=new_c)
    assert fn_changes == {"mod.py": {"compute"}}
    assert mod_changes == {"mod.py"}


# 私有 helper 改动仅在名字遮蔽公开符号时才升级,普通私有 helper 可豁免。
def test_resolve_exempts_non_shadowing_private_helper_but_escalates_shadow(tmp_path):
    root = str(tmp_path / "repo")
    write(root, {
        "mod.py": (
            "def public(x):\n"
            "    return len(x)\n"
        ),
    })
    git(root, "init", "-q")
    base = commit(root, "base")
    write(root, {
        "mod.py": (
            "def _new_private(v):\n"
            "    return v * 2\n\n"
            "def public(x):\n"
            "    return _new_private(len(x))\n"
        ),
    })
    from rippletest.core import diff
    old_c, new_c = diff.diff_lines(base, cwd=root)
    fn_changes, mod_changes = resolve.changed_functions(
        old_c, base, root, new_changes=new_c)
    assert "public" in fn_changes["mod.py"]
    assert mod_changes == set()

    write(root, {
        "mod.py": (
            "def _shadow():\n"
            "    return 1\n\n"
            "def len(x):\n"
            "    return 99\n\n"
            "def public(x):\n"
            "    return len(x)\n"
        ),
    })
    old_c2, new_c2 = diff.diff_lines(base, cwd=root)
    _, mod_changes2 = resolve.changed_functions(
        old_c2, base, root, new_changes=new_c2)
    assert "mod.py" in mod_changes2


# 类字面属性变更映射到引用它的测试类方法;已存在测试类方法需被正确匹配。
def test_resolve_class_literal_attr_and_existing_test_class_method(tmp_path):
    root = str(tmp_path / "repo")
    write(root, {
        "fields.py": (
            "class BaseField:\n"
            "    errors = {'a': 'err'}\n"
            "    def run(self):\n"
            "        return 1\n\n"
            "class SubField(BaseField):\n"
            "    def sub(self):\n"
            "        return 2\n\n"
            "class OtherField:\n"
            "    def other(self):\n"
            "        return 3\n"
        ),
        "test_fields.py": (
            "class TestFields:\n"
            "    def test_one(self):\n"
            "        assert True\n"
        ),
    })
    git(root, "init", "-q")
    base = commit(root, "base")
    write(root, {
        "fields.py": (
            "class BaseField:\n"
            "    errors = {'a': 'err', 'b': 'new'}\n"
            "    def run(self):\n"
            "        return 1\n\n"
            "class SubField(BaseField):\n"
            "    def sub(self):\n"
            "        return 2\n\n"
            "class OtherField:\n"
            "    def other(self):\n"
            "        return 3\n"
        ),
        "test_fields.py": (
            "class TestFields:\n"
            "    def test_one(self):\n"
            "        assert True\n\n"
            "    def test_two(self):\n"
            "        assert True\n"
        ),
    })
    from rippletest.core import diff
    old_c, new_c = diff.diff_lines(base, cwd=root)
    cls_changes: dict[str, set[str]] = {}
    _, mod_changes = resolve.changed_functions(
        old_c, base, root, new_changes=new_c, class_changes=cls_changes)
    assert mod_changes == set()
    assert cls_changes == {"fields.py": {"BaseField", "SubField"}}


# 符号 importer 追踪需穿透 __init__.py 的 re-export/__all__ 桶文件找到真实测试。
def test_symbol_importers_penetrates_barrel_init(tmp_path):
    root = str(tmp_path / "repo")
    write(root, {
        "pkg/__init__.py": (
            "from pkg.fields import TimeDelta, String\n"
            "__all__ = ['TimeDelta', 'String']\n"
        ),
        "pkg/fields.py": (
            "class TimeDelta:\n    pass\n\n"
            "class String:\n    pass\n"
        ),
        "test_td.py": "from pkg import TimeDelta\ndef test_a(): pass\n",
        "test_str.py": "from pkg import String\ndef test_b(): pass\n",
        "test_all.py": "import pkg\ndef test_c(): pass\n",
    })
    matched = imports.tests_importing_symbols(
        root,
        {"test_td.py", "test_str.py", "test_all.py"},
        {"pkg/fields.py": {"TimeDelta"}},
    )
    assert "pkg/fields.py" in matched.get("test_td.py", set())
    assert "pkg/fields.py" in matched.get("test_all.py", set())
    assert "pkg/fields.py" not in matched.get("test_str.py", set())


# select_tests 通过 funcmaps 倒排索引按类方法全名精确命中测试。
def test_select_tests_inverted_index_and_class_changes():
    map_tests = {
        "test_a.py::test_td": {"fields.py": {"TimeDelta.deserialize"}},
        "test_b.py::test_str": {"fields.py": {"String.deserialize"}},
    }
    selected = select.select_tests(
        map_tests,
        func_changes={},
        module_files=set(),
        all_nodeids=set(map_tests),
        class_changes={"fields.py": {"TimeDelta"}},
    )
    assert set(selected) == {"test_a.py::test_td"}


# map 干净且无 import-time 相关变化时,plan_run 复用 map 中已收集 nodeid,
# 跳过 collect-only 以降低运行开销。
def test_plan_run_skips_full_collect_when_map_clean(tmp_path, monkeypatch):
    root = str(tmp_path / "repo")
    write(root, {
        "calc.py": "def add(a, b):\n    return a + b\n",
        "test_calc.py": "from calc import add\ndef test_add():\n    assert add(1, 2) == 3\n",
    })
    git(root, "init", "-q")
    base = commit(root, "base")
    write(root, {"calc.py": "def add(a, b):\n    return a + b + 0\n"})
    ripple_map = {
        "ref": base,
        "dirty": False,
        "source": ".",
        "tests": {"test_calc.py::test_add": {"calc.py": {"add"}}},
        "funcmaps": {"calc.py": {1: "add", 2: "add"}},
        "import_time": {},
        "reads": {},
        "outside_reads": [],
        "dynamic": {},
        "durations": {"test_calc.py::test_add": 0.01},
    }

    def fail_full_collect(*args, **kwargs):
        raise AssertionError("full collect_suite should not be called")

    monkeypatch.setattr(pipeline.selection_api, "collect_suite", fail_full_collect)
    outcome = pipeline.plan_run(root, ripple_map, pipeline.RunRequest())
    assert outcome.error is None
    assert outcome.selected is not None
    assert "test_calc.py::test_add" in outcome.selected


# 参数化列表由 import-time helper 计算时,helper 变更必须触发重新收集。
def test_plan_run_recollects_when_import_time_changes_params(tmp_path):
    from rippletest.core import store
    from rippletest.recording.record import record_map

    root = str(tmp_path / "repo")
    write(root, {
        "cases_a.py": "def get_cases():\n    return [1, 2]\n",
        "test_cases_a.py": (
            "import pytest\nfrom cases_a import get_cases\n\n"
            "@pytest.mark.parametrize('c', get_cases())\n"
            "def test_c(c):\n    assert c > 0\n"
        ),
    })
    git(root, "init", "-q")
    commit(root, "base")
    assert record_map(root).exit_code == 0
    ripple_map = store.load_map(root)
    write(root, {"cases_a.py": "def get_cases():\n    return [1, 2, 3]\n"})
    outcome = pipeline.plan_run(
        root, ripple_map, pipeline.RunRequest(list_only=True))
    assert outcome.error is None
    assert "test_cases_a.py::test_c[3]" in outcome.all_nodeids


# 类字面量作为 parametrize 来源变更时,同样必须重新收集参数化 nodeid。
def test_plan_run_recollects_when_class_literal_changes_params(tmp_path):
    from rippletest.core import store
    from rippletest.recording.record import record_map

    root = str(tmp_path / "repo")
    write(root, {
        "cases_b.py": "class CasesB:\n    ITEMS = [1, 2]\n",
        "test_cases_b.py": (
            "import pytest\nfrom cases_b import CasesB\n\n"
            "@pytest.mark.parametrize('c', CasesB.ITEMS)\n"
            "def test_c(c):\n    assert c > 0\n"
        ),
    })
    git(root, "init", "-q")
    commit(root, "base")
    assert record_map(root).exit_code == 0
    ripple_map = store.load_map(root)
    write(root, {"cases_b.py": "class CasesB:\n    ITEMS = [1, 2, 3]\n"})
    outcome = pipeline.plan_run(
        root, ripple_map, pipeline.RunRequest(list_only=True))
    assert outcome.error is None
    assert "test_cases_b.py::test_c[3]" in outcome.all_nodeids


# 代码等价需忽略行号/文件名差异,但 return 1 与 return True 仍不等价。
def test_bytecode_equivalence():
    c1 = compile("def f():\n    return 1\n", "a.py", "exec")
    c2 = compile("\n\ndef f():\n    return 1\n", "b.py", "exec")
    c3 = compile("def f():\n    return True\n", "a.py", "exec")
    assert operators._normalized_code_key(c1) == operators._normalized_code_key(c2)
    assert operators._normalized_code_key(c1) != operators._normalized_code_key(c3)


# reaching slice 摘要需保留条件 guard 与局部 defs,供 triage seed context 理解语义。
def test_reaching_slice_summary_extracts_guards_and_defs(tmp_path):
    root = str(tmp_path / "repo")
    write(root, {
        "calc.py": (
            "def price(qty, vip):\n"
            "    base = qty * 10\n"
            "    if vip:\n"
            "        if qty >= 5:\n"
            "            return base - 20\n"
            "    return base\n"
        ),
    })
    summary = reaching_slice_summary(root, "calc.py", "price", 5)
    assert "L2: base = qty * 10" in summary
    assert "L3: if vip" in summary
    assert "L4: if qty >= 5" in summary



# funcmaps 的 RLE 编解码需无损往返稀疏与长连续映射,并支持延迟解码。
def test_rle_funcmaps_roundtrip_and_lazy_decode(tmp_path):
    from rippletest.core import map_codec, map_schema, store

    root = str(tmp_path / "repo")
    write(root, {"a.py": "def f():\n    return 1\n"})
    git(root, "init", "-q")
    sha = commit(root, "base")
    raw_funcmaps = {
        "a.py": {1: "f", 2: "f", 3: "f", 10: "g", 11: "g"},
        "b.py": dict.fromkeys(range(1, 201), "big"),
    }
    store.save_map(
        root,
        {"test_a.py::test_f": {"a.py": {"f"}}},
        ref=sha,
        extras=map_codec.MapExtras(funcmaps=raw_funcmaps),
    )
    import json
    with open(store.map_path(root), encoding="utf-8") as fh:
        raw_doc = json.load(fh)
    assert raw_doc["funcmaps"]["a.py"] == [[1, 3, "f"], [10, 11, "g"]]
    assert raw_doc["funcmaps"]["b.py"] == [[1, 200, "big"]]

    loaded = store.load_map(root)
    fmaps = loaded["funcmaps"]
    assert "a.py" in fmaps and "b.py" in fmaps
    assert fmaps["a.py"][2] == "f"
    assert fmaps["a.py"][11] == "g"
    assert "b.py" not in fmaps._cache
    assert fmaps["b.py"][150] == "big"

    legacy = dict(raw_doc)
    legacy["funcmaps"] = {"a.py": {"1": "f", "2": "f"}}
    from rippletest.core import provenance
    legacy = provenance.with_checksum(legacy)
    validated = map_schema.validate_map_payload(legacy)
    decoded = map_codec.decode_map_payload(validated)
    assert decoded["funcmaps"]["a.py"] == {1: "f", 2: "f"}


# 持久化 import index 命中时不再重新解析源码 AST。
def test_persistent_import_index_avoids_reparse(tmp_path, monkeypatch):
    import os

    root = str(tmp_path / "repo")
    write(root, {
        "pkg/__init__.py": "from .core import Val\n",
        "pkg/core.py": "class Val:\n    X = 1\n",
        "test_pkg.py": "from pkg import Val\ndef test_v():\n    assert Val.X == 1\n",
    })
    os.makedirs(os.path.join(root, ".ripple"), exist_ok=True)
    g1 = imports.import_graph(root)
    assert "pkg/__init__.py" in g1["test_pkg.py"]
    assert os.path.isfile(os.path.join(root, ".ripple", "import_index.json"))

    imports._REPO_DATA_CACHE._data.clear()
    imports._FILE_AST_CACHE._data.clear()

    def fail_parse(*args, **kwargs):
        raise AssertionError("should hit persistent import_index.json without ast.parse")

    monkeypatch.setattr(imports, "_read_tree", fail_parse)
    g2 = imports.import_graph(root)
    assert g2 == g1
    sym = imports.tests_importing_symbols(root, {"test_pkg.py"}, {"pkg/core.py": {"Val"}})
    assert sym == {"test_pkg.py": {"pkg/core.py"}}


# 单遍解析 diff 时也要识别新增空文件,不能因其无 +/- 内容而漏记。
def test_diff_lines_single_pass_captures_empty_files(tmp_path):
    from rippletest.core import diff

    root = str(tmp_path / "repo")
    write(root, {"a.py": "x = 1\n"})
    git(root, "init", "-q")
    base = commit(root, "base")
    write(root, {"empty_added.py": ""})
    git(root, "add", "empty_added.py")
    old_side, new_side = diff.diff_lines(base, cwd=root)
    assert "empty_added.py" in old_side
    assert "empty_added.py" in new_side


# 批量 git_show_many 对存在与不存在路径的结果都要与逐文件 git_show 一致。
def test_git_show_many_matches_git_show(tmp_path):
    root = str(tmp_path / "repo")
    files = {f"m{i}.py": f"VAL = {i}\n" for i in range(5)}
    write(root, files)
    git(root, "init", "-q")
    sha = commit(root, "base")
    paths = [*sorted(files), "missing.py"]
    batch = resolve.git_show_many(sha, paths, root)
    for p in paths:
        assert batch[p] == resolve.git_show(sha, p, root)


# 文件名含尾随空格时 diff 解析必须保留真实路径,不能 strip 后错配文件。
def test_diff_lines_preserves_trailing_space_paths(tmp_path):
    from rippletest.core import diff

    root = str(tmp_path / "repo")
    write(root, {"foo ": "x = 1\n"})
    git(root, "init", "-q")
    base = commit(root, "base")
    write(root, {"foo ": "x = 2\n", "empty ": ""})
    git(root, "add", "-A")
    old_side, new_side = diff.diff_lines(base, cwd=root)
    assert old_side["foo "]["mod"] == {1}
    assert new_side["foo "] == {1}
    assert "empty " in old_side
    assert "empty " in new_side


# 批量读取遵循 PEP 263 解码非 UTF-8 文件,并正确解析紧凑 hunk 头。
def test_git_show_many_respects_pep263_and_tight_header(tmp_path):
    root = str(tmp_path / "repo")
    latin = '# -*- coding: latin-1 -*-\nname = "caf\xe9"\n'
    os.makedirs(root)
    for rel, data in {
        "latin.py": latin.encode("latin-1"),
        "a.py": b"A = 1\n",
        "b.py": b"B = 2\n",
    }.items():
        with open(os.path.join(root, rel), "wb") as fh:
            fh.write(data)
    git(root, "init", "-q")
    sha = commit(root, "base")
    paths = ["latin.py", "a.py", "b.py", "missing.py"]
    batch = resolve.git_show_many(sha, paths, root)
    assert batch["latin.py"] == latin
    assert batch["latin.py"] == resolve.git_show(sha, "latin.py", root)
    assert batch["a.py"] == "A = 1\n"
    assert batch["b.py"] == "B = 2\n"
    assert batch["missing.py"] is None


# 已发现过仓库数据时,即使传 extra_files 也应命中内存/磁盘缓存而不重载磁盘索引。
def test_import_data_cache_hits_when_extras_already_discovered(tmp_path, monkeypatch):
    root = str(tmp_path / "repo")
    write(root, {
        "pkg/__init__.py": "from .core import Val\n",
        "pkg/core.py": "class Val:\n    X = 1\n",
        "test_pkg.py": "from pkg import Val\ndef test_v():\n    assert Val.X == 1\n",
    })
    os.makedirs(os.path.join(root, ".ripple"), exist_ok=True)
    imports._REPO_DATA_CACHE._data.clear()
    imports._FILE_AST_CACHE._data.clear()
    imports.import_graph(root)

    def fail(*args, **kwargs):
        raise AssertionError("cache hit should skip disk index reload")

    monkeypatch.setattr(imports, "_load_disk_index", fail)
    graph = imports.import_graph(root, extra_files={"pkg/core.py"})
    assert "pkg/__init__.py" in graph["test_pkg.py"]


# 导入磁盘索引属于可重建缓存,写入时关闭 fsync 避免热路径同步 I/O。
def test_import_disk_index_written_without_fsync(tmp_path, monkeypatch):
    root = str(tmp_path / "repo")
    write(root, {"pkg/core.py": "class Val:\n    pass\n"})
    os.makedirs(os.path.join(root, ".ripple"), exist_ok=True)
    imports._REPO_DATA_CACHE._data.clear()
    imports._FILE_AST_CACHE._data.clear()
    calls = []
    real_write = imports.write_bytes_file

    def spy(path, data, **kwargs):
        calls.append(kwargs)
        return real_write(path, data, **kwargs)

    monkeypatch.setattr(imports, "write_bytes_file", spy)
    imports.import_graph(root)
    assert calls and all(call.get("fsync") is False for call in calls)


# 调度器先跑主变体,遇到已有存活 span 时延后其他任务,避免重复测试已知存活位置。
def test_mutation_scheduler_defers_survived_spans():
    from collections import deque

    from rippletest.probe import mutation

    def task(index):
        return mutation._CandidateTask(
            f"m{index}", None, "a.py", "f", index, index, ())

    tasks = [task(1), task(2), task(3)]
    primary = deque(enumerate(tasks))
    deferred = deque()
    survived = {("a.py", 1, 1)}
    order = []
    while (item := mutation._pop_next_task(
            primary, deferred, survived)) is not None:
        order.append(item[0])
    assert order == [1, 2, 0]

    primary = deque([(0, task(1)), (1, task(2))])
    deferred = deque()
    survived = {("a.py", 1, 1), ("a.py", 2, 2)}
    order = []
    while (item := mutation._pop_next_task(
            primary, deferred, survived)) is not None:
        order.append(item[0])
    assert order == [0, 1]


# partial map 信息不完整时无法安全增量收集,应返回 None 让调用方全量收集。
def test_collect_incrementally_falls_back_for_partial_map(tmp_path):
    root = str(tmp_path / "repo")
    assert pipeline.collect_incrementally(
        root, {"partial": True}, "HEAD") is None


# 仅录制子目录时 map 标 partial=True;后续全量 plan_run 仍须纳入其他目录测试。
def test_record_subdir_marks_partial_and_full_run_includes_other_tests(tmp_path, monkeypatch):
    from rippletest.core import store
    from rippletest.recording.record import record_map

    root = str(tmp_path / "repo")
    write(root, {
        "tests_a/test_a.py": "def test_a():\n    assert True\n",
        "tests_b/test_b.py": "def test_b():\n    assert True\n",
    })
    git(root, "init", "-q")
    commit(root, "base")
    assert record_map(root, path="tests_a").exit_code == 0
    ripple_map = store.load_map(root)
    assert ripple_map.get("partial") is True

    def fake_collect(*args, **kwargs):
        return (
            {"tests_a/test_a.py::test_a", "tests_b/test_b.py::test_b"},
            set(),
        )

    monkeypatch.setattr(pipeline.selection_api, "collect_suite", fake_collect)
    outcome = pipeline.plan_run(
        root, ripple_map, pipeline.RunRequest(list_only=True))
    assert outcome.error is None
    assert "tests_b/test_b.py::test_b" in outcome.selected


# 仅编译目标行所在 enclosing slice 与全文件编译得到的变异候选应一致。
def test_enclosing_slice_compile_matches_whole_file():
    big_prefix = "".join(f"def f{i}(x):\n    return x + {i}\n\n" for i in range(40))
    target = (
        "def target(a, b):\n"
        "    if a >= b:\n"
        "        return a - b\n"
        "    return 0\n"
    )
    src = (big_prefix + target).encode("utf-8")
    start_ln = big_prefix.count("\n") + 1
    gen = operators.generate_mutants_detailed(
        src, tier="core", filename="big.py",
        line_spans=[(start_ln, start_ln + 4)],
    )
    ops = {c.operator for c in gen.candidates}
    assert "cmp_boundary" in ops
    assert "cmp_negate" in ops


# 命中记录器按 realpath 缓存匹配结果,并兼容 root 非 realpath 路径。
def test_hit_recorder_caches_realpath_and_handles_non_realpath_root(tmp_path):
    import os

    import pytest as _pytest

    from rippletest.runtime.sandbox_pytest import _make_hit_recorder

    root = str(tmp_path / "repo")
    write(root, {
        "helper.py": "def inc(x):\n    return x + 1\n",
        "test_h.py": (
            "import sys\n"
            f"sys.path.insert(0, {root!r})\n"
            "from helper import inc\n"
            "def test_inc():\n"
            "    assert sum(inc(i) for i in range(50)) == 1275\n"
        ),
    })
    hit_out = str(tmp_path / "hit.json")
    rec = _make_hit_recorder(root, "", "helper.py", 2, 2, hit_out)
    rc = _pytest.main(
        [os.path.join(root, "test_h.py"), "-q", "-p", "no:cacheprovider"],
        plugins=[rec],
    )
    assert rc == 0
    import json
    with open(hit_out, encoding="utf-8") as fh:
        payload = json.load(fh)
    assert payload["hit_target_line"] is True
    assert 2 in payload["executed_lines"]
    assert len(rec._match_cache) > 0

# 一次 request_cache 上下文中 commit ref 解析结果共享,避免重复调用 git。
def test_request_cache_reuses_commit_resolution(monkeypatch):
    from rippletest.core import provenance

    calls = []

    def fake_resolve(root, ref):
        calls.append((root, ref))
        return "a" * 40

    monkeypatch.setattr(provenance, "resolve_git_commit", fake_resolve)
    with provenance.request_cache():
        first = provenance.resolve_commit("repo", "HEAD")
        second = provenance.git_head_sha("repo")
    assert first == second == "a" * 40
    assert calls == [("repo", "HEAD")]
    provenance.resolve_commit("repo", "HEAD")
    assert len(calls) == 2
