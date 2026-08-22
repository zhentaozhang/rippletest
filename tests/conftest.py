"""Shared pytest fixtures for process-level cache isolation."""

import os
import sys

import pytest


# 兼容带 clear() 的对象与底层 _data 为 dict 的包装器:直接清空底层缓存,
# 不触碰模块导入状态。
def _clear_lru(obj) -> None:
    if obj is None:
        return
    clear_fn = getattr(obj, "clear", None)
    if callable(clear_fn):
        clear_fn()
        return
    data = getattr(obj, "_data", None)
    if isinstance(data, dict):
        data.clear()


# 按已导入模块逐个清空进程级缓存;模块尚未导入则跳过,避免为了清理
# 而触发额外 import 或初始化副作用。
def reset_process_caches() -> None:
    """Clear already-imported process-level caches without forcing imports."""
    cache_targets = (
        ("rippletest.core.imports", (
            "_REPO_DATA_CACHE", "_FILE_AST_CACHE",
            "_GRAPH_BY_SNAPSHOT", "_IMPORTED_BY_SNAPSHOT",
        )),
        ("rippletest.probe.operators", ("_GENERATION_CACHE",)),
        ("rippletest.triage.decision._gate_exec", ("_BASELINE_CACHE",)),
        ("rippletest.triage.agent.tools", ("_BASE_LOCATION_CACHE",)),
        ("rippletest.triage.agent._tool_navigation", (
            "_SNAPSHOT_PY_FILES_CACHE",
        )),
        ("rippletest.mcp.tools", ("_MAP_CACHE",)),
    )
    for mod_name, attr_names in cache_targets:
        mod = sys.modules.get(mod_name)
        if mod is None:
            continue
        for attr in attr_names:
            _clear_lru(getattr(mod, attr, None))


# 测试期间关闭外部 pytest 插件自动加载,防止宿主环境插件影响子进程
# 收集结果;仅在本 fixture 自己设置时于结束后恢复原环境变量。
@pytest.fixture(scope="session", autouse=True)
def _disable_third_party_plugin_autoload():
    """Avoid scanning/importing unrelated host pytest plugins in child runs."""
    previous = os.environ.get("PYTEST_DISABLE_PLUGIN_AUTOLOAD")
    if previous is None:
        os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("PYTEST_DISABLE_PLUGIN_AUTOLOAD", None)


# 每个测试结束后清空进程级缓存,防止缓存状态在用例间泄漏。
@pytest.fixture(autouse=True)
def _isolate_process_caches():
    yield
    reset_process_caches()
