import json
import os

import pytest

from rippletest.core import provenance, store
from rippletest.core.map_schema import MAP_SCHEMA_VERSION
from rippletest.core.selection_plan import build_selection_plan
from tests.helpers import commit, git, write


# 构造含 getattr 动态调用的仓库并推进到 head,用于验证动态升级边界。
def _dynamic_repo(tmp_path):
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "dyn.py": (
            "def f():\n"
            "    return 1\n\n"
            "fake = object()\n"
        ),
        "test_dyn.py": (
            "import dyn\n\n"
            "def test_import_only():\n"
            "    assert dyn is not None\n\n"
            "def test_f():\n"
            "    assert dyn.f() == 1\n"
        ),
    })
    git(root, "init", "-q")
    base = commit(root, "base")
    write(root, {
        "dyn.py": (
            "def f():\n"
            "    return 2\n\n"
            "fake = object()\n"
        ),
    })
    return root, base


# 手工 map fixture:仅 test_f 映射到 dyn.py,test_import_only 为空但动态标记存在。
def _dynamic_map(base):
    return {
        "ref": base,
        "dirty": False,
        "source": ".",
        "tests": {
            "test_dyn.py::test_f": {"dyn.py": {"f"}},
            "test_dyn.py::test_import_only": {},
        },
        "dynamic": {"dyn.py": ["getattr() @L4"]},
        "reads": {},
        "outside_reads": [],
    }


# dyn.py 带动态标记且发生函数变更时,应升级并选中所有 importer 测试,包括
# 仅 import 的 test_import_only。
def test_dynamic_escalation_widens_importers(tmp_path):
    root, base = _dynamic_repo(tmp_path)
    all_nodeids = {"test_dyn.py::test_f", "test_dyn.py::test_import_only"}
    plan = build_selection_plan(
        root, _dynamic_map(base), base, all_nodeids)
    assert "test_dyn.py::test_f" in plan.selected
    assert "test_dyn.py::test_import_only" in plan.selected
    assert "imports dyn.py" in plan.selected["test_dyn.py::test_import_only"]


# 新增顶层函数无法映射到旧 funcmaps,保守归为 module change 并选中全部测试。
def test_new_top_level_function_is_module_change(tmp_path):
    root, base = _dynamic_repo(tmp_path)
    write(root, {
        "dyn.py": (
            "def f():\n"
            "    return 2\n\n"
            "def brand_new():\n"
            "    return 3\n\n"
            "fake = object()\n"
        ),
    })
    ripple_map = {
        "ref": base,
        "dirty": False,
        "source": ".",
        "tests": {
            "test_dyn.py::test_f": {"dyn.py": {"f"}},
            "test_dyn.py::test_import_only": {},
        },
        "dynamic": {},
        "reads": {},
        "outside_reads": [],
    }
    all_nodeids = {"test_dyn.py::test_f", "test_dyn.py::test_import_only"}
    plan = build_selection_plan(root, ripple_map, base, all_nodeids)
    assert "dyn.py" in plan.module_files
    assert set(plan.selected) == all_nodeids


# 当前收集结果为空时应过滤 map 中的过期 nodeid,不选择不存在的测试。
def test_empty_collection_filters_stale_map_nodeids(tmp_path):
    root, base = _dynamic_repo(tmp_path)
    plan = build_selection_plan(root, _dynamic_map(base), base, set())
    assert plan.selected == {}


# record 内部切到目标仓库运行 pytest,完成后必须恢复调用方 cwd 并写入 map。
def test_record_map_runs_pytest_in_repo_and_restores_cwd(
        tmp_path, monkeypatch):
    from rippletest.recording import record

    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "calc.py": "def add(a, b):\n    return a + b\n",
        "test_calc.py": (
            "from calc import add\n\n"
            "def test_add():\n"
            "    assert add(1, 2) == 3\n"
        ),
    })
    git(root, "init", "-q")
    commit(root, "base")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    seen = []

    def fake_main(argv, plugins=None):
        seen.append(os.getcwd())
        return 0

    monkeypatch.setattr(record.pytest, "main", fake_main)
    monkeypatch.chdir(elsewhere)
    outcome = record.record_map(root)
    assert outcome.exit_code == 0, outcome.error
    assert [os.path.realpath(path) for path in seen] == [
        os.path.realpath(root)]
    assert os.path.realpath(os.getcwd()) == os.path.realpath(elsewhere)
    assert os.path.isfile(store.map_path(root))


# 调用方注入的 LLM client 归调用方所有,execute_audit 不得在结束时关闭它。
def test_execute_audit_does_not_close_caller_client(
        tmp_path, monkeypatch):
    from rippletest.probe.budget import ProbeBudget
    from rippletest.probe.pipeline import ProbeOutcome, ProbeRequest
    from rippletest.triage import pipeline

    class Client:
        closed = False

        def close(self):
            self.closed = True

    client = Client()
    monkeypatch.setattr(
        pipeline.probe_pipeline, "execute_probe",
        lambda *args, **kwargs: ProbeOutcome(exit_code=0))
    request = ProbeRequest(
        path=None, since=None, source=None, remote=None,
        out=str(tmp_path / "probe.json"),
        budget=ProbeBudget(), allow_stale=False)
    outcome = pipeline.execute_audit(
        str(tmp_path), request, client=client, no_agent=True,
        fail_on_survivor=False,
        triage_out=str(tmp_path / "triage.json"),
        triage_kwargs={})
    assert outcome.exit_code == 0
    assert client.closed is False


# base record 磁盘缓存读取前必须校验 JSON 可解析、schema 版本与完整封尾,
# 损坏或截断内容一律判为无效。
def test_base_record_cache_validation():
    from rippletest.eval import base_record

    payload = {
        "version": MAP_SCHEMA_VERSION,
        "dirty": False,
        "dirty_sha256": "0" * 64,
        "tests": {},
        "reads": {},
        "outside_reads": [],
        "funcmaps": {},
        "dynamic": {},
        "durations": {},
        "ref": "abc",
        "source": ".",
    }
    valid = json.dumps(provenance.with_checksum(payload)).encode("utf-8")
    assert base_record._valid_map_bytes(valid) is True
    assert base_record._valid_map_bytes(b"{broken") is False
    assert base_record._valid_map_bytes(b'{"version": 1}') is False
    assert base_record._valid_map_bytes(valid[:-2]) is False


# MCP 参数是弱类型 JSON:布尔/整数必须严格校验,不能接受字符串隐式转换。
def test_mcp_rejects_non_boolean_and_non_integer_arguments(tmp_path):
    from rippletest.mcp import tools as mcp_tools

    with pytest.raises(ValueError, match="boolean"):
        mcp_tools.call_tool(
            str(tmp_path), "ripple_select_tests",
            {"all_changes": "false"})
    with pytest.raises(ValueError, match="integer"):
        mcp_tools.call_tool(
            str(tmp_path), "ripple_probe_changes", {"max_mutants": "3"})


# 重名测试函数去重时需同步改写函数体内对重命名 helper 的引用。
def test_dedupe_renames_identifier_references():
    from rippletest.triage.decision import patch

    added = (
        "def helper():\n"
        "    return 1\n\n"
        "def test_one():\n"
        "    assert helper() == 1\n"
    )
    out = patch._dedupe_test_names(added, {"helper"})
    assert "def helper_2():" in out
    assert "assert helper_2() == 1" in out


# 同一 survivor 实体重复出现只能计一次标签;dict 形式的 per-case 标签也要展开计分。
def test_metrics_labels_deduplicate_entities_and_flatten_dict():
    from rippletest.eval.metrics import _extract_labels

    shared = {"cluster_id": "x:1", "human_label": "true_missing_assertion"}
    records = [{
        "case_id": "c1",
        "human_label": "true_missing_assertion",
        "labels": ["true_missing_assertion", "unclear"],
        "survivors": [shared, shared],
    }]
    labels = _extract_labels(records)
    assert labels.count("true_missing_assertion") == 2
    assert labels.count("unclear") == 1
    assert len(_extract_labels(records, labels={
        "c1": ["true_missing_assertion", "unclear"],
        "c2": {"human_label": "true_missing_assertion"},
    })) == 3


# on_empty 等枚举参数非法值需直接 ValueError 拒绝。
def test_mcp_rejects_invalid_enum_argument(tmp_path):
    from rippletest.mcp import tools as mcp_tools

    with pytest.raises(ValueError, match="on_empty"):
        mcp_tools.call_tool(
            str(tmp_path), "ripple_run_affected", {"on_empty": "maybe"})


# pytest.main/cwd 切换不是线程安全的:并发 record_map 必须串行执行,
# 且各自在对应仓库 cwd 运行后恢复进程 cwd。
def test_record_map_serializes_concurrent_calls(tmp_path, monkeypatch):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    from rippletest.recording import record

    roots = []
    for name in ("repo_a", "repo_b"):
        root = str(tmp_path / name)
        os.makedirs(root)
        write(root, {
            "calc.py": "def add(a, b):\n    return a + b\n",
            "test_calc.py": (
                "from calc import add\n\n"
                "def test_add():\n"
                "    assert add(1, 2) == 3\n"
            ),
        })
        git(root, "init", "-q")
        commit(root, "base")
        roots.append(root)
    state = {"active": 0, "max_active": 0, "cwds": []}
    lock = threading.Lock()

    def fake_main(argv, plugins=None):
        with lock:
            state["active"] += 1
            state["max_active"] = max(
                state["max_active"], state["active"])
            state["cwds"].append(os.getcwd())
        time.sleep(0.05)
        with lock:
            state["active"] -= 1
        return 0

    monkeypatch.setattr(record.pytest, "main", fake_main)
    monkeypatch.chdir(tmp_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(record.record_map, roots))
    assert [outcome.exit_code for outcome in outcomes] == [0, 0]
    assert state["max_active"] == 1
    assert sorted(os.path.realpath(path) for path in state["cwds"]) == sorted(
        os.path.realpath(path) for path in roots)
    assert os.path.realpath(os.getcwd()) == os.path.realpath(tmp_path)


# 并行执行 manifest 时进度文件写入需加锁,确保所有 case 行完整落盘且不丢失。
def test_manifest_resumable_parallel_appends_all_rows(tmp_path):
    import time

    from rippletest.eval.resume import run_manifest_resumable

    out = tmp_path / "out.jsonl"
    cases = [{"case_id": f"case-{index}"} for index in range(8)]

    def execute_case(index, case, tmp):
        time.sleep(0.005)
        return [{"case_id": case["case_id"], "index": index}]

    rows = run_manifest_resumable(
        cases,
        progress_path=str(out),
        fingerprint="fp",
        existing_by_case={},
        jobs=4,
        cached_rows=lambda case, cached: None,
        execute_case=execute_case,
    )
    assert len(rows) == 8
    lines = [
        json.loads(line) for line in
        out.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert len(lines) == 8
    assert {line["case_id"] for line in lines} == {
        f"case-{index}" for index in range(8)}
