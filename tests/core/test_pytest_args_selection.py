
import importlib.util

import pytest

from rippletest.core import selection_api, store
from rippletest.runtime import pytest_args
from tests.helpers import git, run_cli, write


# 隔离标志始终禁用 cacheprovider 和 coverage;检测到 pytest-cov/xdist 时
# 追加相应开关,allow_xdist 时保留录制插件。
def test_isolation_flags_include_cache_and_cov_controls(monkeypatch):
    monkeypatch.delenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", raising=False)
    flags = pytest_args.isolation_flags()
    assert "-p" in flags and "no:cacheprovider" in flags
    if importlib.util.find_spec("pytest_cov"):
        assert "--no-cov" in flags
    if importlib.util.find_spec("xdist"):
        assert "-n" in flags and "0" in flags
        assert pytest_args.isolation_flags(allow_xdist=True)[-2:] == [
            "-p", "rippletest.recording.xdist"]
    else:
        assert "-n" not in flags


def test_isolation_flags_disable_cov_toggle():
    if not importlib.util.find_spec("pytest_cov"):
        return
    assert "--no-cov" not in pytest_args.isolation_flags(disable_cov=False)


def test_record_honours_source_metadata(tmp_path):
    root = str(tmp_path)
    write(root, {
        "src/calc.py": "def add(a, b):\n    return a + b\n",
        "test_calc.py": (
            "from src.calc import add\n\n"
            "def test_add():\n    assert add(1, 2) == 3\n"
        ),
    })
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    rec = run_cli(root, "record", "--source", "src")
    assert rec.returncode == 0, rec.stdout + rec.stderr
    ripple_map = store.load_map(root)
    assert ripple_map["source"] == "src"


# run 时从 addopts 去掉 --cov-fail-under,避免只跑子集因覆盖率不足失败。
def test_run_disables_coverage_fail_under_from_addopts(tmp_path, monkeypatch):
    monkeypatch.delenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", raising=False)
    root = str(tmp_path)
    write(root, {
        "calc.py": "def add(a, b):\n    return a + b\n",
        "test_calc.py": (
            "from calc import add\n\n"
            "def test_add():\n    assert add(1, 2) == 3\n\n"
            "def test_mul():\n    assert 2 * 3 == 6\n"
        ),
        "pytest.ini": (
            "[pytest]\n"
            "addopts = --cov=calc --cov-fail-under=100"
            + (" -n 2" if importlib.util.find_spec("xdist") else "")
            + "\n"
        ),
    })
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    rec = run_cli(root, "record")
    assert rec.returncode == 0, rec.stdout + rec.stderr
    write(root, {"calc.py": "def add(a, b):\n    return a + b + 0\n"})
    run = run_cli(root, "run")
    assert run.returncode == 0, run.stdout + run.stderr


# 显式 --since ref 与 map 记录 ref 不一致时不能使用烘焙 funcmaps,
# 需改用当次 diff 正确选中改动的测试。
def test_mismatched_since_ref_bypasses_baked_funcmaps(tmp_path):
    root = str(tmp_path)
    write(root, {
        "calc.py": (
            "def add(a, b):\n"
            "    return a + b\n"
            "def mul(a, b):\n"
            "    return a * b\n"
            "def div(a, b):\n"
            "    return a / b\n"
        ),
        "test_calc.py": (
            "from calc import add, mul, div\n\n"
            "def test_add():\n    assert add(1, 2) == 3\n\n"
            "def test_mul():\n    assert mul(2, 3) == 6\n\n"
            "def test_div():\n    assert div(6, 3) == 2\n"
        ),
    })
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    write(root, {
        "calc.py": (
            "def add(a, b):\n"
            "    return a + b\n"
            "# shift\n"
            "\n"
            "def mul(a, b):\n"
            "    return a * b\n"
            "def div(a, b):\n"
            "    return a / b\n"
        ),
    })
    git(root, "commit", "-qam", "shift lines")
    rec = run_cli(root, "record")
    assert rec.returncode == 0, rec.stdout + rec.stderr
    ripple_map = store.load_map(root)
    write(root, {
        "calc.py": (
            "def add(a, b):\n"
            "    return a + b\n"
            "# shift\n"
            "\n"
            "def mul(a, b):\n"
            "    return a * b + 0\n"
            "def div(a, b):\n"
            "    return a / b\n"
        ),
    })
    all_nodeids = set(ripple_map["tests"])
    plan = selection_api.build_selection_plan(
        root, ripple_map, "HEAD~1", all_nodeids)
    selected = plan.selected
    assert "test_calc.py::test_mul" in selected
    assert "test_calc.py::test_div" not in selected


# record 遇测试失败默认返回 1 且保留旧 map;带 --allow-failing-tests
# 才写入部分新 map。
def test_record_failing_tests_requires_allow_flag_and_keeps_map(tmp_path):
    root = str(tmp_path)
    write(root, {
        "calc.py": "def add(a, b):\n    return a + b\n",
        "test_calc.py": (
            "from calc import add\n\n"
            "def test_add():\n    assert add(1, 2) == 3\n"
        ),
    })
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    first = run_cli(root, "record")
    assert first.returncode == 0, first.stdout + first.stderr
    map_path = store.map_path(root)
    with open(map_path, "rb") as fh:
        original_map = fh.read()
    write(root, {
        "test_calc.py": (
            "from calc import add\n\n"
            "def test_add():\n    assert add(1, 2) == 4\n"
        ),
    })
    failed = run_cli(root, "record")
    assert failed.returncode == 1
    assert "--allow-failing-tests" in (failed.stdout + failed.stderr)
    with open(map_path, "rb") as fh:
        assert fh.read() == original_map
    allowed = run_cli(root, "record", "--allow-failing-tests")
    assert allowed.returncode == 1
    assert store.load_map(root)["tests"]


# 无效 --since ref 必须报错退出 2,不能静默按空选择跳过。
def test_invalid_since_ref_fails_closed(tmp_path):
    root = str(tmp_path)
    write(root, {
        "calc.py": "def add(a, b):\n    return a + b\n",
        "test_calc.py": (
            "from calc import add\n\ndef test_add():\n"
            "    assert add(1, 2) == 3\n"
        ),
    })
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    rec = run_cli(root, "record")
    assert rec.returncode == 0, rec.stdout + rec.stderr
    run = run_cli(root, "run", "--since", "does-not-exist")
    assert run.returncode == 2
    assert "skipping" not in run.stdout.lower()


# 纯函数插入变更按新侧行号映射到 test_a,未变的 test_b 不选。
def test_function_insertion_selection_uses_new_side_lines(tmp_path):
    root = str(tmp_path)
    write(root, {
        "calc.py": (
            "def a():\n"
            "    return 1\n\n"
            "def b():\n"
            "    return 2\n"
        ),
        "test_calc.py": (
            "from calc import a, b\n\n"
            "def test_a():\n"
            "    assert a() == 1\n\n"
            "def test_b():\n"
            "    assert b() == 2\n"
        ),
    })
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    rec = run_cli(root, "record")
    assert rec.returncode == 0, rec.stdout + rec.stderr
    write(root, {
        "calc.py": (
            "def a():\n"
            "    x = 1\n"
            "    return x\n\n"
            "def b():\n"
            "    return 2\n"
        ),
    })
    ripple_map = store.load_map(root)
    all_nodeids = set(ripple_map["tests"])
    plan = selection_api.build_selection_plan(root, ripple_map, "HEAD", all_nodeids)
    assert "test_calc.py::test_a" in plan.selected
    assert "test_calc.py::test_b" not in plan.selected


# 新增 conftest 时仍追溯现有 importer 测试,避免新文件造成漏选。
def test_new_source_or_conftest_selects_existing_importer_tests(tmp_path):
    root = str(tmp_path)
    write(root, {
        "calc.py": "def a():\n    return 1\n",
        "test_calc.py": (
            "from calc import a\n\ndef test_a():\n"
            "    assert a() == 1\n"
        ),
    })
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    rec = run_cli(root, "record")
    assert rec.returncode == 0, rec.stdout + rec.stderr
    write(root, {"conftest.py": "import pytest\n"})
    git(root, "add", "conftest.py")
    git(root, "commit", "-qm", "add conftest")
    ripple_map = store.load_map(root)
    all_nodeids = set(ripple_map["tests"])
    plan = selection_api.build_selection_plan(root, ripple_map, "HEAD~1", all_nodeids)
    assert "test_calc.py::test_a" in plan.selected


# conftest 即使已删除仍作为测试可达文件参与 import 图,避免漏掉依赖它的测试。
def test_deleted_conftest_still_reachable_for_tests(tmp_path):
    from rippletest.core import imports

    root = str(tmp_path)
    write(root, {"pkg/test_a.py": "def test_a():\n    assert True\n"})
    reach = imports.reachable_files_by_test(
        root, {"pkg/test_a.py"}, extra_files={"pkg/conftest.py"})
    assert "pkg/conftest.py" in reach["pkg/test_a.py"]


# 收集输出可能夹带用户/插件 banner 与 ERRORS 段,解析只保留 pytest nodeid。
def test_parse_collected_nodeids_ignores_user_banner_lines():
    out = (
        "--- plugin banner ---\n"
        "=== custom banner\n"
        "tests/test_a.py::test_one\n"
        "tests/test_a.py::test_two\n"
        "=== ERRORS ===\n"
        "not::a::test\n"
    )
    assert selection_api.parse_collected_nodeids(out) == {
        "tests/test_a.py::test_one",
        "tests/test_a.py::test_two",
    }


# --source 越出仓库边界直接拒绝。
def test_source_outside_repository_rejected(tmp_path):
    root = str(tmp_path)
    with pytest.raises(ValueError):
        selection_api.normalize_source_rel(root, "../outside")


# 警告摘要的路径/堆栈可能含 ::,解析时只保留收集节点并保留带空格的参数化 nodeid。
def test_parse_collected_nodeids_ignores_warning_banners():
    sample = (
        "tests/test_a.py::test_one\n"
        "tests/test_a.py::test_two[a b]\n"
        "=============================== warnings summary ===============================\n"
        "tests/test_a.py:3\n"
        "  /tmp/tests/test_a.py:3: DeprecationWarning: foo::bar deprecated\n"
        "    warnings.warn('foo::bar')\n"
        "2 tests collected in 0.01s\n"
    )
    parsed = selection_api.parse_collected_nodeids(sample)
    assert parsed == {
        "tests/test_a.py::test_one",
        "tests/test_a.py::test_two[a b]",
    }
