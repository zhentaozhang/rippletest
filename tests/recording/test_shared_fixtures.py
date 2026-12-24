
import os
import subprocess
import sys

import pytest

from rippletest.core import store
from tests.helpers import git, write

REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _project(root, files):
    write(root, files)
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")


def _record(root, extra_args=()):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    paths = [REPO_ROOT, str(root)]
    if env.get("PYTHONPATH"):
        paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(paths)
    rec = subprocess.run(
        [sys.executable, "-m", "rippletest", "record", *extra_args],
        cwd=root, env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False,
    )
    assert rec.returncode == 0, rec.stdout + rec.stderr
    assert os.path.exists(store.map_path(root)), rec.stdout + rec.stderr
    return store.load_map(root)


# module 作用域 fixture 的依赖归属到同模块内使用它的测试,包含内部读取的数据文件。
def test_module_fixture_shared_within_module(tmp_path):
    root = str(tmp_path)
    _project(root, {
        "helper.py": (
            "def build():\n"
            "    with open('data.txt', encoding='utf-8') as fh:\n"
            "        return fh.read().strip()\n"
        ),
        "data.txt": "x\n",
        "conftest.py": (
            "import pytest\n"
            "from helper import build\n\n"
            "@pytest.fixture(scope='module')\n"
            "def shared():\n"
            "    return build()\n"
        ),
        "test_a.py": (
            "def test_one(shared):\n"
            "    assert shared == 'x'\n\n"
            "def test_two(shared):\n"
            "    assert shared == 'x'\n"
        ),
    })
    ripple_map = _record(root)
    for nodeid in ("test_a.py::test_one", "test_a.py::test_two"):
        assert "build" in ripple_map["tests"][nodeid]["helper.py"]
        assert "data.txt" in ripple_map["reads"][nodeid]


# module fixture 按模块隔离:每个模块只继承自身分支调用,同时保留 fixture 定义本身。
def test_module_fixture_isolated_across_modules_and_shared_within(tmp_path):
    root = str(tmp_path)
    _project(root, {
        "helper.py": (
            "def load_a():\n"
            "    return 'a'\n\n"
            "def load_b():\n"
            "    return 'b'\n\n"
            "def build(which):\n"
            "    if which.endswith('test_a'):\n"
            "        return load_a()\n"
            "    return load_b()\n"
        ),
        "conftest.py": (
            "import pytest\n"
            "from helper import build\n\n"
            "@pytest.fixture(scope='module')\n"
            "def resource(request):\n"
            "    return build(request.module.__name__)\n"
        ),
        "test_a.py": (
            "def test_a1(resource):\n"
            "    assert resource == 'a'\n\n"
            "def test_a2(resource):\n"
            "    assert resource == 'a'\n"
        ),
        "test_b.py": (
            "def test_b1(resource):\n"
            "    assert resource == 'b'\n"
        ),
    })
    ripple_map = _record(root)
    a_quals = set()
    for nodeid in ("test_a.py::test_a1", "test_a.py::test_a2"):
        a_quals |= set(ripple_map["tests"][nodeid]["helper.py"])
    b_quals = set(ripple_map["tests"]["test_b.py::test_b1"]["helper.py"])
    assert "load_a" in a_quals and "load_b" not in a_quals
    assert "load_b" in b_quals and "load_a" not in b_quals
    assert "build" in a_quals and "build" in b_quals


def test_session_to_module_fixture_propagation(tmp_path):
    root = str(tmp_path)
    _project(root, {
        "helper.py": (
            "def load_session():\n"
            "    with open('sess.txt', encoding='utf-8') as fh:\n"
            "        return fh.read().strip()\n\n"
            "def make_mod(value):\n"
            "    return value + '!'\n"
        ),
        "sess.txt": "s\n",
        "conftest.py": (
            "import pytest\n"
            "from helper import load_session, make_mod\n\n"
            "@pytest.fixture(scope='session')\n"
            "def sess():\n"
            "    return load_session()\n\n"
            "@pytest.fixture(scope='module')\n"
            "def mod(sess):\n"
            "    return make_mod(sess)\n"
        ),
        "test_a.py": "def test_a(mod):\n    assert mod == 's!'\n",
        "test_b.py": "def test_b(mod):\n    assert mod == 's!'\n",
    })
    ripple_map = _record(root)
    for nodeid in ("test_a.py::test_a", "test_b.py::test_b"):
        quals = set(ripple_map["tests"][nodeid]["helper.py"])
        assert {"load_session", "make_mod"} <= quals
        assert "sess.txt" in ripple_map["reads"][nodeid]


# xdist 多 worker 下合并 fixture 归因,使结果与单进程一致。
def test_xdist_workers_merge_fixture_attribution(tmp_path, monkeypatch):
    monkeypatch.delenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", raising=False)
    pytest.importorskip("xdist")
    root = str(tmp_path)
    _project(root, {
        "helper.py": (
            "def build():\n"
            "    with open('data.txt', encoding='utf-8') as fh:\n"
            "        return fh.read().strip()\n"
        ),
        "data.txt": "x\n",
        "pytest.ini": "[pytest]\naddopts = -n 2\n",
        "conftest.py": (
            "import pytest\n"
            "from helper import build\n\n"
            "@pytest.fixture(scope='module')\n"
            "def shared():\n"
            "    return build()\n"
        ),
        "test_a.py": (
            "def test_one(shared):\n    assert shared == 'x'\n\n"
            "def test_two(shared):\n    assert shared == 'x'\n"
        ),
    })
    ripple_map = _record(root)
    for nodeid in ("test_a.py::test_one", "test_a.py::test_two"):
        assert "build" in ripple_map["tests"][nodeid]["helper.py"]
        assert "data.txt" in ripple_map["reads"][nodeid]


# getfixturevalue 间接依赖的 fixture 仍传播到测试;只记录真实读取的文件,
# 不把写入用的 out.txt 误记为读依赖。
def test_dynamic_transitive_shared_fixture_and_bytes_open_reads(tmp_path):
    root = str(tmp_path)
    _project(root, {
        "helper.py": (
            "import os\n\n"
            "def load_b():\n"
            "    with open(b'b.txt', 'rb') as fh:\n"
            "        data = fh.read().decode().strip()\n"
            "    fd = os.open('out.txt', os.O_WRONLY | os.O_CREAT | os.O_TRUNC)\n"
            "    try:\n"
            "        os.write(fd, b'w')\n"
            "    finally:\n"
            "        os.close(fd)\n"
            "    return data\n"
        ),
        "b.txt": "val\n",
        "conftest.py": (
            "import pytest\n"
            "from helper import load_b\n\n"
            "@pytest.fixture(scope='module')\n"
            "def fix_b():\n"
            "    return load_b()\n\n"
            "@pytest.fixture(scope='module')\n"
            "def fix_a(request):\n"
            "    return request.getfixturevalue('fix_b')\n"
        ),
        "test_t.py": (
            "def test_one(fix_a):\n    assert fix_a == 'val'\n\n"
            "def test_two(fix_a):\n    assert fix_a == 'val'\n"
        ),
    })
    ripple_map = _record(root)
    for nodeid in ("test_t.py::test_one", "test_t.py::test_two"):
        assert "load_b" in ripple_map["tests"][nodeid]["helper.py"]
        assert "b.txt" in ripple_map["reads"][nodeid]
        assert "out.txt" not in ripple_map["reads"].get(nodeid, [])
