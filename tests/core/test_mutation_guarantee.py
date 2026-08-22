
import os
import subprocess
import sys
from collections import defaultdict

import pytest

import rippletest
from rippletest.core import selection_api, store
from tests.helpers import git

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(rippletest.__file__)))

PKG_INIT = ""

# 每个函数注入唯一哨兵变量 `_m_<qual>`;测试逐个把哨兵从 0 改 1,
# 验证真实值变更必选所有覆盖该函数的测试。
CORE = '''\
def helper(x):
    _m_helper = 0
    return x + 1 + _m_helper


def alpha(x):
    _m_alpha = 0
    return helper(x) * 2 + _m_alpha


def beta(x):
    _m_beta = 0
    return helper(x) + 3 + _m_beta


class Calc:
    def __init__(self):
        _m_Calc___init__ = 0
        self.base = _m_Calc___init__

    def inc(self, n):
        _m_Calc_inc = 0
        return n + 1 + _m_Calc_inc

    def dec(self, n):
        _m_Calc_dec = 0
        return n - 1 + _m_Calc_dec
'''

EXTRA = '''\
def gamma(x):
    _m_gamma = 0
    return x * x + _m_gamma


def unused(x):
    _m_unused = 0
    return x + _m_unused
'''

TEST_CORE = '''\
from pkg.core import alpha, beta, Calc


def test_alpha():
    assert alpha(1) == 4


def test_beta():
    assert beta(1) == 5


def test_calc_inc():
    assert Calc().inc(1) == 2


def test_calc_dec():
    assert Calc().dec(1) == 0
'''

TEST_EXTRA = '''\
from pkg.extra import gamma


def test_gamma():
    assert gamma(3) == 9
'''

FILES = {
    "conftest.py": "",
    "pkg/__init__.py": PKG_INIT,
    "pkg/core.py": CORE,
    "pkg/extra.py": EXTRA,
    "tests/test_core.py": TEST_CORE,
    "tests/test_extra.py": TEST_EXTRA,
}

EXPECTED_FUNCS = {"helper", "alpha", "beta", "gamma", "Calc.inc",
                  "Calc.dec", "Calc.__init__"}


def _disk_path(root, relkey):
    return os.path.join(root, *relkey.replace("\\", "/").split("/"))


def _sentinel(qual):
    return "_m_" + qual.replace(".", "_")


@pytest.fixture(scope="module")
def recorded_repo(tmp_path_factory):
    root = str(tmp_path_factory.mktemp("mutrepo"))
    for rel, content in FILES.items():
        p = _disk_path(root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(content)
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init")

    env = dict(os.environ,
               PYTHONPATH=os.pathsep.join([_REPO_ROOT, root]))
    rec = subprocess.run([sys.executable, "-m", "rippletest", "record", "tests"],
                         cwd=root, env=env, capture_output=True, text=True,
                         encoding="utf-8", errors="replace", check=False)
    assert os.path.exists(store.map_path(root)), \
        f"record produced no map.\nstdout:\n{rec.stdout}\nstderr:\n{rec.stderr}"
    ripple_map = store.load_map(root)
    sources = {_disk_path(root, rel): content
               for rel, content in FILES.items()}
    return root, ripple_map, sources


def _run_selection(root, ripple_map):
    ref = ripple_map.get("ref") or "HEAD"
    plan = selection_api.build_selection_plan(
        root, ripple_map, ref, set(ripple_map["tests"]))
    return set(plan.selected), plan.cosmetic


def _coverage(ripple_map):
    cover = defaultdict(set)
    for nodeid, files in ripple_map["tests"].items():
        for f, quals in files.items():
            for q in quals:
                cover[(f, q)].add(nodeid)
    return cover


# helper 被 alpha/beta 调用时,两个调用测试都应映射到 helper,
# 保证修改共享 helper 不漏选任何调用方。
def test_shared_helper_mapped_to_all_callers(recorded_repo):
    _, ripple_map, _ = recorded_repo
    cover = _coverage(ripple_map)
    core_key = next(f for (f, q) in cover if f.endswith("core.py") and q == "helper")
    assert cover[(core_key, "helper")] == {
        "tests/test_core.py::test_alpha",
        "tests/test_core.py::test_beta",
    }


# 逐函数修改哨兵值后重新选择:每个覆盖该函数的测试都必须被选中
# (fail on false negative),且修改不能被误判 cosmetic。
def test_mutating_each_covered_function_selects_all_its_tests(recorded_repo):
    root, ripple_map, sources = recorded_repo
    cover = _coverage(ripple_map)
    assert cover, "map recorded no coverage"

    mutated_quals = set()
    for (f, q), covering in sorted(cover.items()):
        disk = _disk_path(root, f)
        src = sources.get(disk)
        if src is None:
            continue
        token = f"{_sentinel(q)} = 0"
        if token not in src:
            continue
        mutated_quals.add(q)

        with open(disk, "w", encoding="utf-8") as fh:
            fh.write(src.replace(token, f"{_sentinel(q)} = 1", 1))
        try:
            selected, cosmetic = _run_selection(root, ripple_map)
        finally:
            with open(disk, "w", encoding="utf-8") as fh:
                fh.write(src)

        assert f not in cosmetic, \
            f"a value change to {f}:{q} was wrongly judged cosmetic"
        missing = covering - selected
        assert not missing, (
            f"FALSE NEGATIVE: mutating {f}:{q} left these covering tests "
            f"unselected: {sorted(missing)}")

    assert EXPECTED_FUNCS <= mutated_quals, \
        f"expected to mutate {EXPECTED_FUNCS}, only hit {mutated_quals}"


# 修改没有任何测试覆盖的 unused 函数时不选任何测试。
def test_changing_an_uncovered_function_selects_nothing(recorded_repo):
    root, ripple_map, sources = recorded_repo
    extra_key = next(f for f in {ff for ff, _ in _coverage(ripple_map)}
                     if f.endswith("extra.py"))
    disk = _disk_path(root, extra_key)
    src = sources[disk]
    with open(disk, "w", encoding="utf-8") as fh:
        fh.write(src.replace("_m_unused = 0", "_m_unused = 1", 1))
    try:
        selected, _ = _run_selection(root, ripple_map)
    finally:
        with open(disk, "w", encoding="utf-8") as fh:
            fh.write(src)
    assert selected == set(), \
        f"changing the uncovered `unused` selected {selected}"
