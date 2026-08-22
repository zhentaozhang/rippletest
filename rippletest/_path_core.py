"""Stdlib-only path helpers safe for bootstrap scripts before package setup."""

import os
from collections.abc import Iterable


def is_within(path: str, root: str) -> bool:
    return path == root or path.startswith(root + os.sep)


def is_real_within(path: str, root: str) -> bool:
    return is_within(os.path.realpath(path), os.path.realpath(root))


# 过滤 sys.path:去掉工具自身目录(避免加载已安装副本)以及 orig_root 下
# 但不在 worktree_root 下的条目(避免宿主源码混入沙箱);bootstrap 阶段
# 只依赖标准库,不 import 项目包。
def filter_sys_path(
    entries: Iterable[str],
    *,
    orig_root: str,
    worktree_root: str,
    tool_dir: str | None = None,
) -> list[str]:
    orig_real = os.path.realpath(orig_root)
    worktree_real = os.path.realpath(worktree_root)
    tool_real = os.path.realpath(tool_dir) if tool_dir else None
    cleaned: list[str] = []
    for entry in entries:
        real = os.path.realpath(entry or os.getcwd())
        if tool_real is not None and (
                real == tool_real or real.startswith(tool_real + os.sep)):
            continue
        if is_within(real, orig_real) and not is_within(real, worktree_real):
            continue
        cleaned.append(entry)
    return cleaned
