"""Pytest plugin used by the selection benchmark runner.

Writes a JSON report to the path in RIPPLE_EVAL_RESULT_PATH:
collected nodeids, per-test outcome, duration, and collection errors.
"""

import json
import os

import pytest

# 状态在单次 pytest 进程内累积;setup/call/teardown 的失败覆盖为 failed,
# call 的 passed/skipped 只在尚无结论时记录。
_state = {
    "collected": [],
    "outcomes": {},
    "durations": {},
    "collection_errors": [],
}


# trylast 确保在其它插件收集/过滤后按 selected 文件裁剪;selected 文件
# 缺失或损坏时视作未过滤,运行完整收集集合。
@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    selected_path = os.environ.get("RIPPLE_EVAL_SELECTED_PATH")
    if selected_path:
        try:
            with open(selected_path, encoding="utf-8") as handle:
                selected = set(json.load(handle))
        except (OSError, json.JSONDecodeError):
            selected = None
        if selected is not None:
            items[:] = [item for item in items if item.nodeid in selected]


def pytest_collection_finish(session):
    _state["collected"] = [item.nodeid for item in session.items]


def pytest_collectreport(report):
    if report.failed:
        _state["collection_errors"].append(report.nodeid)


def pytest_runtest_logreport(report):
    nodeid = report.nodeid
    if report.when == "setup":
        if report.failed:
            _state["outcomes"][nodeid] = "failed"
        elif report.skipped:
            _state["outcomes"][nodeid] = "skipped"
    elif report.when == "call":
        if report.failed:
            _state["outcomes"][nodeid] = "failed"
        elif report.skipped:
            _state["outcomes"].setdefault(nodeid, "skipped")
        elif report.passed:
            _state["outcomes"].setdefault(nodeid, "passed")
    elif report.when == "teardown" and report.failed:
        _state["outcomes"][nodeid] = "failed"
    _state["durations"][nodeid] = (
        _state["durations"].get(nodeid, 0.0) + report.duration)


# 仅在 RIPPLE_EVAL_RESULT_PATH 设置时写出收集结果、逐测试结果、耗时和
# 收集错误;列表去重以保持输出稳定。
def pytest_sessionfinish(session, exitstatus):
    path = os.environ.get("RIPPLE_EVAL_RESULT_PATH")
    if not path:
        return
    payload = {
        "exitstatus": int(exitstatus),
        "collected": list(dict.fromkeys(_state["collected"])),
        "outcomes": _state["outcomes"],
        "durations": _state["durations"],
        "collection_errors": list(dict.fromkeys(_state["collection_errors"])),
    }
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)
