import json


# 候选 cluster 先按 primary mutant priority 升序,再按路径稳定排序。
def test_select_clusters_orders_by_priority_before_path(tmp_path):
    from rippletest.triage.agent.loop import select_clusters
    low = {
        "cluster_id": "a.py:1", "path": "a.py", "lineno": 1,
        "covering_tests": ["t1"],
        "evaluations": [{"mutant_id": "m1", "priority": 9,
                         "status": "survived"}],
    }
    high = {
        "cluster_id": "z.py:9", "path": "z.py", "lineno": 9,
        "covering_tests": ["t1", "t2"],
        "evaluations": [{"mutant_id": "m2", "priority": 1,
                         "status": "survived"}],
    }
    chosen = select_clusters(
        {"clusters": [low, high]}, max_items=1)
    assert [c["cluster_id"] for c in chosen] == ["z.py:9"]


# Markdown 评审报告需包含 counterexample 三侧观察与 token ledger 明细。
def test_render_triage_markdown_includes_counterexample_and_ledger():
    from rippletest.triage.report import render_triage_markdown
    result = {
        "metadata": {"model": "fake-model", "prompt_version": "v2"},
        "items": [{
            "cluster_id": "calc.py:2", "verdict": "needs_review",
            "oracle_basis": "conflict_or_undefined",
            "rationale": "line one\nline two",
            "verification": {
                "citation_verified": False, "execution_verified": True,
                "mutation_sensitive": False, "human_review_required": True,
            },
            "gate_detail": {"siblings_total": 0},
            "usage": {"steps": 2, "probes": 1, "prompt_tokens": 100,
                      "completion_tokens": 20},
            "counterexample": {
                "label": "boundary", "base_status": "passed",
                "observation_diff": [{
                    "label": "boundary",
                    "base": {"kind": "return", "type_name": "str",
                             "canonical_value": "'small'"},
                    "head": {"kind": "return", "type_name": "str",
                             "canonical_value": "'big'"},
                    "mutant": {"kind": "return", "type_name": "str",
                               "canonical_value": "'small'"},
                }],
            },
        }],
    }
    md = render_triage_markdown(result)
    assert "model: fake-model" in md and "prompt: v2" in md
    assert "tokens: 120" in md and "steps: 2" in md and "probes: 1" in md
    assert "conflict_or_undefined" in md and "line one line two" in md
    assert "counterexample `boundary`" in md
    assert "base=return:str:'small'" in md
    assert "head=return:str:'big'" in md
    assert "mutant=return:str:'small'" in md


# 历史 tool 消息内容过长时截断旧 payload,同时保留最近消息与结构。
def test_compact_messages_truncates_old_tool_payloads():
    from rippletest.triage.agent._loop_support import compact_messages
    big = "x" * 1000
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "tool", "tool_call_id": "a", "content": big},
        {"role": "tool", "tool_call_id": "b", "content": big},
    ]
    compacted = compact_messages(messages, max_chars=600)
    assert sum(
        len(str(m.get("content") or "")) for m in compacted) <= 600
    assert '"truncated": true' in compacted[1]["content"]
    assert messages[1]["content"] == big
    assert compacted[0]["content"] == "sys"


# 保存 triage 结果前用 pydantic 校验 schema,非法结果不得写入输出文件。
def test_save_triage_result_validates_schema(tmp_path):
    from pydantic import ValidationError

    from rippletest.triage.pipeline import save_triage_result
    data = {
        "schema_version": 1,
        "metadata": {},
        "items": [],
        "summary": {"total": 0, "verdicts": {}, "patches": 0},
    }
    path = save_triage_result(str(tmp_path / "triage.json"), data)
    with open(path, encoding="utf-8") as fh:
        assert json.load(fh)["summary"] == data["summary"]
    bad = {"schema_version": 1, "items": []}
    try:
        save_triage_result(str(tmp_path / "bad.json"), bad)
    except ValidationError:
        pass
    else:
        raise AssertionError("expected ValidationError")


# submit_decision 工具 schema 为所有可填属性提供描述,供模型正确构造参数。
def test_submit_decision_schema_documents_all_properties():
    from rippletest.triage.agent.prompts import TOOL_SCHEMAS
    submit = next(
        s for s in TOOL_SCHEMAS
        if s["function"]["name"] == "submit_decision"
    )
    props = submit["function"]["parameters"]["properties"]
    for name, schema in props.items():
        assert schema.get("description"), f"missing description for {name}"


# user prompt 在 slice note 前保持公共前缀以利缓存,并携带测试类信息。
def test_user_prompt_shares_prefix_before_slice_note_and_includes_test_class():
    from rippletest.triage.agent.prompts import build_user_prompt
    from rippletest.triage.agent.seed_context import SeedContext

    base_kwargs = {
        "path": "calc.py",
        "qualname": "price",
        "target_source": "1: def price(x):\n2:     return x + 1",
        "diff_hunk": "@@ -1,2 +1,2 @@",
        "primary_mutant": {"operator": "arith", "orig_preview": "x + 1"},
        "docstring": "",
        "intent": "commit msg",
        "test_file": "tests/test_calc.py",
        "test_class": "TestPrice",
        "covering_test_source": "def test_price(self):\n    assert price(1) == 2",
    }
    seed_a = SeedContext(
        cluster_id="calc.py:2", lineno=2,
        slice_note="# reaching slice line 2", **base_kwargs)
    seed_b = SeedContext(
        cluster_id="calc.py:5", lineno=5,
        slice_note="# reaching slice line 5", **base_kwargs)
    prompt_a = build_user_prompt(seed_a)
    prompt_b = build_user_prompt(seed_b)
    # Prefix up through Covering test source must be byte-identical
    marker = "Cluster: "
    assert prompt_a.split(marker, 1)[0] == prompt_b.split(marker, 1)[0]
    assert "tests/test_calc.py (class TestPrice)" in prompt_a
    assert "Reaching slice:" in prompt_a
    assert prompt_a.index("Covering test source:") < prompt_a.index(
        "Reaching slice:")


# 压缩需一次降到低水位(60%),后续小增量不会立刻再次触发压缩,避免抖动。
def test_compact_messages_uses_hysteresis_target_to_avoid_thrashing():
    from rippletest.triage.agent._loop_support import compact_messages

    messages = [
        {"role": "system", "content": "sys"},
        {"role": "tool", "tool_call_id": "1", "content": "a" * 500},
        {"role": "tool", "tool_call_id": "2", "content": "b" * 500},
        {"role": "tool", "tool_call_id": "3", "content": "c" * 500},
    ]
    compacted = compact_messages(messages, max_chars=1200)
    # Compacted down to <= 60% watermark (720) in one batch so the next turn
    # with a small tool output stays below max_chars without re-compacting.
    assert sum(len(str(m.get("content") or "")) for m in compacted) <= 720
    next_turn = [*compacted, {"role": "tool", "tool_call_id": "4", "content": "d" * 300}]
    assert compact_messages(next_turn, max_chars=1200) is next_turn


# 多 cluster 来自同一函数时在排序结果中相邻分组,便于合并评审。
def test_select_clusters_groups_same_function_adjacently():
    from rippletest.triage.agent._cluster_selection import select_clusters

    artifact = {"clusters": [
        {"cluster_id": "a.py:10", "path": "a.py", "qualname": "fn_b",
         "lineno": 10, "covering_tests": ["t.py::t1"],
         "evaluations": [{"priority": 1, "status": "survived"}]},
        {"cluster_id": "a.py:20", "path": "a.py", "qualname": "fn_a",
         "lineno": 20, "covering_tests": ["t.py::t1"],
         "evaluations": [{"priority": 1, "status": "survived"}]},
        {"cluster_id": "a.py:5", "path": "a.py", "qualname": "fn_a",
         "lineno": 5, "covering_tests": ["t.py::t1"],
         "evaluations": [{"priority": 1, "status": "survived"}]},
    ]}
    selected = select_clusters(artifact, max_items=3)
    assert [c["qualname"] for c in selected] == ["fn_a", "fn_a", "fn_b"]
