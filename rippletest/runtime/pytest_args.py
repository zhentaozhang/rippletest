import functools
import importlib.util
import os
import sys
from collections.abc import Sequence


@functools.cache
def _has_module(name: str) -> bool:
    # find_spec 结果缓存,避免每次启动 pytest 都重复扫描 sys.path。
    return importlib.util.find_spec(name) is not None


def _plugins_disabled() -> bool:
    value = os.environ.get("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "")
    return value.strip().lower() not in ("", "0", "false")


# 默认禁用 cacheprovider;显式关闭插件自动加载时不再探测/追加其他插件参数;
# 否则禁用 randomly/cov 以保证共享环境下的测试顺序与覆盖稳定,并按需
# 加载自定义 xdist 插件或 -n 0 关闭环境自动启用的 xdist。
def isolation_flags(
    allow_xdist: bool = False,
    disable_cov: bool = True,
) -> list[str]:
    flags = ["-p", "no:cacheprovider"]
    if _plugins_disabled():
        return flags
    if disable_cov and _has_module("pytest_cov"):
        flags.append("--no-cov")
    if _has_module("pytest_randomly"):
        flags.extend(["-p", "no:randomly"])
    if _has_module("xdist"):
        if allow_xdist:
            flags.extend(["-p", "rippletest.recording.xdist"])
        else:
            flags.extend(["-n", "0"])
    return flags


def pytest_command(
    args: Sequence[str],
    *,
    allow_xdist: bool = False,
    disable_cov: bool = True,
) -> list[str]:
    return [
        sys.executable,
        "-m",
        "pytest",
        *isolation_flags(
            allow_xdist=allow_xdist, disable_cov=disable_cov),
        *args,
    ]
