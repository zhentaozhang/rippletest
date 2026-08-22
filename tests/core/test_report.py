from rippletest.core import report


# impact_tag 展示函数级命中并附加 dynamic 升级;无函数信息时依次标注
# module-level、带读取者数量的数据依赖或 no covered funcs。
def test_impact_tag_matches_each_selection_reason():
    fc = {"a.py": {"f", "g"}}
    assert report.impact_tag("a.py", fc, set(), {}, set(), {}) == "f, g"
    assert report.impact_tag("a.py", fc, set(), {"a.py": ["getattr() @L1"]},
                             set(), {}) == "f, g -> file-level (dynamic)"
    assert report.impact_tag("b.py", {}, {"b.py"}, {}, set(), {}) == "module-level"
    assert report.impact_tag("d.json", {}, set(), {}, {"d.json"},
                             {"t": {"d.json"}}) == "data dep (1 reader)"
    assert report.impact_tag("z.py", {}, set(), {}, set(), {}) == "no covered funcs"


# Markdown 摘要只展示短 ref、跳过比例与表格;单元格需转义特殊字符。
def test_render_markdown_has_headline_and_tables():
    md = report.render_run_markdown(
        ref="a1b2c3d4ffff", changed=["src/app.py"],
        func_changes={"src/app.py": {"handle"}}, module_files=set(),
        escalated={}, data_changes=set(), reads={},
        cosmetic={"util.py"},
        selected={"tests/test_app.py::test_handle": "src/app.py: handle"},
        total=10)
    assert "Selected 1 / 10 tests — 90% skipped" in md
    assert "a1b2c3d4" in md and "ffff" not in md
    assert "| `src/app.py` | handle |" in md
    assert "util.py" in md
    assert "tests/test_app.py::test_handle" in md


def test_render_markdown_empty_selection():
    md = report.render_run_markdown(
        ref="deadbeef", changed=[], func_changes={}, module_files=set(),
        escalated={}, data_changes=set(), reads={}, cosmetic=set(),
        selected={}, total=42)
    assert "No affected tests — skipping all 42 tests (100% saved)." in md


# 空选择文案根据 --on-empty 的 skip/all/fail 动作分别展示。
def test_render_markdown_empty_selection_reflects_on_empty_action():
    common = {
        "ref": "deadbeef", "changed": [], "func_changes": {},
        "module_files": set(), "escalated": {}, "data_changes": set(),
        "reads": {}, "cosmetic": set(), "selected": {}, "total": 42,
    }
    all_md = report.render_run_markdown(**common, empty_action="all")
    assert "running all 42 tests (--on-empty all)" in all_md
    fail_md = report.render_run_markdown(**common, empty_action="fail")
    assert "exiting 5 (--on-empty fail)" in fail_md


def test_render_markdown_escapes_pipes_in_cells():
    md = report.render_run_markdown(
        ref="x", changed=[], func_changes={}, module_files=set(),
        escalated={}, data_changes=set(), reads={},
        cosmetic=set(),
        selected={"t::test[a|b]": "reason"}, total=1)
    assert "test\\[" not in md
    assert r"test[a\|b]" in md
