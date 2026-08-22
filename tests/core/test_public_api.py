import inspect

import pytest

from rippletest.core import astmap, diff, dynscan, resolve, select, semantic, store

# 公开函数的前 N 个位置参数名保持向后兼容,新增参数只能追加在末尾。
PUBLIC_SIGNATURES = (
    (astmap.qualnames_by_line, ("source",)),
    (astmap.qualnames_from_file, ("path",)),
    (dynscan.find_markers, ("source",)),
    (diff.changed_lines, ("ref", "cwd")),
    (resolve.git_show, ("ref", "path", "cwd")),
    (resolve.changed_functions, ("changes", "ref", "cwd", "funcmaps")),
    (
        select.select_tests,
        ("map_tests", "func_changes", "module_files", "all_nodeids",
         "data_changes", "reads"),
    ),
    (select.escalate_dynamic, ("func_changes", "module_files", "dynamic")),
    (select.recorded_seconds, ("durations", "nodeids")),
    (semantic.is_semantic_change, ("old_src", "new_src")),
)


@pytest.mark.parametrize("function,expected_prefix", PUBLIC_SIGNATURES)
def test_public_function_prefix_stays_stable(function, expected_prefix):
    parameters = tuple(inspect.signature(function).parameters)
    assert parameters[: len(expected_prefix)] == expected_prefix, (
        f"{function.__module__}.{function.__name__}: {parameters}")


# 旧版 map schema 直接拒绝,避免不兼容结构被误读为当前格式。
def test_legacy_map_version_is_rejected(tmp_path):
    ripple_dir = tmp_path / ".ripple"
    ripple_dir.mkdir()
    (ripple_dir / "map.json").write_text(
        '{"version": 5, "ref": null, "tests": {}}', encoding="utf-8")
    with pytest.raises(ValueError, match="unsupported map schema version"):
        store.load_map(str(tmp_path))


# recorded_seconds 要求每个选中 nodeid 都有耗时,缺项返回 None 而不是部分求和。
def test_duration_total_requires_every_node():
    durations = {"alpha": 2.5, "beta": 0.25}
    assert select.recorded_seconds(durations, ["beta", "alpha"]) == 2.75
    assert select.recorded_seconds(durations, ["alpha", "missing"]) is None
