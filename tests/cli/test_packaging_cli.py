
import json
import os
import shutil
import subprocess
import sys
import zipfile

import pytest

_REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# 从源码临时副本构建 wheel,避免在真实仓库留下 build/egg-info 产物。
@pytest.fixture(scope="module")
def wheel(tmp_path_factory):
    out = tmp_path_factory.mktemp("wheel")
    src = tmp_path_factory.mktemp("pkg_src")
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        shutil.copy2(os.path.join(_REPO_ROOT, name),
                     os.path.join(src, name))
    shutil.copytree(
        os.path.join(_REPO_ROOT, "rippletest"), os.path.join(src, "rippletest"),
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.run(
        [sys.executable, "-c",
         ("import sys, setuptools.build_meta as b; "
          "print(b.build_wheel(sys.argv[1]))"),
         str(out)],
        cwd=src, env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace",
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    name = proc.stdout.strip().splitlines()[-1]
    wheel_path = out / name
    assert wheel_path.exists()
    return wheel_path


def test_wheel_contains_all_subpackages_without_worktree_pollution(wheel):
    with zipfile.ZipFile(wheel) as zf:
        names = set(zf.namelist())
    for required in (
        "rippletest/__init__.py",
        "rippletest/runtime/sandbox_pytest.py",
        "rippletest/runtime/tracer.py",
        "rippletest/probe/accounting.py",
        "rippletest/triage/agent/loop.py",
        "rippletest/eval/discover.py",
        "rippletest/cli/parsers.py",
    ):
        assert required in names, required
    assert not os.path.exists(os.path.join(_REPO_ROOT, "build"))
    assert not [n for n in os.listdir(_REPO_ROOT)
                if n.endswith(".egg-info")]


# 解压 wheel 并屏蔽 httpx、禁用插件自动加载,验证离线 CLI 链路可用,
# 且 status/run 不触发 triage/eval 模块的惰性导入。
def test_wheel_offline_cli_chain_and_lazy_imports(tmp_path, wheel):
    wheel_site = tmp_path / "wheel_site"
    with zipfile.ZipFile(wheel) as zf:
        zf.extractall(wheel_site)
    block_site = tmp_path / "block_site"
    block_site.mkdir()
    (block_site / "sitecustomize.py").write_text(
        "import sys\nsys.modules['httpx'] = None\n", encoding="utf-8")
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    env.pop("RIPPLE_LLM_API_KEY", None)
    env.pop("GITHUB_STEP_SUMMARY", None)
    env["PYTHONPATH"] = os.pathsep.join([str(wheel_site), str(block_site)])
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"

    target = tmp_path / "target"
    target.mkdir()
    (target / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8")
    (target / "test_calc.py").write_text(
        "from calc import add\n\n"
        "def test_add():\n    assert add(1, 2) == 3\n", encoding="utf-8")

    def git(*args):
        subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
            cwd=target, check=True, capture_output=True, text=True)

    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "base")
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=target, check=True,
        capture_output=True, text=True).stdout.strip()

    def run(*args):
        return subprocess.run(
            [sys.executable, "-m", "rippletest", *args], cwd=target, env=env,
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", check=False)

    imported = subprocess.run(
        [sys.executable, "-c", "import rippletest; print(rippletest.__file__)"],
        cwd=target, env=env, capture_output=True, text=True, check=False)
    assert imported.returncode == 0
    assert str(wheel_site) in imported.stdout

    rec = run("record")
    assert rec.returncode == 0, rec.stdout + rec.stderr
    (target / "calc.py").write_text(
        "def add(a, b):\n    return a + b + 0\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "logic change")
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=target, check=True,
        capture_output=True, text=True).stdout.strip()
    listed = run("run", "--list")
    assert listed.returncode == 0, listed.stdout + listed.stderr
    assert "test_calc.py::test_add" in listed.stdout
    ran = run("run", "--report", str(tmp_path / "run.md"))
    assert ran.returncode == 0, ran.stdout + ran.stderr
    audit = run(
        "audit", "--no-agent",
        "--probe-out", str(tmp_path / "probe.json"),
        "--report", str(tmp_path / "audit.md"))
    assert audit.returncode == 0, audit.stdout + audit.stderr
    assert (tmp_path / "probe.json").exists()
    assert (tmp_path / "audit.md").exists()
    discover = run(
        "eval", "discover", "--repo", str(target),
        "--out", str(tmp_path / "manifest.jsonl"))
    assert discover.returncode == 0, discover.stdout + discover.stderr
    assert (tmp_path / "manifest.jsonl").read_text(encoding="utf-8").strip()
    replay_manifest = tmp_path / "replay_manifest.jsonl"
    replay_manifest.write_text(json.dumps({
        "id": "wheel-replay",
        "repo": str(target),
        "base": base_sha,
        "head": head_sha,
        "source_rel": ".",
    }) + "\n", encoding="utf-8")
    replay = run(
        "eval", "replay",
        "--manifest", str(replay_manifest),
        "--out", str(tmp_path / "replay.jsonl"),
        "--verify-full-suite-sample", "1")
    assert replay.returncode == 0, replay.stdout + replay.stderr
    assert (tmp_path / "replay.jsonl").read_text(encoding="utf-8").strip()

    lazy = subprocess.run(
        [sys.executable, "-c",
         ("import sys; from rippletest.cli import main; "
          "assert main(['status']) == 0; "
          "assert main(['run', '--list']) == 0; "
          "bad=[m for m in sys.modules if m.startswith(('rippletest.triage','rippletest.eval'))]; "
          "assert not bad, bad")],
        cwd=target, env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace",
        check=False,
    )
    assert lazy.returncode == 0, lazy.stdout + lazy.stderr


def test_pyproject_version_matches_package():
    import re

    import rippletest
    path = os.path.join(_REPO_ROOT, "pyproject.toml")
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', text)
    assert match is not None
    assert match.group(1) == rippletest.__version__
