
import base64
import os
import subprocess

import pytest

from rippletest.runtime.sandbox import SandboxWorktree
from rippletest.triage.agent.tools import SandboxToolset
from rippletest.triage.decision.gate import (
    VerificationBadge,
    gate_needs_review_decision,
    gate_needs_test_decision,
)
from rippletest.triage.decision.models import (
    TriageDecision,
    validate_decision_mechanics,
)
from tests.helpers import commit, git, write


# 构造 base->head 变更仓库;existing_failure 用于验证已有失败测试的基线兼容。
def _repo(tmp_path, *, existing_failure=False):
    root = str(tmp_path / "repo")
    os.makedirs(root)
    extra = (
        "\ndef test_existing_fail():\n    assert False\n"
        if existing_failure else ""
    )
    write(root, {
        "calc.py": "def check(x):\n    return 'small'\n",
        "test_calc.py": (
            "from calc import check\n\n"
            "def test_small():\n"
            "    assert check(1) == 'small'\n" + extra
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
    })
    head = commit(root, "head")
    return root, base, head


# 构造一个 primary 变异与两个存活 sibling 的 cluster,验证 sibling kill 统计。
def _cluster(root):
    with open(os.path.join(root, "calc.py"), "rb") as fh:
        raw = fh.read()
    start = raw.index(b">=")
    end = start + 2
    base_eval = {
        "operator": "cmp_boundary", "priority": 1,
        "byte_start": start, "byte_end": end,
        "orig_b64": base64.b64encode(b">=").decode(),
        "orig_preview": "if x >= 10:",
    }
    primary = {**base_eval, "mutant_id": "m_primary",
               "mut_b64": base64.b64encode(b">").decode(),
               "mut_preview": "if x > 10:", "status": "survived"}
    sibling_less = {**base_eval, "mutant_id": "m_less",
                    "mut_b64": base64.b64encode(b"<").decode(),
                    "mut_preview": "if x < 10:", "status": "survived"}
    sibling_leq = {**base_eval, "mutant_id": "m_leq",
                   "mut_b64": base64.b64encode(b"<=").decode(),
                   "mut_preview": "if x <= 10:", "status": "survived"}
    return {
        "cluster_id": "calc.py:2", "gap_kind": "survived",
        "path": "calc.py", "qualname": "check", "lineno": 2,
        "span": [2, 2], "covering_tests": ["test_calc.py::test_small"],
        "primary_mutant_id": "m_primary",
        "evaluations": [primary, sibling_less, sibling_leq],
    }


# gate 所需的最小 artifact:base/head 标识与测试耗时。
def _artifact(base, root):
    return {
        "base_ref": base,
        "head_sha": git(root, "rev-parse", "HEAD"),
        "source_rel": ".",
        "git_log_summary": "head commit",
        "durations": {"test_calc.py::test_small": 0.01},
    }


# 契约引用必须精确存在且至少两个 token;冲突 basis 不能直接 needs_test;
# self 参数/类定义非法;无探针证据的等价声明降级 unknown。
def test_models_citation_conflict_self_and_equivalence_mechanics():
    source = (
        "def check(x):\n"
        "    if x >= 10:\n"
        "        return 'big'\n"
        "    return 'small'\n"
    )
    valid = {
        "cluster_id": "calc.py:2", "gap_kind": "survived",
        "verdict": "needs_test", "oracle_basis": "explicit_contract",
        "rationale": "boundary means >= 10 returns big",
        "contract_quote": "if x >= 10: return 'big'",
        "test_function_code": (
            "def test_boundary():\n"
            "    from calc import check\n"
            "    assert check(10) == 'big'\n"
        ),
    }
    result = validate_decision_mechanics(
        valid, target_source=source, target_line=2)
    assert result.ok and result.decision.citation_verified is True
    bad_quote = {**valid, "contract_quote": "this quote is not present"}
    assert not validate_decision_mechanics(
        bad_quote, target_source=source, target_line=2).ok
    short = {**valid, "contract_quote": "x >= 10"}
    assert not validate_decision_mechanics(
        short, target_source=source, target_line=2).ok

    conflict = {
        **valid, "oracle_basis": "conflict_or_undefined",
        "verdict": "needs_test",
    }
    result = validate_decision_mechanics(conflict)
    assert not result.ok
    review = {**conflict, "verdict": "needs_review",
              "test_function_code": None}
    assert validate_decision_mechanics(review).ok

    self_param = {**valid, "test_function_code":
                  "def test_x(self):\n    assert True\n"}
    assert any("self" in e for e in validate_decision_mechanics(
        self_param, target_source=source, target_line=2).errors)
    class_code = {**valid, "test_function_code":
                  "class TestX:\n    pass\n"}
    assert not validate_decision_mechanics(
        class_code, target_source=source, target_line=2).ok

    equiv = {
        "cluster_id": "calc.py:2", "gap_kind": "survived",
        "verdict": "likely_equivalent", "oracle_basis": "explicit_contract",
        "rationale": "no difference",
        "contract_quote": "if x >= 10: return 'big'",
    }
    downgraded = validate_decision_mechanics(
        equiv, has_non_divergent_line_hitting_probe=False)
    assert downgraded.decision.verdict == "unknown"
    assert downgraded.decision.reason == "unprobed_equivalence_claim"
    kept = validate_decision_mechanics(
        equiv, target_source=source, target_line=2,
        has_non_divergent_line_hitting_probe=True)
    assert kept.ok and kept.decision.verdict == "likely_equivalent"


# conflict_or_undefined 表示契约冲突,只能转人工 needs_review,不能输出 needs_test。
def test_contract_conflict_routes_to_needs_review_not_needs_test():
    decision = {
        "cluster_id": "calc.py:2", "gap_kind": "survived",
        "verdict": "needs_test", "oracle_basis": "conflict_or_undefined",
        "rationale": "contract conflicts",
        "test_function_code": "def test_x():\n    assert True\n",
    }
    result = validate_decision_mechanics(decision)
    assert not result.ok
    assert any("needs_review" in e or "unknown" in e for e in result.errors)
    review = {**decision, "verdict": "needs_review",
              "test_function_code": None}
    assert validate_decision_mechanics(review).ok


# needs_test gate 四步验证全部通过并记录 sibling kill 比例;生成的 patch 需
# 标记 human review required 并嵌入测试代码。
def test_gate_needs_test_decision_four_steps_siblings_and_patch(tmp_path):
    root, base, _ = _repo(tmp_path)
    cluster = _cluster(root)
    artifact = _artifact(base, root)
    with open(os.path.join(root, "calc.py"), encoding="utf-8") as fh:
        target_source = fh.read()
    decision = validate_decision_mechanics(
        {
            "cluster_id": "calc.py:2", "gap_kind": "survived",
            "verdict": "needs_test", "oracle_basis": "explicit_contract",
            "rationale": "boundary missing assertion",
            "contract_quote": "if x >= 10: return 'big'",
            "test_function_code": (
                "def test_boundary():\n"
                "    from calc import check\n"
                "    assert check(10) == 'big'\n"
            ),
        },
        target_source=target_source,
        target_line=2,
    ).decision
    patches = str(tmp_path / "patches")
    with SandboxWorktree.for_head(root) as sandbox_wt:
        result = gate_needs_test_decision(
            decision, sandbox=sandbox_wt, artifact=artifact, cluster=cluster,
            patches_dir=patches, timeout=30,
        )
    assert result.passed, result.errors
    assert result.failed_step is None
    assert result.verification == VerificationBadge(
        True, True, True, True)
    assert result.siblings_killed == 1
    assert result.siblings_total == 2
    assert {r["mutant_id"]: r["killed_by_patch"]
            for r in result.cluster_operator_results} == {
                "m_less": True, "m_leq": False}
    assert result.patch_path and os.path.exists(result.patch_path)
    with open(result.patch_path, encoding="utf-8") as fh:
        patch = fh.read()
    assert "siblings_killed: 1/2" in patch
    assert "human review required" in patch
    assert "def test_boundary" in patch


# 新测试未命中目标行在 step 1 失败;pytest.exit(returncode=2) 在 step 2 失败。
def test_gate_needs_test_decision_rejects_missing_hit_and_rc2(tmp_path):
    root, base, _ = _repo(tmp_path)
    cluster = _cluster(root)
    artifact = _artifact(base, root)
    no_hit = TriageDecision(
        cluster_id="calc.py:2", gap_kind="survived",
        verdict="needs_test", oracle_basis="explicit_contract",
        rationale="no hit", citation_verified=True,
        test_function_code="def test_nohit():\n    assert True\n",
    )
    with SandboxWorktree.for_head(root) as sandbox_wt:
        result = gate_needs_test_decision(
            no_hit, sandbox=sandbox_wt, artifact=artifact, cluster=cluster,
            patches_dir=str(tmp_path / "p"), timeout=30)
    assert not result.passed and result.failed_step == 1

    rc2_code = (
        "def test_exit():\n"
        "    import pytest\n"
        "    from calc import check\n"
        "    if check(10) != 'big':\n"
        "        pytest.exit('boom', returncode=2)\n"
    )
    rc2 = TriageDecision(
        cluster_id="calc.py:2", gap_kind="survived",
        verdict="needs_test", oracle_basis="explicit_contract",
        rationale="exit 2", citation_verified=True,
        test_function_code=rc2_code,
    )
    with SandboxWorktree.for_head(root) as sandbox_wt:
        result = gate_needs_test_decision(
            rc2, sandbox=sandbox_wt, artifact=artifact, cluster=cluster,
            patches_dir=str(tmp_path / "p"), timeout=30)
    assert not result.passed and result.failed_step == 2


# 仓库原有的无关失败测试不应阻断新测试通过 gate。
def test_gate_needs_test_decision_allows_existing_baseline_failures(tmp_path):
    root, base, _ = _repo(tmp_path, existing_failure=True)
    cluster = _cluster(root)
    artifact = _artifact(base, root)
    decision = TriageDecision(
        cluster_id="calc.py:2", gap_kind="survived",
        verdict="needs_test", oracle_basis="explicit_contract",
        rationale="baseline failure compatible", citation_verified=True,
        test_function_code=(
            "def test_boundary():\n"
            "    from calc import check\n"
            "    assert check(10) == 'big'\n"
        ),
    )
    with SandboxWorktree.for_head(root) as sandbox_wt:
        result = gate_needs_test_decision(
            decision, sandbox=sandbox_wt, artifact=artifact, cluster=cluster,
            patches_dir=str(tmp_path / "p"), timeout=30)
    assert result.passed, result.errors


# needs_review gate 要求 probe 捕获 head 与 mutant 的 observation 分歧,
# 并把差异结构化为 counterexample 供人工评审。
def test_gate_needs_review_decision_uses_structured_observations(tmp_path):
    root, base, _ = _repo(tmp_path)
    cluster = _cluster(root)
    artifact = _artifact(base, root)
    probe = (
        "from calc import check\n\n"
        "def test_probe():\n"
        "    ripple_observe_call('boundary', check, 10)\n"
    )
    decision = TriageDecision(
        cluster_id="calc.py:2", gap_kind="survived",
        verdict="needs_review", oracle_basis="conflict_or_undefined",
        rationale="contract conflicts; show divergence",
        citation_verified=False,
    )
    with SandboxWorktree.for_head(root) as sandbox_wt:
        toolset = SandboxToolset(sandbox_wt, artifact, cluster,
                                 anchor_test_file="test_calc.py")
        toolset.run_sandbox_probe(probe)
        result = gate_needs_review_decision(decision, toolset=toolset, timeout=30)
        toolset.close()
    assert result.passed, result.errors
    assert result.verification.human_review_required is True
    ce = result.counterexample
    assert ce and ce["label"] == "boundary"
    assert ce["head_observations"] != ce["mutant_observations"]
    assert ce["observation_diff"]
    assert ce["base_status"] is not None


# 缩进类方法内的 docstring 也能抽取为独立契约引用,且不被变异代码片段覆盖。
def test_indented_class_method_docstring_citation_is_extracted():
    source = (
        "class Service:\n"
        "    def check(self, x):\n"
        '        """Must return big when x >= 10."""\n'
        "        if x >= 10:\n"
        "            return 'big'\n"
        "        return 'small'\n"
    )
    method_slice = "\n".join(source.splitlines()[1:])
    decision = {
        "cluster_id": "service.py:3", "gap_kind": "survived",
        "verdict": "needs_test", "oracle_basis": "explicit_contract",
        "rationale": "docstring requires big at 10",
        "contract_quote": "Must return big when x >= 10.",
        "test_function_code": "def test_big():\n    assert True\n",
    }
    result = validate_decision_mechanics(
        decision, target_source=method_slice,
        mutated_snippets=("if x >= 10:",),
        require_independent_contract=True,
    )
    assert result.ok, result.errors
    assert result.decision.citation_verified is True


# 引用校验支持文件深处行号偏移,也能在额外外部源码中匹配契约文本。
def test_citation_works_for_deep_file_offset_and_extra_sources():
    func_slice = (
        "def deep_func(x):\n"
        '    """Must return big when x >= 10."""\n'
        + "    _ = x\n" * 15
        + "    if x >= 10:\n"
        "        return 'big'\n"
        "    return 'small'\n"
    )
    dec = {
        "cluster_id": "app.py:737", "gap_kind": "survived",
        "verdict": "needs_test", "oracle_basis": "explicit_contract",
        "rationale": "docstring requires big at 10",
        "contract_quote": "Must return big when x >= 10.",
        "test_function_code": "def test_b():\n    assert True\n",
    }
    result = validate_decision_mechanics(
        dec, target_source=func_slice, target_line=737)
    assert result.ok and result.decision.citation_verified is True
    extra_dec = {**dec, "contract_quote": "External spec guarantees 200"}
    res2 = validate_decision_mechanics(
        extra_dec, target_source=func_slice, target_line=None,
        extra_sources=["# External spec guarantees 200\n"])
    assert res2.ok and res2.decision.citation_verified is True


# needs_review 无命中目标行在 step 1 拒绝;base 与 head 观察值相同(无分歧)
# 在 step 2 拒绝。
def test_gate_needs_review_decision_rejects_no_hit_and_base_equals_head(tmp_path):
    root, base, _ = _repo(tmp_path)
    cluster = _cluster(root)
    artifact = _artifact(base, root)
    decision = TriageDecision(
        cluster_id="calc.py:2", gap_kind="survived",
        verdict="needs_review", oracle_basis="conflict_or_undefined",
        rationale="ambiguous", citation_verified=False,
    )
    with SandboxWorktree.for_head(root) as sandbox_wt, SandboxToolset(sandbox_wt, artifact, cluster,
                        anchor_test_file="test_calc.py") as toolset:
        toolset.run_sandbox_probe(
            "def test_p():\n    ripple_observe('x', 1)\n",
            include_base=True,
        )
        result = gate_needs_review_decision(decision, toolset=toolset)
        assert not result.passed and result.failed_step == 1

    with SandboxWorktree.for_head(root) as sandbox_wt, SandboxToolset(sandbox_wt, artifact, cluster,
                        anchor_test_file="test_calc.py") as toolset:
        toolset.run_sandbox_probe(
            "from calc import check\n\n"
            "def test_p():\n    ripple_observe_call('same', check, 1)\n",
            include_base=True,
        )
        result = gate_needs_review_decision(decision, toolset=toolset)
        assert not result.passed and result.failed_step == 2


# 覆盖 nodeid 含空格/ERROR 解析、inferred_convention 绕过与未知 basis 拒绝、
# 重定义覆盖原测试的 shadow 检测,以及 include_base=False 不消耗 probe 配额。
def test_oracle_basis_guard_name_shadowing_space_nodeid_and_quota_free_base(tmp_path):
    from rippletest.probe.mutation import _parse_killed_by
    from rippletest.triage.decision.gate import parse_failed

    assert _parse_killed_by(
        "FAILED tests/t.py::test_x[a b] - AssertionError: 1 != 2\n", ""
    ) == "tests/t.py::test_x[a b]"
    assert parse_failed(
        "FAILED tests/t.py::test_x[a b] - AssertionError\n"
        "ERROR tests/t.py::test_setup[c d]\n"
    ) == {"tests/t.py::test_x[a b]", "tests/t.py::test_setup[c d]"}

    bypass = validate_decision_mechanics({
        "cluster_id": "calc.py:2", "gap_kind": "survived",
        "verdict": "needs_test", "oracle_basis": "inferred_convention",
        "rationale": "guessed",
        "test_function_code": "def test_g():\n    assert True\n",
    })
    assert not bypass.ok
    bad_basis = validate_decision_mechanics({
        "cluster_id": "calc.py:2", "gap_kind": "survived",
        "verdict": "unknown", "oracle_basis": "made_up_basis",
        "rationale": "x",
    })
    assert not bad_basis.ok

    root, base, _ = _repo(tmp_path)
    cluster = _cluster(root)
    artifact = _artifact(base, root)
    shadow = TriageDecision(
        cluster_id="calc.py:2", gap_kind="survived",
        verdict="needs_test", oracle_basis="explicit_contract",
        rationale="shadow", citation_verified=True,
        test_function_code=(
            "def test_small():\n"
            "    from calc import check\n"
            "    assert check(10) == 'big'\n"
        ),
    )
    with SandboxWorktree.for_head(root) as sandbox_wt:
        result = gate_needs_test_decision(
            shadow, sandbox=sandbox_wt, artifact=artifact, cluster=cluster,
            patches_dir=str(tmp_path / "p"), timeout=30)
        assert not result.passed and result.failed_step == 1
        assert "shadow" in result.errors[0]

        review_dec = TriageDecision(
            cluster_id="calc.py:2", gap_kind="survived",
            verdict="needs_review", oracle_basis="conflict_or_undefined",
            rationale="ambiguous", citation_verified=False,
        )
        with SandboxToolset(sandbox_wt, artifact, cluster,
                            anchor_test_file="test_calc.py",
                            max_probes=1) as toolset:
            toolset.run_sandbox_probe(
                "from calc import check\n\n"
                "def test_p():\n    ripple_observe_call('b10', check, 10)\n",
                include_base=False,
            )
            assert toolset.probes_used == 1
            r = gate_needs_review_decision(review_dec, toolset=toolset)
            assert r.passed, r.errors
            assert toolset.probes_used == 1


# target_test_file 只能是测试文件;源码/敏感文件在生成 patch 前就拒绝,且不创建目录。
def test_gate_rejects_non_test_and_sensitive_target_file(tmp_path):
    root, base, _ = _repo(tmp_path)
    cluster = _cluster(root)
    artifact = _artifact(base, root)
    code = (
        "def test_boundary():\n"
        "    from calc import check\n"
        "    assert check(10) == 'big'\n"
    )
    with SandboxWorktree.for_head(root) as sandbox_wt:
        for target in ("calc.py", ".env", "secret.key"):
            decision = TriageDecision(
                cluster_id="calc.py:2", gap_kind="survived",
                verdict="needs_test", oracle_basis="explicit_contract",
                rationale="invalid target", citation_verified=True,
                test_function_code=code, target_test_file=target,
            )
            result = gate_needs_test_decision(
                decision, sandbox=sandbox_wt, artifact=artifact, cluster=cluster,
                patches_dir=str(tmp_path / "p"), timeout=30)
            assert not result.passed and result.failed_step == 1
            assert not (tmp_path / "p").exists()


# base 与 head 观察一致但 mutant 不同,视为有效 counterexample,
# 并在 Markdown 评审报告中同时打印 base/head/mutant 三侧值。
def test_needs_review_accepts_mutant_divergence_with_matching_base():
    from types import SimpleNamespace
    decision = TriageDecision(
        cluster_id="calc.py:2", gap_kind="survived",
        verdict="needs_review", oracle_basis="conflict_or_undefined",
        rationale="show divergence", citation_verified=False,
    )
    history = [{
        "head": {
            "status": "passed", "hit_target_line": True,
            "observations": [{"label": "b", "value": 1}],
        },
        "mutant": {
            "status": "passed", "hit_target_line": True,
            "observations": [{"label": "b", "value": 2}],
        },
        "base": {
            "status": "passed", "hit_target_line": True,
            "observations": [{"label": "b", "value": 1}],
        },
    }]
    toolset = SimpleNamespace(probe_history=history)
    result = gate_needs_review_decision(decision, toolset=toolset)
    assert result.passed, result.errors
    diff = result.counterexample["observation_diff"]
    assert diff
    assert diff[0]["base"] == {"label": "b", "value": 1}
    assert diff[0]["head"] == {"label": "b", "value": 1}
    assert diff[0]["mutant"] == {"label": "b", "value": 2}
    from rippletest.triage.report import render_triage_markdown
    md = render_triage_markdown({"items": [{
        "cluster_id": "calc.py:2", "verdict": "needs_review",
        "oracle_basis": "conflict_or_undefined", "rationale": "show divergence",
        "verification": {}, "gate_detail": {}, "usage": {},
        "counterexample": result.counterexample,
    }]})
    assert "base=" in md
    assert "head=" in md
    assert "mutant=" in md


# mutant 未产生该 observation label 也属于可观测分歧,差异项记录 None。
def test_needs_review_accepts_missing_label_on_one_side():
    from types import SimpleNamespace

    from rippletest.triage.decision._gate_review import _observation_diffs
    decision = TriageDecision(
        cluster_id="calc.py:2", gap_kind="survived",
        verdict="needs_review", oracle_basis="conflict_or_undefined",
        rationale="mutant never emitted the observation",
        citation_verified=False,
    )
    history = [{
        "head": {
            "status": "passed", "hit_target_line": True,
            "observations": [{"label": "b", "canonical_value": "1"}],
        },
        "mutant": {
            "status": "passed", "hit_target_line": True,
            "observations": [],
        },
        "base": {
            "status": "passed", "hit_target_line": True,
            "observations": [{"label": "b", "canonical_value": "1"}],
        },
    }]
    toolset = SimpleNamespace(probe_history=history, probe_codes=["pytest"])
    result = gate_needs_review_decision(decision, toolset=toolset)
    assert result.passed, result.errors
    diff = result.counterexample["observation_diff"]
    assert diff and diff[0]["mutant"] is None
    directly = _observation_diffs(
        {"head": history[0]["head"]["observations"],
         "mutant": []}, (("head", "mutant"),))
    assert directly


# base 无 observation 且 head/mutant 无分歧时证据不足,step 2 拒绝。
def test_needs_review_rejects_missing_base_observation_without_divergence():
    from types import SimpleNamespace
    decision = TriageDecision(
        cluster_id="calc.py:2", gap_kind="survived",
        verdict="needs_review", oracle_basis="conflict_or_undefined",
        rationale="missing base", citation_verified=False,
    )
    history = [{
        "head": {
            "status": "passed", "hit_target_line": True,
            "observations": [{"label": "b", "value": 1}],
        },
        "mutant": {
            "status": "passed", "hit_target_line": True,
            "observations": [{"label": "b", "value": 1}],
        },
        "base": {
            "status": "passed", "hit_target_line": True,
            "observations": [],
        },
    }]
    toolset = SimpleNamespace(probe_history=history)
    result = gate_needs_review_decision(decision, toolset=toolset)
    assert not result.passed and result.failed_step == 2


# needs_review gate 测试共用的合法 decision fixture。
def _review_decision():
    return TriageDecision(
        cluster_id="calc.py:2", gap_kind="survived",
        verdict="needs_review", oracle_basis="conflict_or_undefined",
        rationale="review", citation_verified=False,
    )


# 默认三侧均命中且存在分歧的 probe history entry,可按侧覆盖状态。
def _review_entry(**overrides):
    entry = {
        "head": {
            "status": "passed", "hit_target_line": True,
            "observations": [{"label": "b", "value": 1}],
        },
        "mutant": {
            "status": "passed", "hit_target_line": True,
            "observations": [{"label": "b", "value": 2}],
        },
        "base": {
            "status": "passed", "hit_target_line": True,
            "observations": [{"label": "b", "value": 1}],
        },
    }
    entry.update(overrides)
    return entry


# head/mutant 为 error、timeout 或 missing 都属于基础设施问题,不能当有效证据。
def test_needs_review_rejects_infrastructure_and_timeout_statuses():
    from types import SimpleNamespace
    for side, status in (
        ("head", "error"), ("head", "timeout"), ("head", "missing"),
        ("mutant", "error"), ("mutant", "timeout"), ("mutant", "missing"),
    ):
        entry = _review_entry()
        entry[side] = {**entry[side], "status": status}
        toolset = SimpleNamespace(probe_history=[entry], probe_codes=["pytest"])
        result = gate_needs_review_decision(
            _review_decision(), toolset=toolset)
        assert not result.passed, f"{side}={status} must be rejected"
        assert result.failed_step == 2


# base 运行时错误拒绝;head 未命中目标行在 step 1 拒绝。
def test_needs_review_rejects_base_runtime_error_and_missing_hit():
    from types import SimpleNamespace
    entry = _review_entry()
    entry["base"] = {**entry["base"], "status": "error"}
    toolset = SimpleNamespace(probe_history=[entry], probe_codes=["pytest"])
    assert not gate_needs_review_decision(
        _review_decision(), toolset=toolset).passed

    entry = _review_entry()
    entry["head"] = {**entry["head"], "hit_target_line": False}
    toolset = SimpleNamespace(probe_history=[entry], probe_codes=["pytest"])
    result = gate_needs_review_decision(_review_decision(), toolset=toolset)
    assert not result.passed and result.failed_step == 1


# head 与 mutant observation 完全相同,或 head 没有 observation 时都必须拒绝。
def test_needs_review_requires_head_mutant_divergence():
    from types import SimpleNamespace
    entry = _review_entry()
    entry["mutant"] = {
        **entry["mutant"],
        "observations": list(entry["head"]["observations"]),
    }
    toolset = SimpleNamespace(probe_history=[entry], probe_codes=["pytest"])
    result = gate_needs_review_decision(_review_decision(), toolset=toolset)
    assert not result.passed and result.failed_step == 2

    entry = _review_entry()
    entry["head"] = {**entry["head"], "observations": []}
    toolset = SimpleNamespace(probe_history=[entry], probe_codes=["pytest"])
    result = gate_needs_review_decision(_review_decision(), toolset=toolset)
    assert not result.passed and result.failed_step == 2


# head 或 mutant 结果缺少 observations 字段说明 probe 数据不完整,step 2 拒绝。
def test_needs_review_rejects_missing_head_mutant_fields():
    from types import SimpleNamespace
    for side in ("head", "mutant"):
        entry = _review_entry()
        entry[side] = {"status": "passed", "hit_target_line": True}
        toolset = SimpleNamespace(
            probe_history=[entry], probe_codes=["pytest"])
        result = gate_needs_review_decision(_review_decision(), toolset=toolset)
        assert not result.passed and result.failed_step == 2


# prompt 中 submit_decision 工具 schema 必须与 TriageDecision 字段/枚举同步,
# 且模型不能自行提供 cluster_id/gap_kind,budget_exhausted 不对模型开放。
def test_submit_decision_schema_matches_model_fields():
    from rippletest.triage.agent.prompts import TOOL_SCHEMAS
    from rippletest.triage.decision.models import (
        VALID_ORACLE_BASES,
        VALID_VERDICTS,
    )
    submit = next(
        schema for schema in TOOL_SCHEMAS
        if schema["function"]["name"] == "submit_decision"
    )
    props = submit["function"]["parameters"]["properties"]
    assert set(props) <= set(TriageDecision.model_fields)
    assert "cluster_id" not in props and "gap_kind" not in props
    assert set(props["verdict"]["enum"]) == VALID_VERDICTS
    assert set(props["oracle_basis"]["enum"]) == (
        VALID_ORACLE_BASES - {"budget_exhausted"})


# 固定 prompt 版本与 SHA-256,任何文案改动都会改变哈希并显式暴露版本变化。
def test_prompt_fragments_are_stable():
    import hashlib

    from rippletest.triage.agent import prompts
    assert prompts.PROMPT_VERSION == "v5"
    for text, expected in (
        (prompts.SYSTEM_PROMPT,
         "f0ca8df47c88f2eba6b4ae8d3d48d8b9685f296cd35f97277f9dd4ff9a96042f"),
        (prompts.SUBMIT_ONLY_SYSTEM_PROMPT,
         "97a5a2b84d2771c3c00d76032717490a4133b2cad0463dc198a2ce3ac0f35200"),
    ):
        assert hashlib.sha256(text.encode("utf-8")).hexdigest() == expected


# _run_nodeids 将 pytest 超时映射为 rc=124/hit=False;遇到导入泄漏退出码
# 则原样抛 SandboxImportLeakError 供上层映射专用退出码。
def test_gate_run_nodeids_handles_timeout_and_import_leak(monkeypatch):

    from rippletest.runtime.sandbox import (
        EXIT_SANDBOX_IMPORT_LEAK,
        SandboxImportLeakError,
    )
    from rippletest.triage.decision import gate

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("pytest", 1)

    monkeypatch.setattr(gate, "run_sandbox_pytest", timeout)
    rc, hit, out = gate._run_nodeids(object(), ["test_x.py::test_x"])
    assert rc == 124 and hit is False and "timeout" in out

    class LeakProc:
        returncode = EXIT_SANDBOX_IMPORT_LEAK
        stdout = "leak"
        stderr = ""

    monkeypatch.setattr(
        gate, "run_sandbox_pytest", lambda *args, **kwargs: LeakProc())
    with pytest.raises(SandboxImportLeakError):
        gate._run_nodeids(object(), ["test_x.py::test_x"])


# target_test_file 可指向目标函数覆盖测试之外的合法测试文件。
def test_gate_accepts_other_valid_test_file(tmp_path):
    root, base, _ = _repo(tmp_path)
    cluster = _cluster(root)
    artifact = _artifact(base, root)
    os.makedirs(os.path.join(root, "tests"), exist_ok=True)
    with open(os.path.join(root, "tests", "test_extra.py"), "w",
              encoding="utf-8") as fh:
        fh.write("def test_existing():\n    assert True\n")
    decision = TriageDecision(
        cluster_id="calc.py:2", gap_kind="survived",
        verdict="needs_test", oracle_basis="explicit_contract",
        rationale="valid other test file", citation_verified=True,
        target_test_file="tests/test_extra.py",
        test_function_code=(
            "def test_boundary():\n"
            "    from calc import check\n"
            "    assert check(10) == 'big'\n"
        ),
    )
    with SandboxWorktree.for_head(root) as sandbox_wt:
        result = gate_needs_test_decision(
            decision, sandbox=sandbox_wt, artifact=artifact, cluster=cluster,
            patches_dir=str(tmp_path / "p"), timeout=30)
    assert result.passed, result.errors


# 当前 probe 未命中但历史 probe 已有有效分歧证据时,needs_review 可利用历史记录通过。
def test_needs_review_uses_earlier_probe_in_history():
    from types import SimpleNamespace
    decision = TriageDecision(
        cluster_id="calc.py:2", gap_kind="survived",
        verdict="needs_review", oracle_basis="conflict_or_undefined",
        rationale="earlier probe found divergence", citation_verified=False,
    )
    history = [
        {
            "head": {
                "status": "passed", "hit_target_line": True,
                "observations": [{"label": "b", "value": 1}],
            },
            "mutant": {
                "status": "passed", "hit_target_line": True,
                "observations": [{"label": "b", "value": 2}],
            },
            "base": {
                "status": "passed", "hit_target_line": True,
                "observations": [{"label": "b", "value": 1}],
            },
        },
        {
            "head": {"status": "passed", "hit_target_line": False,
                     "observations": []},
            "mutant": {"status": "passed", "hit_target_line": False,
                       "observations": []},
            "base": {"status": "passed", "hit_target_line": False,
                     "observations": []},
        },
    ]
    result = gate_needs_review_decision(
        decision, toolset=SimpleNamespace(probe_history=history))
    assert result.passed, result.errors
