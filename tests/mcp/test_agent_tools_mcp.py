import io
import json
import subprocess
from typing import ClassVar

from rippletest.core import provenance, store
from rippletest.core.map_codec import MapExtras
from rippletest.mcp.server import MCPServer
from rippletest.triage.agent import _cluster_selection
from rippletest.triage.agent import submit as triage_submit
from rippletest.triage.agent.tools import SandboxToolset, known_test_files
from rippletest.triage.decision import gate as triage_gate
from rippletest.triage.decision import models as triage_models


# 只暴露工具集需要的 worktree_root/orig_root/source_rel,避免启动真实沙箱。
class _DummySandbox:
    def __init__(self, worktree_root: str, source_rel: str = ".") -> None:
        self.worktree_root = worktree_root
        self.orig_root = worktree_root
        self.source_rel = source_rel


# inspect_symbol 需聚合签名/文档/importers/覆盖测试,inspect_file_gaps
# 汇总存活 cluster、未执行分支与未执行函数。
def test_inspect_symbol_and_file_gaps(tmp_path):
    (tmp_path / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n"
        '    """Add two ints."""\n'
        "    return a + b\n",
        encoding="utf-8",
    )
    (tmp_path / "consumer.py").write_text("from calc import add\n", encoding="utf-8")
    artifact = {
        "durations": {"tests/custom_check.py::test_fast": 0.01},
        "clusters": [{
            "cluster_id": "calc.py:3",
            "path": "calc.py",
            "qualname": "add",
            "lineno": 3,
            "span": [3, 3],
            "covering_tests": ["tests/custom_check.py::test_fast"],
            "evaluations": [{"mutant_id": "m1", "operator": "arith_add_sub"}],
        }],
        "unexecuted_branch_in_tested_func": [{
            "path": "calc.py",
            "qualname": "add",
            "span": [4, 4],
            "diff_lines": [4],
            "covering_tests": [],
            "gate_mutants": [],
        }],
        "unexecuted_function": [{
            "path": "calc.py",
            "qualname": "unused",
            "span": [10, 12],
            "diff_lines": [10, 11, 12],
            "gate_mutants": [{"mutant_id": "uf_001"}],
        }],
    }
    ts = SandboxToolset(
        _DummySandbox(str(tmp_path)),
        artifact,
        artifact["clusters"][0],
    )
    assert "tests/custom_check.py" in known_test_files(artifact)
    sym = ts.inspect_symbol("calc.py", "add")
    assert sym["qualname"] == "add"
    assert "-> int" in sym["signature"]
    assert "consumer.py" in sym["importers"]
    assert sym["covering_tests"] == ["tests/custom_check.py::test_fast"]

    gaps = ts.inspect_file_gaps("calc.py")
    assert len(gaps["survived_clusters"]) == 1
    assert len(gaps["unexecuted_branches"]) == 1
    assert len(gaps["unexecuted_functions"]) == 1


# 嵌套在 if 块中的函数也要被符号检查器发现,不能只扫描顶层定义。
def test_inspect_symbol_finds_wrapped_function(tmp_path):
    (tmp_path / "mod.py").write_text(
        "import sys\n\n"
        "if sys.version_info >= (3, 10):\n"
        "    def wrapped(x):\n"
        "        return x + 1\n",
        encoding="utf-8",
    )
    ts = SandboxToolset(
        _DummySandbox(str(tmp_path)),
        {"durations": {}},
        {"path": "mod.py", "qualname": "wrapped"},
    )
    sym = ts.inspect_symbol("mod.py", "wrapped")
    assert sym["qualname"] == "wrapped"
    assert "def wrapped" in sym["signature"]


# 默认只选存活 cluster;显式 include_untested_functions 才把未执行函数作为
# unexecuted_function 候选返回。
def test_select_clusters_includes_untested_functions():
    artifact = {
        "clusters": [],
        "unexecuted_branch_in_tested_func": [],
        "unexecuted_function": [{
            "path": "a.py",
            "qualname": "dead_fn",
            "span": [5, 8],
            "diff_lines": [5, 6],
            "gate_mutants": [{"mutant_id": "uf_001", "operator": "body_to_pass"}],
        }],
    }
    assert _cluster_selection.select_clusters(
        artifact, include_untested_functions=False) == []
    selected = _cluster_selection.select_clusters(
        artifact, include_untested_functions=True)
    assert len(selected) == 1
    assert selected[0]["gap_kind"] == "unexecuted_function"


# contract 引用至少两个 token 才可信;类型契约可验证;回归不变量必须要求
# 调用方提供 base/mutant 分歧的 probe 证据。
def test_tiered_contract_verification():
    src = "def parse_code(x: int) -> str:\n    return str(x)\n"
    dec_single_tok = triage_models.TriageDecision(
        cluster_id="a.py:2",
        gap_kind="survived",
        verdict="needs_test",
        oracle_basis="explicit_contract",
        rationale="single identifier quote",
        contract_quote="parse_code",
        test_function_code="def test_x():\n    assert True\n",
    )
    res_single = triage_models.validate_decision_mechanics(
        dec_single_tok,
        target_source=src,
        extra_sources=["parse_code"],
        require_independent_contract=True,
    )
    assert not res_single.ok
    assert any("2 tokens" in e for e in res_single.errors)

    dec_type = triage_models.TriageDecision(
        cluster_id="a.py:2",
        gap_kind="survived",
        verdict="needs_test",
        oracle_basis="type_contract",
        rationale="return annotation requires str",
        contract_quote="-> str",
        test_function_code="def test_ret():\n    assert True\n",
    )
    res_type = triage_models.validate_decision_mechanics(
        dec_type, target_source=src, require_independent_contract=True)
    assert res_type.ok
    assert res_type.decision.citation_verified is True

    dec_inv_fail = triage_models.TriageDecision(
        cluster_id="a.py:2",
        gap_kind="survived",
        verdict="needs_test",
        oracle_basis="regression_invariant",
        rationale="no base probe run",
        test_function_code="def test_inv():\n    assert True\n",
    )
    assert not triage_models.validate_decision_mechanics(
        dec_inv_fail, has_regression_invariant_probe=False).ok
    assert triage_models.validate_decision_mechanics(
        dec_inv_fail, has_regression_invariant_probe=True).ok

    class _FakeToolset:
        probe_history: ClassVar[list[dict]] = [{
            "base": {
                "status": "passed",
                "hit_target_line": True,
                "observations": [{"label": "c1", "canonical_value": "1"}],
            },
            "head": {
                "status": "passed",
                "hit_target_line": True,
                "observations": [{"label": "c1", "canonical_value": "1"}],
            },
            "mutant": {
                "status": "passed",
                "hit_target_line": True,
                "observations": [{"label": "c1", "canonical_value": "2"}],
            },
        }]

    assert triage_submit.has_regression_invariant_probe(_FakeToolset()) is True


# 允许 class method 时必须保留 self 参数;插入测试到已有类需保持 docstring、
# __future__ import 在顶部并把 import 放到类外。
def test_class_method_validation_and_insertion():
    code = "def test_edge(self):\n    assert 1 == 1\n"
    assert triage_models._validate_test_code(code, allow_method=False)
    assert triage_models._validate_test_code(code, allow_method=True) == []

    original = (
        '"""Module doc."""\n'
        "from __future__ import annotations\n\n"
        "class TestCalc:\n"
        "    def test_one(self):\n"
        "        assert True\n"
    )
    code_with_import = "import math\n\ndef test_edge(self):\n    assert math.isfinite(1)\n"
    inserted = triage_gate._insert_test_code(
        original, code_with_import, target_class="TestCalc")
    assert inserted.startswith('"""Module doc."""\nfrom __future__ import annotations\n')
    assert inserted.index("import math") > inserted.index("from __future__ import annotations")
    compile(inserted, "test_calc.py", "exec")
    assert "    def test_edge(self):\n        assert math.isfinite(1)\n" in inserted
    assert triage_gate._test_nodeids(
        "test_calc.py", code, target_class="TestCalc"
    ) == ["test_calc.py::TestCalc::test_edge"]


# 通过 stdio JSON-RPC 走完整 MCP 握手、tools/list、select 调用与未知方法 -32601,
# 验证 server 输出帧数与内容。
def test_mcp_stdio_protocol_and_select_tests(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "init", "-q"],
        cwd=repo, check=True,
    )
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A"],
        cwd=repo, check=True,
    )
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
        cwd=repo, check=True,
    )
    head = provenance.git_head_sha(str(repo))
    store.save_map(
        str(repo),
        result={"test_calc.py::test_add": {"calc.py": {"add"}}},
        ref=head,
        extras=MapExtras(
            funcmaps={"calc.py": {1: "add", 2: "add"}},
            import_time={"calc.py": set()},
        ),
    )
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b + 0\n", encoding="utf-8")

    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "ripple_select_tests", "arguments": {}},
        },
        {"jsonrpc": "2.0", "id": 4, "method": "unknown/method"},
    ]
    stdin = io.StringIO("\n".join(json.dumps(r) for r in requests) + "\n")
    stdout = io.StringIO()
    MCPServer(str(repo)).serve(stdin, stdout)
    lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert len(lines) == 4
    assert lines[0]["result"]["serverInfo"]["name"] == "ripple"
    tool_names = {t["name"] for t in lines[1]["result"]["tools"]}
    assert tool_names == {
        "ripple_select_tests",
        "ripple_run_affected",
        "ripple_probe_changes",
        "ripple_triage_blindspots",
    }
    select_res = json.loads(lines[2]["result"]["content"][0]["text"])
    assert select_res["ok"] is True
    assert "test_calc.py::test_add" in select_res["selected"]
    assert lines[3]["error"]["code"] == -32601


# 同函数多个未执行 span 聚合成一个 cluster;无 covering_tests 时按现有测试
# 耗时/文件回退选择测试文件。
def test_untested_function_aggregation_and_fallback_test_file(tmp_path):
    from rippletest.triage.agent.seed_context import build_seed_context

    (tmp_path / "calc.py").write_text(
        "def unused_fn(x):\n    y = x + 1\n    return y * 2\n",
        encoding="utf-8",
    )
    (tmp_path / "test_calc.py").write_text(
        "def test_existing():\n    assert True\n",
        encoding="utf-8",
    )
    artifact = {
        "durations": {"test_other.py::test_a": 0.01, "test_calc.py::test_existing": 0.02},
        "clusters": [],
        "unexecuted_branch_in_tested_func": [],
        "unexecuted_function": [
            {
                "path": "calc.py",
                "qualname": "unused_fn",
                "span": [2, 2],
                "diff_lines": [2],
                "gate_mutants": [{"mutant_id": "uf_001", "operator": "body_to_pass"}],
            },
            {
                "path": "calc.py",
                "qualname": "unused_fn",
                "span": [3, 3],
                "diff_lines": [3],
                "gate_mutants": [{"mutant_id": "uf_002", "operator": "body_to_pass"}],
            },
        ],
    }
    selected = _cluster_selection.select_clusters(
        artifact, include_untested_functions=True, max_items=5)
    assert len(selected) == 1
    assert selected[0]["span"] == [2, 3]
    assert len(selected[0]["evaluations"]) == 2

    seed = build_seed_context(_DummySandbox(str(tmp_path)), artifact, selected[0])
    assert seed.test_file == "test_calc.py"


# mutant_id 必须在 cluster.evaluations 中已注册,未知 id 报 ToolError。
def test_run_sandbox_probe_rejects_unknown_mutant_id(tmp_path):
    import pytest

    from rippletest.triage.agent.tools import ToolError

    cluster = {
        "cluster_id": "a.py:1",
        "path": "a.py",
        "lineno": 1,
        "primary_mutant_id": "m1",
        "evaluations": [{"mutant_id": "m1", "operator": "eq_flip"}],
    }
    ts = SandboxToolset(_DummySandbox(str(tmp_path)), {"durations": {}}, cluster)
    with pytest.raises(ToolError, match="unknown mutant_id"):
        ts.run_sandbox_probe("def test_p():\n    assert True\n", mutant_id="sem_999")


# 语义变异仅在目标函数范围内验证:首条注册为 primary,no-op 拒绝,
# 语法错误与越界行号分别返回 reason 或 ToolError。
def test_propose_semantic_mutant_registers_and_validates(tmp_path):
    import base64

    import pytest

    from rippletest.triage.agent.tools import ToolError

    (tmp_path / "calc.py").write_text(
        "def add(a, b):\n"
        "    return a + b\n"
        "\n"
        "def other(x):\n"
        "    return x\n",
        encoding="utf-8",
    )
    cluster = {
        "cluster_id": "calc.py:2",
        "path": "calc.py",
        "qualname": "add",
        "lineno": 2,
        "span": [2, 2],
        "covering_tests": [],
        "evaluations": [],
    }
    ts = SandboxToolset(_DummySandbox(str(tmp_path)), {"durations": {}}, cluster)
    accepted = ts.propose_semantic_mutant(
        2, 2, "    return a - b", rationale="sign flip")
    assert accepted["accepted"] is True
    assert accepted["mutant_id"] == "sem_001"
    assert accepted["registered_as"] == "primary"
    assert cluster["primary_mutant_id"] == "sem_001"
    entry = cluster["evaluations"][0]
    assert entry["operator"] == "semantic_hypothesis"
    assert base64.b64decode(entry["mut_b64"]) == b"    return a - b\n"

    no_op = ts.propose_semantic_mutant(2, 2, "    return a + b")
    assert no_op == {"accepted": False, "reason": "no_op_mutation"}
    syntax = ts.propose_semantic_mutant(2, 2, "return (")
    assert syntax["accepted"] is False
    assert syntax["reason"] == "syntax_error"
    with pytest.raises(ToolError, match="must stay within add"):
        ts.propose_semantic_mutant(5, 5, "    return x + 1")


# probe 流水线失败时 MCP 返回 ok=False 及 warnings,但预算参数仍需透传。
def test_mcp_probe_changes_handler_reports_pipeline_failure(
        tmp_path, monkeypatch):
    from types import SimpleNamespace

    from rippletest.mcp import tools as mcp_tools

    captured = {}

    def fake_execute_probe(root, req):
        captured["root"] = root
        captured["req"] = req
        return SimpleNamespace(
            exit_code=1, error="probe failed", warnings=["stale map"],
            artifact=None, artifact_path=None)

    monkeypatch.setattr(
        mcp_tools.probe_pipeline, "execute_probe", fake_execute_probe)
    result = mcp_tools.call_tool(
        str(tmp_path), "ripple_probe_changes", {"max_mutants": 3})
    assert result["ok"] is False
    assert result["error"] == "probe failed"
    assert result["warnings"] == ["stale map"]
    assert captured["req"].budget.max_mutants == 3


# 无 LLM key 时 triage 工具降级为 delegated_to_caller 并直接返回 clusters;
# probe 文件不存在时返回明确错误。
def test_mcp_triage_blindspots_delegates_without_llm_key(
        tmp_path, monkeypatch):
    from rippletest.mcp import tools as mcp_tools

    probe_file = tmp_path / "probe.json"
    probe_file.write_text("{}", encoding="utf-8")
    artifact = {
        "summary": {"survived": 1},
        "clusters": [{"cluster_id": "calc.py:2"}],
        "unexecuted_branch_in_tested_func": [],
        "unexecuted_function": [],
    }
    monkeypatch.setattr(
        mcp_tools.probe_artifact_builder, "load_probe_artifact",
        lambda path, verify_root=None: artifact)
    monkeypatch.setattr(mcp_tools, "client_from_env", lambda: None)
    result = mcp_tools.call_tool(
        str(tmp_path), "ripple_triage_blindspots",
        {"probe_file": str(probe_file)})
    assert result["ok"] is True
    assert result["mode"] == "delegated_to_caller"
    assert result["clusters"] == artifact["clusters"]

    missing = mcp_tools.call_tool(
        str(tmp_path), "ripple_triage_blindspots",
        {"probe_file": str(tmp_path / "missing.json")})
    assert missing["ok"] is False
    assert "probe artifact not found" in missing["error"]


# 相对 probe_file 以 MCP root 为基准解析,并把 root 作为 verify_root 传给加载器。
def test_mcp_triage_blindspots_resolves_relative_probe_under_root(
        tmp_path, monkeypatch):
    from rippletest.mcp import tools as mcp_tools

    repo = tmp_path / "repo"
    (repo / ".ripple").mkdir(parents=True)
    (repo / ".ripple" / "probe.json").write_text("{}", encoding="utf-8")
    seen = {}

    def fake_load(path, verify_root=None):
        seen["path"] = path
        seen["root"] = verify_root
        return {"summary": {}, "clusters": []}

    monkeypatch.setattr(
        mcp_tools.probe_artifact_builder, "load_probe_artifact", fake_load)
    monkeypatch.setattr(mcp_tools, "client_from_env", lambda: None)
    result = mcp_tools.call_tool(
        str(repo), "ripple_triage_blindspots",
        {"probe_file": ".ripple/probe.json"})
    assert result["ok"] is True
    assert seen["path"] == str(repo / ".ripple" / "probe.json")
    assert seen["root"] == str(repo)


# 绝对路径越出仓库 root 的 probe 文件必须拒绝,防止读取外部文件。
def test_mcp_triage_blindspots_rejects_probe_outside_root(
        tmp_path, monkeypatch):
    from rippletest.mcp import tools as mcp_tools

    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "probe.json"
    outside.write_text("{}", encoding="utf-8")
    result = mcp_tools.call_tool(
        str(repo), "ripple_triage_blindspots",
        {"probe_file": str(outside)})
    assert result["ok"] is False
    assert "inside the repository root" in result["error"]


# 返回给模型的列表最多 50 项并带 *_truncated 标志,避免响应过大。
def test_mcp_lists_are_bounded(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from rippletest.mcp import tools as mcp_tools

    rows = [{"path": "a.py", "qualname": f"f{i}"} for i in range(60)]
    outcome = SimpleNamespace(
        exit_code=0, error=None, warnings=[], artifact_path="probe.json",
        artifact={
            "summary": {}, "clusters": [],
            "unexecuted_branch_in_tested_func": rows,
            "unexecuted_function": rows,
        },
    )
    monkeypatch.setattr(
        mcp_tools.probe_pipeline, "execute_probe",
        lambda *args, **kwargs: outcome)
    result = mcp_tools.call_tool(
        str(tmp_path), "ripple_probe_changes", {})
    assert len(result["unexecuted_branch_in_tested_func"]) == 50
    assert len(result["unexecuted_function"]) == 50
    assert result["unexecuted_branch_in_tested_func_truncated"] is True
    assert result["unexecuted_function_truncated"] is True


# MCP 协议版本协商需回显客户端支持版本;未知版本回退到默认 2024-11-05。
def test_mcp_negotiates_supported_protocol_version(tmp_path):
    server = MCPServer(str(tmp_path))
    response = server.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-03-26"},
    })
    assert response["result"]["protocolVersion"] == "2025-03-26"
    fallback = server.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "initialize",
        "params": {"protocolVersion": "unknown-version"},
    })
    assert fallback["result"]["protocolVersion"] == "2024-11-05"


# run_affected 子进程输出必须封装进 JSON-RPC 结果,不能泄漏到 server stdout。
def test_mcp_run_affected_captures_output_without_polluting_stdout(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "init", "-q"],
        cwd=repo, check=True,
    )
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A"],
        cwd=repo, check=True,
    )
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
        cwd=repo, check=True,
    )
    head = provenance.git_head_sha(str(repo))
    store.save_map(
        str(repo),
        result={"test_calc.py::test_add": {"calc.py": {"add"}}},
        ref=head,
        extras=MapExtras(
            funcmaps={"calc.py": {1: "add", 2: "add"}},
            import_time={"calc.py": set()},
        ),
    )
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b + 0\n", encoding="utf-8")
    req = {
        "jsonrpc": "2.0",
        "id": 10,
        "method": "tools/call",
        "params": {"name": "ripple_run_affected", "arguments": {}},
    }
    stdin = io.StringIO(json.dumps(req) + "\n")
    stdout = io.StringIO()
    MCPServer(str(repo)).serve(stdin, stdout)
    frames = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert len(frames) == 1
    payload = json.loads(frames[0]["result"]["content"][0]["text"])
    assert payload["ok"] is True
    assert payload["exit_code"] == 0
    assert "passed" in payload["output_tail"]


# 同文件两个良性 patch 可顺序应用并通过沙箱基线验证,标为 reconcile_verified。
def test_reconcile_same_file_patches_verifies_with_sandbox(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from rippletest.runtime import sandbox as sandbox_module
    from rippletest.triage.decision import _gate_exec, patch

    test_file = tmp_path / "test_calc.py"
    test_file.write_text(
        "def test_one():\n    assert True\n", encoding="utf-8")
    patch_one = tmp_path / "one.patch"
    patch_two = tmp_path / "two.patch"
    for path, name in ((patch_one, "test_a"), (patch_two, "test_b")):
        path.write_text(
            "# ripple triage patch — human review required\n\n"
            "--- a/test_calc.py\n+++ b/test_calc.py\n"
            f"@@ -1,2 +1,4 @@\n+def {name}():\n+    assert True\n",
            encoding="utf-8",
        )
    items = [
        {"gate_detail": {"patch_path": str(patch_one)}, "verdict": "needs_test"},
        {"gate_detail": {"patch_path": str(patch_two)}, "verdict": "needs_test"},
    ]
    monkeypatch.setattr(
        _gate_exec,
        "get_or_run_baseline",
        lambda *args, **kwargs: (0, ""),
    )
    monkeypatch.setattr(
        sandbox_module,
        "run_sandbox_pytest",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0, stdout="", stderr=""),
    )
    sandbox_wt = SimpleNamespace(worktree_root=str(tmp_path))
    patch.reconcile_same_file_patches(
        str(tmp_path), str(tmp_path), items, sandbox_wt=sandbox_wt)
    assert items[0]["gate_detail"]["reconcile_verified"] is True
    assert items[1]["gate_detail"]["reconcile_verified"] is True
