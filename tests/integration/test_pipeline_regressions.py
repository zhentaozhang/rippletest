import base64
import os

import pytest

from rippletest.cli.config import apply_parser_defaults, load_pyproject_ripple_config
from rippletest.core import resolve
from rippletest.eval.base_record import _BASE_MAP_CACHE, record_base_map
from rippletest.eval.poison import inject_mutation_commit, run_poison_case
from rippletest.eval.replay import run_replay_case
from rippletest.probe import accounting, coverage_bridge, mutation, operators
from rippletest.probe.budget import ProbeBudget
from rippletest.runtime import target_isolation
from rippletest.runtime.sandbox import SandboxWorktree
from rippletest.triage.agent._observe_runtime import OBSERVE_HEADER
from rippletest.triage.agent.llm import (
    FakeLLMClient,
    LLMResponse,
    OpenAICompatibleClient,
)
from rippletest.triage.agent.loop import run_item_loop
from rippletest.triage.agent.seed_context import build_seed_context
from rippletest.triage.agent.tools import SandboxToolset
from rippletest.triage.decision.gate import gate_needs_review_decision
from rippletest.triage.decision.models import (
    TriageDecision,
    validate_decision_mechanics,
)
from tests.helpers import commit, git, write

# 端到端 pipeline 回归:覆盖 resolve/selection/probe/triage/poison/eval 各阶段
# 的边界约束,使用真实 git 与沙箱,标记 slow。
pytestmark = pytest.mark.slow


# 新增顶层函数/装饰函数/类方法无法映射旧 funcmaps 时,都应升级为 module change。
def test_resolve_new_top_level_function_escalates_like_decorated_and_method(
        tmp_path):
    (tmp_path / "mod.py").write_text(
        "def old():\n    return 1\n\n"
        "def new_plain():\n    return 2\n",
        encoding="utf-8",
    )
    old_map = {1: "old", 2: "old"}
    fc, mf = resolve.changed_functions(
        {"mod.py": {"mod": set(), "ins": {4, 5}}},
        ref="deadbeef", cwd=str(tmp_path),
        funcmaps={"mod.py": old_map},
        new_changes={"mod.py": {4, 5}},
    )
    assert fc == {"mod.py": {"new_plain"}}
    assert mf == {"mod.py"}

    (tmp_path / "dec.py").write_text(
        "def old():\n    return 1\n\n"
        "@register\ndef hooked():\n    return 2\n",
        encoding="utf-8",
    )
    _, mf_dec = resolve.changed_functions(
        {"dec.py": {"mod": set(), "ins": {4, 5, 6}}},
        ref="deadbeef", cwd=str(tmp_path),
        funcmaps={"dec.py": old_map},
        new_changes={"dec.py": {4, 5, 6}},
    )
    assert "dec.py" in mf_dec

    (tmp_path / "cls.py").write_text(
        "class C:\n    def old(self):\n        return 1\n\n"
        "    def override(self):\n        return 2\n",
        encoding="utf-8",
    )
    _, mf_cls = resolve.changed_functions(
        {"cls.py": {"mod": set(), "ins": {5, 6}}},
        ref="deadbeef", cwd=str(tmp_path),
        funcmaps={"cls.py": {2: "C.old", 3: "C.old"}},
        new_changes={"cls.py": {5, 6}},
    )
    assert "cls.py" in mf_cls


# 装饰器行变化会改变函数对象,即使 map 已烘焙 funcmaps 也必须按 module 级处理。
def test_decorator_change_with_baked_funcmaps_is_module_level(tmp_path):
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {"dec.py": "@decorator\ndef f():\n    return 1\n"})
    git(root, "init", "-q")
    commit(root, "base")
    _, module_files = resolve.changed_functions(
        {"dec.py": {"mod": {1}, "ins": set()}},
        ref="HEAD",
        cwd=root,
        funcmaps={"dec.py": {1: "f", 2: "f", 3: "f"}},
    )
    assert "dec.py" in module_files


# 多行 raise 应生成 raise_to_pass 变异;tests 子包内文件归 test_file,
# 而源码/外部路径中的 testing 目录不应被误判为测试。
def test_multiline_raise_operator_and_nested_tests_classification():
    src = (
        "def f(x):\n"
        "    if x < 0:\n"
        "        raise ValueError(\n"
        "            f'bad {x}'\n"
        "        )\n"
        "    return x\n"
    )
    cands = operators.generate_mutants(src, tier="core")
    assert any(c.operator == "raise_to_pass" for c in cands)
    assert accounting.classify_file_role("pkg/tests/helpers.py", ".", set()) == "test_file"
    assert accounting.classify_file_role("src/pkg/testing/client.py", "src", set()) == "source"


# PEP 420 namespace 包位于 src/ 下时,目标包检测需识别实际包名。
def test_detect_target_pkgs_handles_pep420_namespace_under_src(tmp_path):
    ns_dir = tmp_path / "src" / "myns" / "sub"
    ns_dir.mkdir(parents=True)
    (ns_dir / "__init__.py").write_text("", encoding="utf-8")
    pkgs = target_isolation.detect_target_pkgs(str(tmp_path), "src", [])
    assert "myns" in pkgs


# ripple_observe 的值序列化对 set/frozenset 要确定性排序,避免哈希随机导致假分歧。
def test_observe_canonicalizes_sets_deterministically():
    ns = {}
    exec(OBSERVE_HEADER, ns)
    canonical = ns["_canonical"]
    assert canonical({"b", "a"}) == canonical({"a", "b"})
    assert canonical(frozenset({2, 1})) == canonical(frozenset({1, 2}))


# 模型引用被变异的那一行代码作为契约属于循环论证,不得视为独立契约。
def test_models_rejects_self_quoting_mutated_line():
    src = (
        "def check(x):\n"
        "    if x > 10:\n"
        "        return 'big'\n"
        "    return 'small'\n"
    )
    dec = {
        "cluster_id": "calc.py:2", "gap_kind": "survived",
        "verdict": "needs_test", "oracle_basis": "explicit_contract",
        "rationale": "follows code",
        "contract_quote": "if x > 10:",
        "test_function_code": "def test_b():\n    assert True\n",
    }
    result = validate_decision_mechanics(
        dec, target_source=src, mutated_snippets=["if x > 10:"])
    assert not result.ok
    assert any("implementation code" in e for e in result.errors)

    res_ok = validate_decision_mechanics(
        {**dec, "contract_quote": "must return big above 10"},
        target_source=src,
        commit_msg="must return big above 10",
        mutated_snippets=["if x > 10:"],
    )
    assert res_ok.ok and res_ok.decision.citation_verified is True


# 引用被变异行上的注释不属于独立契约,必须拒绝。
def test_models_rejects_comment_on_mutated_line():
    src = (
        "def check(x):\n"
        "    if x > 10:  # must return big\n"
        "        return 'big'\n"
        "    return 'small'\n"
    )
    dec = {
        "cluster_id": "calc.py:2", "gap_kind": "survived",
        "verdict": "needs_test", "oracle_basis": "explicit_contract",
        "rationale": "comment on mutated line",
        "contract_quote": "must return big",
        "test_function_code": "def test_b():\n    assert True\n",
    }
    result = validate_decision_mechanics(
        dec, target_source=src,
        mutated_snippets=["if x > 10:  # must return big"],
        require_independent_contract=True,
    )
    assert not result.decision.citation_verified
    assert any("implementation code" in e for e in result.errors)


# max_tokens 只限制单次回复长度,不能误当作整条 triage 的总 token 预算。
def test_per_turn_max_tokens_is_capped_not_total_budget(tmp_path):
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "calc.py": "def check(x):\n    return 'small'\n",
        "test_calc.py": "from calc import check\n\ndef test_s():\n    assert check(1) == 'small'\n",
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
    })
    head = commit(root, "head")
    with open(os.path.join(root, "calc.py"), "rb") as fh:
        raw = fh.read()
    pos = raw.index(b">=")
    cluster = {
        "cluster_id": "calc.py:2", "gap_kind": "survived",
        "path": "calc.py", "qualname": "check", "lineno": 2,
        "span": [2, 2], "covering_tests": ["test_calc.py::test_s"],
        "primary_mutant_id": "m1",
        "evaluations": [{
            "mutant_id": "m1", "operator": "cmp_boundary", "priority": 1,
            "byte_start": pos, "byte_end": pos + 2,
            "orig_b64": base64.b64encode(b">=").decode(),
            "mut_b64": base64.b64encode(b">").decode(),
            "orig_preview": "if x >= 10:", "mut_preview": "if x > 10:",
            "status": "survived",
        }],
    }
    artifact = {
        "base_ref": base, "head_sha": head, "source_rel": ".",
        "git_log_summary": "head", "durations": {"test_calc.py::test_s": 0.01},
        "clusters": [cluster],
    }
    fake = FakeLLMClient([LLMResponse(tool_calls=[{
        "id": "1", "name": "submit_decision",
        "arguments": {"verdict": "unknown", "oracle_basis": "unknown", "rationale": "stop"},
    }])])
    with SandboxWorktree.for_head(root) as sandbox_wt:
        seed = build_seed_context(sandbox_wt, artifact, cluster)
        with SandboxToolset(sandbox_wt, artifact, cluster, anchor_test_file="test_calc.py") as ts:
            run_item_loop(fake, ts, artifact, cluster, seed, max_tokens=50000)
    assert fake.calls[0]["max_tokens"] == 4096

    client = OpenAICompatibleClient("k", "http://local/v1", "m", max_completion_tokens=2048)
    assert client.max_completion_tokens == 2048


# 多 worker probe 产出一致结果;磁盘 map 缓存与 replay 函数校验保持正确。
def test_probe_workers_and_disk_map_cache_and_replay_fn_check(tmp_path):
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "calc.py": "def a(x):\n    return 1\n\ndef b(x):\n    return 1\n",
        "test_calc.py": (
            "from calc import a, b\n\n"
            "def test_a():\n    assert a(1) == 1\n\n"
            "def test_b():\n    assert b(1) == 1\n"
        ),
    })
    git(root, "init", "-q")
    c1 = commit(root, "base")
    write(root, {
        "calc.py": (
            "def a(x):\n"
            "    if x >= 10:\n"
            "        return 2\n"
            "    return 1\n\n"
            "def b(x):\n"
            "    if x >= 20:\n"
            "        return 2\n"
            "    return 1\n"
        ),
    })
    c2 = commit(root, "head")

    cache_dir = str(tmp_path / "map-cache")
    with SandboxWorktree.for_ref(root, c1) as sandbox_wt:
        rc1, out1 = record_base_map(root, sandbox_wt.worktree_root, ".", map_cache_dir=cache_dir)
        assert rc1 == 0, out1
    assert os.listdir(cache_dir)
    _BASE_MAP_CACHE.clear()
    with SandboxWorktree.for_ref(root, c1) as sandbox_wt:
        rc2, out2 = record_base_map(root, sandbox_wt.worktree_root, ".", map_cache_dir=cache_dir)
        assert rc2 == 0 and out2 == ""

    with SandboxWorktree.for_ref(root, c2) as sandbox_wt:
        bridge = coverage_bridge.collect_head_coverage(
            sandbox_wt, c1, {"test_calc.py::test_a", "test_calc.py::test_b"})
        r1 = mutation.evaluate_mutants(sandbox_wt, bridge, ProbeBudget(workers=1))
        r2 = mutation.evaluate_mutants(sandbox_wt, bridge, ProbeBudget(workers=2))
        assert [e.status for e in r1.evaluations] == [e.status for e in r2.evaluations]

    rec = run_replay_case(
        {"repo": root, "base": c1, "head": c2, "case_id": "fn1"},
        verify_survivor_false_negative_sample=1, map_cache_dir=cache_dir,
    )
    assert rec["survivor_fn_checked"] == 1
    assert rec["survivor_fn_missed"] == 0


# poison 支持 B2 arm;pyproject [tool.ripple] 默认值注入 CLI,显式参数优先。
def test_poison_supports_b2_arm_and_pyproject_config_defaults(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        "[tool.ripple]\nmax_mutants = 12\nworkers = 3\n", encoding="utf-8")
    cfg = load_pyproject_ripple_config(str(tmp_path))
    assert cfg["max_mutants"] == 12 and cfg["workers"] == 3

    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--max-mutants", type=int, default=50)
    p.add_argument("--workers", type=int, default=1)
    apply_parser_defaults(p, cfg, ("max_mutants", "workers"))
    assert p.parse_args([]).max_mutants == 12
    assert p.parse_args(["--max-mutants", "7"]).max_mutants == 7

    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "calc.py": "def check(x):\n    return 'small'\n",
        "test_calc.py": "from calc import check\n\ndef test_s():\n    assert check(1) == 'small'\n",
    })
    git(root, "init", "-q")
    p_sha = commit(root, "P")
    write(root, {
        "calc.py": "def check(x):\n    if x >= 10:\n        return 'big'\n    return 'small'\n",
    })
    c_sha = commit(root, "C")
    with open(os.path.join(root, "calc.py"), "rb") as fh:
        c_raw = fh.read()
    pos = c_raw.index(b">=")
    b_sha = inject_mutation_commit(
        root, c_sha, "calc.py",
        {"byte_start": pos, "byte_end": pos + 2,
         "orig_b64": base64.b64encode(b">=").decode(),
         "mut_b64": base64.b64encode(b">").decode(),
         "operator": "cmp_boundary", "lineno": 2})
    fake = FakeLLMClient([LLMResponse(tool_calls=[{
        "id": "1", "name": "submit_decision",
        "arguments": {"verdict": "unknown", "oracle_basis": "unknown", "rationale": "stop"},
    }])])
    rows = run_poison_case(
        {"repo": root, "base": p_sha, "head": b_sha, "clean": c_sha,
         "site": {"path": "calc.py", "lineno": 2}, "case_id": "p1"},
        fake, patches_dir=str(tmp_path / "p"), arms=("B2",),
    )
    assert len(rows) == 1 and rows[0]["arm"] == "B2"
    assert len(fake.calls[0]["tools"]) == 1
    assert fake.calls[0]["tools"][0]["function"]["name"] == "submit_decision"


# needs_review gate 复用更早 probe 时仍需补跑 base,并正确生成 fixture scaffold 种子上下文。
def test_gate_needs_review_decision_runs_base_for_earlier_probe_and_seed_scaffolding(tmp_path):
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "conftest.py": "import pytest\n\n@pytest.fixture\ndef sample_val():\n    return 10\n",
        "calc.py": "def check(x):\n    return 'small'\n",
        "test_calc.py": "from calc import check\n\ndef test_s():\n    assert check(1) == 'small'\n",
    })
    git(root, "init", "-q")
    base = commit(root, "base")
    write(root, {
        "calc.py": "def check(x):\n    if x >= 10:\n        return 'big'\n    return 'small'\n",
    })
    head = commit(root, "head")
    with open(os.path.join(root, "calc.py"), "rb") as fh:
        raw = fh.read()
    pos = raw.index(b">=")
    cluster = {
        "cluster_id": "calc.py:2", "gap_kind": "survived",
        "path": "calc.py", "qualname": "check", "lineno": 2,
        "span": [2, 2], "covering_tests": ["test_calc.py::test_s"],
        "primary_mutant_id": "m1",
        "evaluations": [{
            "mutant_id": "m1", "operator": "cmp_boundary", "priority": 1,
            "byte_start": pos, "byte_end": pos + 2,
            "orig_b64": base64.b64encode(b">=").decode(),
            "mut_b64": base64.b64encode(b">").decode(),
            "orig_preview": "if x >= 10:", "mut_preview": "if x > 10:",
            "status": "survived",
        }],
    }
    artifact = {
        "base_ref": base, "head_sha": head, "source_rel": ".",
        "git_log_summary": "head", "durations": {"test_calc.py::test_s": 0.01},
        "clusters": [cluster],
    }
    with SandboxWorktree.for_head(root) as sandbox_wt:
        seed = build_seed_context(sandbox_wt, artifact, cluster)
        assert "from calc import check" in seed.covering_test_source
        assert "sample_val()" in seed.covering_test_source
        with SandboxToolset(sandbox_wt, artifact, cluster, anchor_test_file="test_calc.py") as ts:
            ts.run_sandbox_probe(
                "from calc import check\n\ndef test_p():\n    ripple_observe_call('b10', check, 10)\n",
                include_base=False,
            )
            ts.run_sandbox_probe(
                "from calc import check\n\ndef test_p():\n    ripple_observe_call('same', check, 1)\n",
                include_base=False,
            )
            dec = TriageDecision(
                cluster_id="calc.py:2", gap_kind="survived",
                verdict="needs_review", oracle_basis="conflict_or_undefined",
                rationale="ambiguous boundary",
            )
            gate = gate_needs_review_decision(dec, toolset=ts)
            assert gate.passed, gate.errors
            assert gate.counterexample["base_status"] == "passed"


# strict oracle 只接受目标行契约/docstring 或说明文本,拒绝相邻非变异实现行;
# docstring 引用则可通过 citation 校验。
def test_strict_oracle_rejects_adjacent_non_mutated_code_line():
    src = (
        "def check(x):\n"
        '    """Return big when x is at least ten."""\n'
        "    if x >= 10:\n"
        "        return 'very_big_value'\n"
        "    return 'small'\n"
    )
    code_quote_dec = TriageDecision(
        cluster_id="calc.py:3", gap_kind="survived",
        verdict="needs_test", oracle_basis="explicit_contract",
        rationale="quotes adjacent return line",
        contract_quote="return 'very_big_value'",
        test_function_code="def test_x():\n    assert check(10) == 'very_big_value'\n",
    )
    res_bad = validate_decision_mechanics(
        code_quote_dec, target_source=src, target_line=3,
        mutated_snippets=("if x >= 10:",),
    )
    assert not res_bad.decision.citation_verified
    assert any("implementation code" in e for e in res_bad.errors)

    doc_quote_dec = code_quote_dec.model_copy(
        update={"contract_quote": "Return big when x is at least ten."})
    res_ok = validate_decision_mechanics(
        doc_quote_dec, target_source=src, target_line=3,
        mutated_snippets=("if x >= 10:",),
    )
    assert res_ok.decision.citation_verified
    assert not res_ok.errors


# base map 磁盘缓存路径必须包含 MAP_SCHEMA_VERSION,升级 schema 后自动失效旧缓存。
def test_base_map_disk_cache_key_tracks_map_schema_version(tmp_path, monkeypatch):
    from rippletest.core import store
    from rippletest.eval import base_record
    args = (
        str(tmp_path / "cache"), str(tmp_path / "repo"), "abc123", "."
    )
    current = base_record._disk_cache_path(*args)
    monkeypatch.setattr(store, "MAP_SCHEMA_VERSION", store.MAP_SCHEMA_VERSION + 1)
    updated = base_record._disk_cache_path(*args)
    assert current != updated


# 多线程并发 record_base_map 需 singleflight 合并为一次底层运行,
# 并让所有等待者得到有效 map 结果。
def test_base_record_singleflight_deduplicates_concurrent_calls(tmp_path, monkeypatch):
    import time
    from concurrent.futures import ThreadPoolExecutor

    from rippletest.core import provenance
    from rippletest.eval import base_record

    base_record._BASE_MAP_CACHE.clear()
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {"a.py": "x = 1\n"})
    git(root, "init", "-q")
    commit(root, "init")

    from types import SimpleNamespace
    calls = {"n": 0}

    def fake_run_process(cmd, *, cwd=None, env=None, timeout=None):
        calls["n"] += 1
        time.sleep(0.05)
        os.makedirs(os.path.join(cwd, ".ripple"), exist_ok=True)
        with open(os.path.join(cwd, ".ripple", "map.json"), "w", encoding="utf-8") as fh:
            fh.write('{"version": 1, "ref": "HEAD", "tests": {}, "durations": {}}')
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(base_record, "run_process", fake_run_process)
    wts = []
    for i in range(4):
        worktree = str(tmp_path / f"wt_{i}")
        os.makedirs(worktree)
        wts.append(worktree)
    head = git(root, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(provenance, "git_head_sha", lambda _wt: head)

    with ThreadPoolExecutor(max_workers=4) as exc:
        result = list(exc.map(lambda w: base_record.record_base_map(root, w, "."), wts))
    assert all(rc == 0 for rc, _ in result)
    assert calls["n"] == 1
    assert all(os.path.isfile(os.path.join(w, ".ripple", "map.json")) for w in wts)


# triage 多 worker 并行结果应与串行一致,ablation 各 arm 也可并行执行。
def test_parallel_triage_workers_and_ablation_parallel_arms(tmp_path):
    from rippletest.eval.ablation import run_ablation_case
    from rippletest.triage.agent.loop import run_triage_from_artifact

    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "calc.py": "def a(x):\n    return 0\n\ndef b(x):\n    return 0\n",
        "test_calc.py": (
            "from calc import a, b\n\n"
            "def test_both():\n    assert a(1) == 0\n    assert b(1) == 0\n"
        ),
    })
    git(root, "init", "-q")
    base = commit(root, "base")
    write(root, {
        "calc.py": (
            "def a(x):\n    if x >= 10:\n        return 1\n    return 0\n\n"
            "def b(x):\n    if x >= 20:\n        return 2\n    return 0\n"
        ),
    })
    head = commit(root, "head")
    with open(os.path.join(root, "calc.py"), "rb") as fh:
        raw = fh.read()
    p1 = raw.index(b">=")
    p2 = raw.index(b">=", p1 + 2)
    c1 = {
        "cluster_id": "calc.py:2", "gap_kind": "survived",
        "path": "calc.py", "qualname": "a", "lineno": 2, "span": [2, 2],
        "covering_tests": ["test_calc.py::test_both"], "primary_mutant_id": "m1",
        "evaluations": [{
            "mutant_id": "m1", "operator": "cmp_boundary", "priority": 1,
            "byte_start": p1, "byte_end": p1 + 2,
            "orig_b64": base64.b64encode(b">=").decode(),
            "mut_b64": base64.b64encode(b">").decode(),
            "orig_preview": "if x >= 10:", "mut_preview": "if x > 10:",
            "status": "survived",
        }],
    }
    c2 = {
        "cluster_id": "calc.py:7", "gap_kind": "survived",
        "path": "calc.py", "qualname": "b", "lineno": 7, "span": [7, 7],
        "covering_tests": ["test_calc.py::test_both"], "primary_mutant_id": "m2",
        "evaluations": [{
            "mutant_id": "m2", "operator": "cmp_boundary", "priority": 1,
            "byte_start": p2, "byte_end": p2 + 2,
            "orig_b64": base64.b64encode(b">=").decode(),
            "mut_b64": base64.b64encode(b">").decode(),
            "orig_preview": "if x >= 20:", "mut_preview": "if x > 20:",
            "status": "survived",
        }],
    }
    artifact = {
        "base_ref": base, "head_sha": head, "source_rel": ".",
        "git_log_summary": "head", "durations": {"test_calc.py::test_both": 0.01},
        "clusters": [c1, c2],
    }
    resp = LLMResponse(
        tool_calls=[{
            "id": "1", "name": "submit_decision",
            "arguments": {"verdict": "unknown", "oracle_basis": "unknown", "rationale": "ok"},
        }],
        prompt_tokens=10, completion_tokens=5,
    )
    with SandboxWorktree.for_head(root) as sandbox_wt:
        out = run_triage_from_artifact(
            sandbox_wt, artifact, FakeLLMClient([resp, resp]),
            max_items=2, triage_workers=2,
            patches_dir=str(tmp_path / "p_triage"),
        )
    assert [item["cluster_id"] for item in out["items"]] == ["calc.py:2", "calc.py:7"]

    fake_abl = FakeLLMClient([
        LLMResponse(content='{"test_function_code": "def test_n(): assert True"}'),
        resp, resp,
    ])
    fake_abl.seed = 999
    abl_rows = run_ablation_case(
        {"repo": root, "base": base, "head": head, "case_id": "abl1", "workers": 1},
        fake_abl, patches_dir=str(tmp_path / "p_abl"),
        max_items=1, parallel_arms=True,
    )
    assert [r["arm"] for r in abl_rows] == ["B0", "B1", "B2", "B3"]
    assert fake_abl.seed == 999


# M3 readiness 汇总 survivor_fn 指标;manifest 展开支持 workers 参数并保持顺序/内容。
def test_metrics_survivor_fn_and_manifest_workers(tmp_path):
    from rippletest.eval.manifest import expand_manifest
    from rippletest.eval.metrics import evaluate_m3_readiness, render_replay_markdown

    records = [
        {"evaluated_mutants": 2, "probe_only_sec": 1.0, "head_run_sec": 0.5,
         "survivor_fn_checked": 2, "survivor_fn_missed": 1},
        {"evaluated_mutants": 1, "probe_only_sec": 2.0, "head_run_sec": 0.5,
         "survivor_fn_checked": 1, "survivor_fn_missed": 0},
    ]
    readiness = evaluate_m3_readiness(records)
    assert readiness["survivor_fn_checked"] == 3
    assert readiness["survivor_fn_missed"] == 1
    assert readiness["survivor_fn_rate"] == round(1 / 3, 4)
    md = render_replay_markdown(records, readiness)
    assert "survivor FN audit: 1/3 missed" in md

    repo = str(tmp_path / "r")
    os.makedirs(repo)
    cases = expand_manifest([{"repo": repo, "head": "HEAD", "workers": 4}])
    assert cases[0]["workers"] == 4


# hunk body 内以 ---/+++ 开头的内容行不能被误识别为文件头。
def test_changed_lines_ignores_diff_headers_in_body():
    from rippletest.core.diff import _changed_lines_dict, new_side_lines_from_diff

    fake_diff = (
        "diff --git a/doc.md b/doc.md\n"
        "--- a/doc.md\n"
        "+++ b/doc.md\n"
        "@@ -1,2 +1,2 @@\n"
        "--- fake_deleted_header\n"
        "+++ fake_added_header\n"
        "@@ -10 +10 @@\n"
        "-old\n"
        "+new\n"
    )
    old_map = _changed_lines_dict(fake_diff)
    new_map = new_side_lines_from_diff(fake_diff)
    assert set(old_map) == {"doc.md"} and 10 in old_map["doc.md"]["mod"]
    assert set(new_map) == {"doc.md"} and 10 in new_map["doc.md"]


# 字符串字面量含 U+2028 行分隔符时,后续 True 变异的字节偏移仍需准确指向源码。
def test_operator_offsets_handle_line_separator_in_string_literal():
    from rippletest.probe.operators import generate_mutants_detailed

    src_u2028 = 's = "a\u2028b"\nx = True\ny = True\n'.encode()
    gen = generate_mutants_detailed(src_u2028, tier="all", filename="u.py")
    by_line = {c.lineno: c for c in gen.candidates}
    assert 2 in by_line and 3 in by_line
    assert src_u2028[by_line[2].byte_start:by_line[2].byte_end] == b"True"
    assert src_u2028[by_line[3].byte_start:by_line[3].byte_end] == b"True"
    assert by_line[2].byte_start < by_line[3].byte_start


# decision 自带 citation_verified=True 不可信需清零;字符串里的 # 不是注释,
# 不能据此把实现代码当契约引用。
def test_decision_mechanics_rejects_spoofed_citation_and_hash_in_string():
    spoof = validate_decision_mechanics({
        "cluster_id": "a.py:1", "gap_kind": "survived",
        "verdict": "unknown", "oracle_basis": "unknown",
        "rationale": "spoof", "citation_verified": True,
    })
    assert not spoof.decision.citation_verified
    str_hash = 'def f(x):\n    u = "http://a#return x + 1"\n    return x\n'
    res_hash = validate_decision_mechanics(
        {
            "cluster_id": "a.py:3", "gap_kind": "survived",
            "verdict": "needs_test", "oracle_basis": "explicit_contract",
            "rationale": "fake comment",
            "contract_quote": "return x + 1",
            "test_function_code": "def test_f():\n    assert True\n",
        },
        target_source=str_hash, require_independent_contract=True,
    )
    assert not res_hash.decision.citation_verified


# safe_path 需解析 symlink 真实目标,普通文件名指向 .env 也必须拒绝。
def test_safe_path_rejects_symlink_to_env(tmp_path):
    from rippletest.triage.agent.seed_context import ToolError, safe_path

    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")
    os.symlink(tmp_path / ".env", tmp_path / "innocent.py")
    with pytest.raises(ToolError):
        safe_path(str(tmp_path), "innocent.py")


# 空 operator 归为 unknown 对称性;head+probe 耗时按 case 求和后取中位数。
def test_operator_symmetry_unknown_and_per_case_timing_p50():
    from rippletest.eval.metrics import evaluate_m3_readiness
    from rippletest.eval.poison_score import classify_operator_symmetry

    assert classify_operator_symmetry("") == "unknown"
    r = evaluate_m3_readiness([
        {"evaluated_mutants": 1, "head_run_sec": 1.0, "probe_only_sec": 10.0},
        {"evaluated_mutants": 1, "head_run_sec": 10.0, "probe_only_sec": 1.0},
        {"evaluated_mutants": 1, "head_run_sec": 2.0, "probe_only_sec": 2.0},
    ])
    assert r["head_plus_probe_sec_p50"] == 11.0
