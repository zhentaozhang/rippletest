"""Pytest plugin that filters collected tests to a selected nodeid list.

The selected list is a JSON file path in RIPPLE_SELECTED_NODEIDS_FILE. Entries
may be exact test nodeids, test file paths, or directory prefixes.
"""

import json
import os


# 只保留每条 entry 的 '::' 前文件/目录部分,去重排序后作为 pytest 位置参数。
def selected_file_args(entries) -> list[str]:
    files: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        file_part = str(entry).split("::", 1)[0]
        if file_part and file_part not in seen:
            seen.add(file_part)
            files.append(file_part)
    return sorted(files)


# 不含 '::' 且非 .py 的条目视为目录前缀;精确 nodeid/文件路径留在
# selected 集合中按完整值匹配。
def _prepare_selected(raw) -> tuple[set[str], tuple[str, ...]]:
    selected = {str(entry) for entry in raw}
    prefixes = tuple(sorted({
        entry.rstrip("/") for entry in selected
        if entry and "::" not in entry
        and not entry.endswith(".py")
    }))
    return selected, prefixes


# 测试匹配精确 nodeid/文件,或位于目录前缀下;nodeid 与 file_part 都检查
# 前缀,兼容以目录路径作为选中条目的情况。
def _matches_selected(
    nodeid: str,
    file_part: str,
    selected: set[str],
    prefixes: tuple[str, ...],
) -> bool:
    if nodeid in selected or file_part in selected:
        return True
    for prefix in prefixes:
        if (file_part == prefix or file_part.startswith(prefix + "/")
                or nodeid.startswith(prefix + "/")):
            return True
    return False


# 存在 RIPPLE_SELECTED_NODEIDS_FILE 时在收集后过滤 items 并通过 hook
# 通知 deselected;环境变量未设置或文件损坏时不做过滤,不让 pytest 崩溃。
def pytest_collection_modifyitems(config, items):
    selected_path = os.environ.get("RIPPLE_SELECTED_NODEIDS_FILE")
    if not selected_path:
        return
    try:
        with open(selected_path, encoding="utf-8") as handle:
            raw = json.load(handle)
        selected, prefixes = _prepare_selected(raw)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return
    kept = []
    deselected = []
    for item in items:
        nodeid = item.nodeid
        file_part = nodeid.split("::", 1)[0]
        if _matches_selected(nodeid, file_part, selected, prefixes):
            kept.append(item)
        else:
            deselected.append(item)
    if deselected:
        config.hook.pytest_deselected(items=deselected)
    items[:] = kept
