
from types import SimpleNamespace

import pytest

from rippletest.core import astmap
from rippletest.probe.coverage_bridge import (
    classify_file_role,
    collect_head_coverage,
)
from rippletest.runtime.sandbox import SandboxWorktree
from tests.helpers import commit_files, init_repo


# 覆盖率桥未生成 JSON 时必须抛带 rc/stdout/stderr 诊断的 RuntimeError,
# 而不是当作空覆盖继续分析。
def test_head_coverage_missing_output_reports_diagnostics(monkeypatch, tmp_path):
    from rippletest.probe import coverage_bridge

    def fake_run(*args, **kwargs):
        return SimpleNamespace(
            returncode=71, stdout="sandbox-stdout", stderr="sandbox-stderr")

    monkeypatch.setattr(
        coverage_bridge, "run_sandbox_pytest", fake_run)
    sandbox = SimpleNamespace(worktree_root=str(tmp_path), source_rel=".")
    with pytest.raises(RuntimeError) as raised:
        coverage_bridge.collect_head_coverage(
            sandbox, "HEAD", {"test_a.py::test_x"}, timeout=1)
    message = str(raised.value)
    assert "rc=71" in message
    assert "sandbox-stderr" in message


# 验证复合语句 span 计算:多行 with/if 归并完整跨度,docstring、局部注解、
# TYPE_CHECKING 不生成执行行,else 分支与 match guard 保留正确跨度。
def test_body_stmt_spans_multiline_headers_and_exclusions():
    src = (
        "from typing import TYPE_CHECKING\n"
        "def f(xs):\n"
        "    \"\"\"doc\"\"\"\n"
        "    x: int\n"
        "    y: int = 1\n"
        "    if TYPE_CHECKING:\n"
        "        import os\n"
        "    with open('x') as a, \\\n"
        "         open('y') as b:\n"
        "        pass\n"
        "    try:\n"
        "        g()\n"
        "    except ValueError as e:\n"
        "        pass\n"
        "    if (x > 0 and\n"
        "        x < 10):\n"
        "        return 1\n"
        "    match xs:\n"
        "        case [1]:\n"
        "            return 2\n"
        "        case _:\n"
        "            return 3\n"
    )
    spans = astmap.body_stmt_spans(src)
    assert spans[8] == (8, 9, "f")
    assert spans[13] == (13, 13, "f")
    assert spans[15] == (15, 16, "f")
    assert spans[18] == (18, 18, "f")
    assert spans[19] == (19, 19, "f")
    assert spans[21] == (21, 21, "f")
    assert spans[5] == (5, 5, "f")
    assert 3 not in spans
    assert 4 not in spans
    assert 6 not in spans and 7 not in spans
    assert 11 not in spans

    else_src = (
        "from typing import TYPE_CHECKING\n"
        "def f():\n"
        "    if TYPE_CHECKING:\n"
        "        x = 1\n"
        "    else:\n"
        "        return 2\n"
    )
    else_spans = astmap.body_stmt_spans(else_src)
    assert 6 in else_spans and 2 not in else_spans

    guard_src = (
        "def g(v):\n"
        "    match v:\n"
        "        case x if x > 0:\n"
        "            return 1\n"
    )
    guard_spans = astmap.body_stmt_spans(guard_src)
    assert guard_spans[3] == (3, 3, "g")


# 路径关键字只在目录边界匹配,src/pkg/testing/client.py 是普通源码;
# source root 外标 outside_source_root,测试文件/conftest 与显式忽略归测试,
# 非 Python 文件归 non_python。
def test_classify_file_role_does_not_overmatch_internal_testing():
    assert classify_file_role(
        "src/pkg/testing/client.py", "src", set()) == "source"
    assert classify_file_role(
        "scripts/release.py", "src", set()) == "outside_source_root"
    assert classify_file_role(
        "tests/helpers.py", ".", set()) == "test_file"
    assert classify_file_role(
        "src/test_bits.py", "src", set()) == "test_file"
    assert classify_file_role(
        "src/conftest.py", "src", set()) == "test_file"
    assert classify_file_role(
        "src/pkg/weird.py", "src", {"src/pkg/weird.py"}) == "test_file"
    assert classify_file_role("README.md", ".", set()) == "non_python"


# source root 之外的改动标为 unprobed_changes(outside_source_root),
# 不虚构为已执行或未执行函数。
def test_outside_source_root_is_unprobed_not_unexecuted():
    from rippletest.probe.accounting import classify_new_side_changes
    result = classify_new_side_changes(
        changed={"scripts/release.py": {1}},
        sources={"scripts/release.py": "print('x')\n"},
        line_hits={},
        outside_lines={},
        collected_test_files=set(),
        source_rel="src",
    )
    assert result.executed == ()
    assert result.unexecuted_function == ()
    assert [(u.path, u.reason, u.lines) for u in result.unprobed_changes] == [
        ("scripts/release.py", "outside_source_root", (1,))]


# 新增 raise 分支未执行但所在函数被测试覆盖时,归入
# unexecuted_branch_in_tested_func 而非已执行行。
def test_guard_raise_branch_classified_as_unexecuted_branch_in_tested_func(
        tmp_path):
    root = init_repo(tmp_path, {
        "calc.py": (
            "def handle(code):\n"
            "    return 200\n"
        ),
        "test_calc.py": (
            "from calc import handle\n\n"
            "def test_ok():\n"
            "    assert handle(200) == 200\n"
        ),
    })
    commit_files(root, {
        "calc.py": (
            "def handle(code):\n"
            "    if code == 500:\n"
            "        raise ValueError('bad')\n"
            "    return 200\n"
        ),
    })
    with SandboxWorktree.for_head(root) as sandbox_wt:
        result = collect_head_coverage(
            sandbox_wt, "HEAD~1", {"test_calc.py::test_ok"}, timeout=30)
    assert result.exit_code == 0
    raise_lines = [
        s for s in result.unexecuted_branch_in_tested_func
        if s.path == "calc.py" and 3 in s.diff_lines
    ]
    assert len(raise_lines) == 1
    assert raise_lines[0].qualname == "handle"
    assert raise_lines[0].covering_tests == ("test_calc.py::test_ok",)
    assert raise_lines[0].enclosing_func_tested is True
    assert not any(
        s.path == "calc.py" and 3 in s.diff_lines for s in result.executed)


# 新函数有测试执行时归 executed,未被调用函数归 unexecuted_function;
# 新增测试文件本身作为 test_file 未探测变更记录。
def test_new_function_new_test_executed_and_unused_function_unexecuted(tmp_path):
    root = init_repo(tmp_path, {
        "base.py": "def keep():\n    return 1\n",
        "test_base.py": (
            "from base import keep\n\n"
            "def test_keep():\n"
            "    assert keep() == 1\n"
        ),
    })
    commit_files(root, {
        "feature.py": (
            "def added(value):\n"
            "    return value + 1\n\n"
            "def unused(value):\n"
            "    return value * 2\n"
        ),
        "test_feature.py": (
            "from feature import added\n\n"
            "def test_added():\n"
            "    assert added(1) == 2\n"
        ),
    })
    with SandboxWorktree.for_head(root) as sandbox_wt:
        result = collect_head_coverage(
            sandbox_wt, "HEAD~1",
            {"test_feature.py::test_added", "test_base.py::test_keep"},
            timeout=30,
        )
    assert result.exit_code == 0
    assert any(s.path == "feature.py" and s.qualname == "added"
               for s in result.executed)
    assert any(s.path == "feature.py" and s.qualname == "unused"
               for s in result.unexecuted_function)
    assert any(u.path == "test_feature.py" and u.reason == "test_file"
               for u in result.unprobed_changes)


# if 新增 else 的 header 行标为 structural_header,不是可变异语句。
def test_standalone_else_is_structural_header(tmp_path):
    root = init_repo(tmp_path, {
        "pick.py": (
            "def pick(x):\n"
            "    if x:\n"
            "        return 1\n"
            "    return 0\n"
        ),
        "test_pick.py": (
            "from pick import pick\n\n"
            "def test_pick():\n"
            "    assert pick(0) == 0\n"
        ),
    })
    commit_files(root, {
        "pick.py": (
            "def pick(x):\n"
            "    if x:\n"
            "        return 1\n"
            "    else:\n"
            "        return 0\n"
        ),
    })
    with SandboxWorktree.for_head(root) as sandbox_wt:
        result = collect_head_coverage(
            sandbox_wt, "HEAD~1", {"test_pick.py::test_pick"}, timeout=30)
    assert any(
        u.path == "pick.py" and u.reason == "structural_header"
        and 4 in u.lines for u in result.unprobed_changes)


# 回归失败(exit 1)时只报告失败 nodeids,不继续分类执行/未执行覆盖。
def test_regression_failure_short_circuits_classification(tmp_path):
    root = init_repo(tmp_path, {
        "test_bad.py": "def test_bad():\n    assert False\n",
    })
    with SandboxWorktree.for_head(root) as sandbox_wt:
        result = collect_head_coverage(
            sandbox_wt, "HEAD", {"test_bad.py::test_bad"}, timeout=30)
    assert result.exit_code == 1
    assert result.failed_nodeids == ["test_bad.py::test_bad"]
    assert result.executed == []
    assert result.unexecuted_branch_in_tested_func == []
    assert result.unexecuted_function == []
    assert result.unprobed_changes == []
