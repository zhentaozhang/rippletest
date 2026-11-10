
import base64
import os

import pytest

from rippletest.runtime.sandbox import SandboxWorktree
from rippletest.triage.agent.tools import (
    ProbeBudgetExceededError,
    SandboxToolset,
    SeedContext,
    ToolError,
    build_seed_context,
)
from tests.helpers import commit, git, write


# 构造 base(小值)到 head(大值边界 + newmod)仓库,供 probe 工具集成测试使用。
def _repo(tmp_path):
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "conftest.py": (
            "import pytest\n\n"
            "@pytest.fixture\n"
            "def fixture_val():\n"
            "    return 42\n"
        ),
        "calc.py": "def check(x):\n    return 'small'\n",
        "test_calc.py": (
            "from calc import check\n\n"
            "def test_check():\n"
            "    assert check(1) == 'small'\n"
        ),
    })
    git(root, "init", "-q")
    base = commit(root, "base")
    write(root, {
        "calc.py": (
            "def check(x):\n"
            "    if x >= 10:\n"
            "        return 'big'\n"
            "    return 'small'\n"
        ),
        "newmod.py": (
            "def newfunc(x):\n"
            "    return x > 0\n"
        ),
    })
    head = commit(root, "head")
    return root, base, head


# 按源码字节偏移动态定位 >= 或 > 构造 cluster 与变异,保证 base64 偏移始终正确。
def _cluster_for(root, path="calc.py", lineno=2, qualname="check",
                 span=(2, 2), covering=("test_calc.py::test_check",)):
    with open(os.path.join(root, path), "rb") as fh:
        raw = fh.read()
    start = raw.index(b">=") if path == "calc.py" else raw.index(b">")
    end = start + (2 if path == "calc.py" else 1)
    orig = raw[start:end]
    mut = b">" if path == "calc.py" else b">="
    return {
        "cluster_id": f"{path}:{lineno}",
        "path": path,
        "qualname": qualname,
        "lineno": lineno,
        "span": list(span),
        "covering_tests": list(covering),
        "primary_mutant_id": "m_1",
        "evaluations": [{
            "mutant_id": "m_1",
            "operator": "cmp_boundary",
            "priority": 1,
            "byte_start": start,
            "byte_end": end,
            "orig_b64": base64.b64encode(orig).decode(),
            "mut_b64": base64.b64encode(mut).decode(),
            "orig_preview": "if x >= 10:" if path == "calc.py" else "return x > 0",
            "mut_preview": "if x > 10:" if path == "calc.py" else "return x >= 0",
        }],
    }


# 最小 probe artifact fixture:包含 merge base、head sha、耗时与目标 cluster。
def _artifact(base, root, cluster):
    return {
        "schema_version": 1,
        "base_ref": base,
        "head_sha": git(root, "rev-parse", "HEAD"),
        "source_rel": ".",
        "git_log_summary": "abc123 head commit message",
        "durations": {"test_calc.py::test_check": 0.05},
        "cluster": cluster,
    }


# read_source 拒绝路径穿越、敏感文件和绝对路径;seed context 聚合目标源码、
# diff hunk、primary mutant、intent、覆盖测试及约束。
def test_path_fence_and_seed_context(tmp_path):
    root, base, _ = _repo(tmp_path)
    cluster = _cluster_for(root)
    artifact = _artifact(base, root, cluster)
    with SandboxWorktree.for_head(root) as sandbox_wt:
        toolset = SandboxToolset(sandbox_wt, artifact, cluster,
                                 anchor_test_file="test_calc.py")
        with pytest.raises(ToolError):
            toolset.read_source("../outside.py")
        with pytest.raises(ToolError):
            toolset.read_source(".env")
        with pytest.raises(ToolError):
            toolset.read_source("/etc/passwd")
        text = toolset.read_source("calc.py", 1, 4)
        assert "if x >= 10" in text
        refs = toolset.find_references("check", scope="tests")
        assert "test_calc.py" in refs
        ctx = build_seed_context(sandbox_wt, artifact, cluster)
        assert isinstance(ctx, SeedContext)
        assert "2:     if x >= 10:" in ctx.target_source
        assert "x >= 10" in ctx.diff_hunk
        assert ctx.primary_mutant["operator"] == "cmp_boundary"
        assert ctx.intent == "abc123 head commit message"
        assert ctx.test_file == "test_calc.py"
        assert "def test_check" in ctx.covering_test_source
        assert "top-level" in ctx.constraints
        assert "target_test_class" in ctx.constraints


# probe 注入 conftest fixture 并收集 ripple_observe 值;地址类噪声需规范化去噪,
# 区分非分歧命中探针与同值噪音探针。
def test_probe_fixture_injection_observations_and_denoising(tmp_path):
    root, base, _ = _repo(tmp_path)
    cluster = _cluster_for(root)
    artifact = _artifact(base, root, cluster)
    with SandboxWorktree.for_head(root) as sandbox_wt:
        toolset = SandboxToolset(sandbox_wt, artifact, cluster,
                                 anchor_test_file="test_calc.py")
        probe = (
            "from calc import check\n\n"
            "def test_probe(fixture_val):\n"
            "    assert fixture_val == 42\n"
            "    ripple_observe_call('case_equal', check, 10)\n"
        )
        result = toolset.run_sandbox_probe(probe)
        assert result["head"]["status"] == "passed"
        assert result["head"]["hit_target_line"] is True
        assert result["mutant"]["hit_target_line"] is True
        assert result["head"]["observations"][0]["label"] == "case_equal"
        assert result["head"]["observations"] != result["mutant"]["observations"]
        assert toolset.has_non_divergent_line_hitting_probe is False

        same = (
            "from calc import check\n\n"
            "def test_probe():\n"
            "    ripple_observe('obj', object())\n"
            "    ripple_observe_call('same', check, 11)\n"
        )
        res2 = toolset.run_sandbox_probe(same)
        assert res2["head"]["observations"] == res2["mutant"]["observations"]
        assert "0xADDR" in res2["head"]["observations"][0]["canonical_value"]
        assert toolset.has_non_divergent_line_hitting_probe is True


# 批量 ripple_observe 最多保留前 max_observations 条;超过 max_probes 后再调用
# 必须抛 ProbeBudgetExceededError。
def test_batch_observations_stay_bounded_and_quota(tmp_path):
    root, base, _ = _repo(tmp_path)
    cluster = _cluster_for(root)
    artifact = _artifact(base, root, cluster)
    with SandboxWorktree.for_head(root) as sandbox_wt:
        toolset = SandboxToolset(
            sandbox_wt, artifact, cluster,
            anchor_test_file="test_calc.py",
            max_probes=1, max_observations=3,
        )
        probe = (
            "from calc import check\n\n"
            "def test_probe():\n"
            "    for i in range(10):\n"
            "        ripple_observe_call(f'case_{i}', check, i)\n"
        )
        result = toolset.run_sandbox_probe(probe)
        assert len(result["head"]["observations"]) == 3
        assert result["head"]["hit_target_line"] is True
        assert [o["label"] for o in result["head"]["observations"]] == [
            "case_0", "case_1", "case_2"]
        with pytest.raises(ProbeBudgetExceededError):
            toolset.run_sandbox_probe("def test_x():\n    assert True\n")


# include_base 返回 base/head/mutant 三方结果;若目标文件在 base 不存在,
# base 状态应是 missing_on_base 而非错误。
def test_three_target_probe_and_missing_on_base(tmp_path):
    root, base, _ = _repo(tmp_path)
    cluster = _cluster_for(root)
    artifact = _artifact(base, root, cluster)
    with SandboxWorktree.for_head(root) as sandbox_wt:
        toolset = SandboxToolset(sandbox_wt, artifact, cluster,
                                 anchor_test_file="test_calc.py")
        probe = (
            "from calc import check\n\n"
            "def test_probe():\n"
            "    ripple_observe_call('case', check, 10)\n"
        )
        result = toolset.run_sandbox_probe(probe, include_base=True)
        assert set(result) == {"head", "mutant", "base"}
        assert result["base"]["status"] == "passed"
        assert result["base"]["hit_target_line"] is True

        new_cluster = _cluster_for(
            root, path="newmod.py", lineno=2, qualname="newfunc",
            span=(2, 2))
        new_artifact = _artifact(base, root, new_cluster)
        new_tool = SandboxToolset(sandbox_wt, new_artifact, new_cluster,
                                  anchor_test_file="test_calc.py")
        new_res = new_tool.run_sandbox_probe(
            "def test_probe():\n    assert True\n",
            include_base=True,
        )
        assert new_res["base"]["status"] == "missing_on_base"


# 观察值嵌套在 list/dict/str 中也要把 sandbox 根路径替换为 <ROOT>;
# find_references 按标识符边界匹配,避免把 test_checking 误当 check 引用。
def test_observe_scrubs_root_in_str_containers_and_word_boundary_refs(tmp_path):
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "calc.py": (
            "import os\n\n"
            "def check(x):\n"
            "    return os.path.abspath(__file__)\n"
        ),
        "test_calc.py": (
            "from calc import check\n\n"
            "class TestCalc:\n"
            "    def test_checking(self):\n"
            "        assert check(1).endswith('calc.py')\n"
        ),
    })
    git(root, "init", "-q")
    base = commit(root, "base")
    write(root, {
        "calc.py": (
            "import os\n\n"
            "# padding lines to shift line numbers on HEAD\n"
            "# line 4\n"
            "# line 5\n\n"
            "def check(x):\n"
            "    if x >= 10:\n"
            "        return [os.path.abspath(__file__)]\n"
            "    return {'p': os.path.abspath(__file__)}\n"
        ),
    })
    commit(root, "head")
    cluster = _cluster_for(
        root, path="calc.py", lineno=8, qualname="check",
        span=(8, 8), covering=("test_calc.py::TestCalc::test_checking[param]",),
    )
    artifact = _artifact(base, root, cluster)
    artifact["durations"] = {
        "test_calc.py::TestCalc::test_checking[param]": 0.02,
    }
    with SandboxWorktree.for_head(root) as sandbox_wt:
        ctx = build_seed_context(sandbox_wt, artifact, cluster)
        assert "def test_checking(self):" in ctx.covering_test_source
        with SandboxToolset(sandbox_wt, artifact, cluster,
                            anchor_test_file="test_calc.py") as toolset:
            refs = toolset.find_references("check", scope="tests")
            assert "def test_checking" not in refs
            assert "assert check(1)" in refs
            result = toolset.run_sandbox_probe(
                "from calc import check\n\n"
                "def test_probe():\n"
                "    ripple_observe_call('path_str', check, 1)\n",
                include_base=True,
            )
            assert result["head"]["status"] == "passed"
            assert result["base"]["hit_target_line"] is True
            head_val = result["head"]["observations"][0]["canonical_value"]
            base_val = result["base"]["observations"][0]["canonical_value"]
            assert "<ROOT>" in head_val and "<ROOT>" in base_val
            assert sandbox_wt.worktree_root not in head_val


# LLM 传入 JSON null 或非法类型参数时应归一化为默认/安全值,不能让工具崩溃。
def test_tool_args_null_and_invalid_types_are_normalized(tmp_path):
    from rippletest.triage.agent._loop_core import _exec_tool
    root, base, _ = _repo(tmp_path)
    cluster = _cluster_for(root)
    artifact = _artifact(base, root, cluster)
    with SandboxWorktree.for_head(root) as sandbox_wt:
        toolset = SandboxToolset(sandbox_wt, artifact, cluster,
                                 anchor_test_file="test_calc.py")
        text = toolset.read_source("calc.py", None, None)
        assert "if x >= 10" in text
        assert "test_calc.py" in toolset.find_references("check", None)
        out = _exec_tool(
            "read_source",
            {"path": "calc.py", "start_line": None, "end_line": None},
            toolset,
        )
        assert "if x >= 10" in out
        bad = _exec_tool(
            "read_source",
            {"path": "calc.py", "start_line": "bad", "end_line": None},
            toolset,
        )
        assert "if x >= 10" in bad


# cluster.path 越出 sandbox 根时,propose 与 probe 均须在文件访问前拒绝。
def test_tool_paths_reject_cluster_path_escape(tmp_path):
    from types import SimpleNamespace

    root = str(tmp_path / "repo")
    os.makedirs(root)
    outside = tmp_path / "outside.py"
    outside.write_text("def f():\n    return 1\n", encoding="utf-8")
    cluster = {
        "cluster_id": "../outside.py:1",
        "path": "../outside.py",
        "qualname": "f",
        "lineno": 1,
        "span": [1, 2],
        "covering_tests": [],
        "primary_mutant_id": "m1",
        "evaluations": [{
            "mutant_id": "m1",
            "operator": "arith_add_sub",
            "priority": 1,
            "byte_start": 0,
            "byte_end": 1,
            "orig_b64": base64.b64encode(b"1").decode(),
            "mut_b64": base64.b64encode(b"2").decode(),
        }],
    }
    sandbox = SimpleNamespace(worktree_root=root, source_rel=".")
    toolset = SandboxToolset(sandbox, {"durations": {}}, cluster)
    with pytest.raises(ToolError, match="escapes sandbox"):
        toolset.propose_semantic_mutant(2, 2, "    return 2")
    with pytest.raises(ToolError, match="escapes sandbox"):
        toolset.run_sandbox_probe("def test_p():\n    assert True\n")


# function_source 需支持 if/try 内嵌函数及单行 def;diff_for_span 只取
# 覆盖目标 span 的 hunk,不混入其他位置改动。
def test_seed_context_finds_wrapped_and_single_line_functions(tmp_path):
    from rippletest.core import astmap
    from rippletest.triage.agent._seed_source import diff_for_span, function_source
    root = str(tmp_path)
    (tmp_path / "mod.py").write_text(
        "import sys\n\n"
        "if sys.version_info >= (3, 10):\n"
        "    def wrapped(x):\n"
        "        \"\"\"Wrap doc.\"\"\"\n"
        "        return x + 1\n\n"
        "try:\n"
        "    def fallback(x):\n"
        "        \"\"\"Try doc.\"\"\"\n"
        "        return x\n"
        "except ImportError:\n"
        "    pass\n"
        "def one(x): return x + 1\n",
        encoding="utf-8",
    )
    src, doc = function_source(root, "mod.py", "wrapped", (1, 1))
    assert "return x + 1" in src and doc == "Wrap doc."
    src2, doc2 = function_source(root, "mod.py", "fallback", (1, 1))
    assert "return x" in src2 and doc2 == "Try doc."
    assert astmap.body_qualnames_by_line(
        "def one(x): return x + 1\n")[1] == "one"
    diff = (
        "@@ -1,2 +1,2 @@\n"
        "-old\n+new\n context\n"
        "@@ -100,2 +100,2 @@\n"
        "-before\n+target\n"
    )
    picked = diff_for_span(diff, (100, 100))
    assert "target" in picked and "+new" not in picked


# 新文件在 base 尚不存在,不应为 base 创建 worktree 检出,直接返回 missing_on_base。
def test_include_base_skips_worktree_checkout_for_new_function(
    tmp_path, monkeypatch,
):
    root, base, _ = _repo(tmp_path)
    cluster = _cluster_for(
        root, path="newmod.py", lineno=2, qualname="newfunc", span=(2, 2))
    artifact = _artifact(base, root, cluster)

    def fail_for_ref(*args, **kwargs):
        raise AssertionError("base worktree should not be created for new file")

    monkeypatch.setattr(SandboxWorktree, "for_ref", staticmethod(fail_for_ref))
    with SandboxWorktree.for_head(root) as sandbox_wt:
        with SandboxToolset(
                sandbox_wt, artifact, cluster,
                anchor_test_file="test_calc.py") as toolset:
            res = toolset.run_sandbox_probe(
                "from newmod import newfunc\n"
                "def test_p():\n"
                "    ripple_observe_call('c', newfunc, 0)\n",
                include_base=True,
            )
    assert res["base"]["status"] == "missing_on_base"
