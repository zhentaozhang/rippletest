import json
import os
import subprocess
import sys

import pytest

from tests.helpers import commit, git

pytest.importorskip("xdist")


def _init_repository(project_dir):
    git(str(project_dir), "init", "-q")
    commit(str(project_dir), "fixture")


def _write_sample_project(project_dir, addopts):
    (project_dir / "library.py").write_text(
        "def add(x, y):\n    return x + y\n\n"
        "def product(x, y):\n    return x * y\n\n"
        "def load_text():\n    with open('config.txt') as stream:\n"
        "        return stream.read()\n",
        encoding="utf-8",
    )
    (project_dir / "config.txt").write_text("payload\n", encoding="utf-8")
    (project_dir / "test_library.py").write_text(
        "import pytest\nfrom library import add, load_text, product\n\n"
        "def test_sum():\n    assert add(1, 2) == 3\n\n"
        "def test_zero():\n    assert add(0, 0) == 0\n\n"
        "@pytest.mark.xdist_group('group-one')\n"
        "def test_product():\n    assert product(2, 3) == 6\n\n"
        "def test_reading():\n    assert load_text().strip() == 'payload'\n",
        encoding="utf-8",
    )
    (project_dir / "pytest.ini").write_text(
        f"[pytest]\naddopts = {addopts}\n", encoding="utf-8")
    _init_repository(project_dir)


def _record_project(project_dir):
    environment = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(sys.path),
    }
    environment.pop("PYTEST_DISABLE_PLUGIN_AUTOLOAD", None)
    result = subprocess.run(
        [sys.executable, "-m", "rippletest", "record"],
        cwd=project_dir,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    loaded = json.loads(
        (project_dir / ".ripple" / "map.json").read_text(encoding="utf-8"))
    return result.stdout, loaded


@pytest.mark.parametrize("addopts", ["-n 2", "-n 2 --dist loadgroup"])
# xdist 并行录制的测试归属、reads 与耗时须和单进程一致,
# 且不残留 coverage 临时文件。
def test_parallel_recording_matches_single_process(tmp_path, addopts):
    parallel = tmp_path / "parallel"
    serial = tmp_path / "serial"
    parallel.mkdir()
    serial.mkdir()
    _write_sample_project(parallel, addopts)
    _write_sample_project(serial, "-p no:xdist")

    parallel_output, parallel_map = _record_project(parallel)
    assert "recorded 4 tests" in parallel_output
    assert "2 xdist workers" in parallel_output
    _, serial_map = _record_project(serial)

    assert parallel_map["tests"] == serial_map["tests"]
    assert parallel_map["tests"]["test_library.py::test_product"] == {
        "library.py": ["product"],
        "test_library.py": ["test_product"],
    }
    assert parallel_map["reads"] == {
        "test_library.py::test_reading": ["config.txt"]
    }
    expected_nodes = set(parallel_map["tests"])
    assert set(parallel_map["durations"]) == expected_nodes
    assert set(serial_map["durations"]) == expected_nodes
    leftovers = [
        name for name in os.listdir(parallel / ".ripple")
        if name.startswith("coverage.")
    ]
    assert not leftovers


# xdist worker 在 import 阶段读取的文件也合并到最终 map.outside_reads。
def test_worker_outside_import_read_reaches_final_map(tmp_path):
    (tmp_path / "settings.json").write_text(
        '{"value": 1}\n', encoding="utf-8")
    (tmp_path / "module.py").write_text(
        "import json\nfrom pathlib import Path\n"
        "CONFIG = json.loads((Path(__file__).parent / 'settings.json')"
        ".read_text(encoding='utf-8'))\n",
        encoding="utf-8",
    )
    (tmp_path / "test_module.py").write_text(
        "from module import CONFIG\n\n"
        "def test_config():\n    assert CONFIG['value'] == 1\n",
        encoding="utf-8",
    )
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\naddopts = -n 2\n", encoding="utf-8")
    _init_repository(tmp_path)
    _, ripple_map = _record_project(tmp_path)
    assert "settings.json" in ripple_map["outside_reads"]
