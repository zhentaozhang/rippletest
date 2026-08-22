import json
import os

import pytest

from rippletest.core import provenance, store
from tests.helpers import git, run_cli, write


def _repo(tmp_path):
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "calc.py": "def check(x):\n    return x >= 0\n",
        "test_calc.py": (
            "from calc import check\n\n"
            "def test_check():\n    assert check(1)\n"
        ),
    })
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    return root


# 修改 map 内容而不更新 checksum 时 load 必须失败,防止意外改写。
def test_map_checksum_tamper_fails_closed(tmp_path):
    root = _repo(tmp_path)
    rec = run_cli(root, "record")
    assert rec.returncode == 0, rec.stdout + rec.stderr
    path = store.map_path(root)
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    assert data["version"] == store.MAP_SCHEMA_VERSION
    assert data["checksum"].startswith("sha256:")
    data["tests"] = {}
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    with pytest.raises(ValueError, match="checksum mismatch"):
        store.load_map(root)


# provenance 要求完整精确 ref 且 dirty 指纹一致;短 sha 或工作树变化后
# 拒绝,allow_stale 可显式绕过。
def test_map_provenance_requires_exact_ref_and_matching_dirty_tree(tmp_path):
    root = _repo(tmp_path)
    write(root, {"calc.py": "def check(x):\n    return x > 0\n"})
    rec = run_cli(root, "record")
    assert rec.returncode == 0, rec.stdout + rec.stderr
    ripple_map = store.load_map(root)
    assert ripple_map["dirty"] is True
    store.validate_map_provenance(root, ripple_map)

    bad = dict(ripple_map)
    bad["ref"] = ripple_map["ref"][:8]
    with pytest.raises(ValueError, match="exact commit"):
        store.validate_map_provenance(root, bad)

    write(root, {"calc.py": "def check(x):\n    return x >= 0\n"})
    with pytest.raises(ValueError, match="stale map"):
        store.validate_map_provenance(root, ripple_map)
    store.validate_map_provenance(root, ripple_map, allow_stale=True)


def test_run_rejects_stale_map_unless_allow_stale(tmp_path):
    root = _repo(tmp_path)
    write(root, {"calc.py": "def check(x):\n    return x > 0\n"})
    rec = run_cli(root, "record")
    assert rec.returncode == 0, rec.stdout + rec.stderr
    write(root, {"calc.py": "def check(x):\n    return x >= 1\n"})
    stale = run_cli(root, "run")
    assert stale.returncode == 2
    assert "--allow-stale" in (stale.stdout + stale.stderr)
    allowed = run_cli(root, "run", "--allow-stale")
    assert allowed.returncode == 0, allowed.stdout + allowed.stderr


# clean map 允许之后工作树变 dirty 并正常选择;只有 map 自身 dirty 时
# 才需要匹配 dirty 指纹。
def test_clean_map_allows_later_dirty_worktree_and_selects(tmp_path):
    root = _repo(tmp_path)
    rec = run_cli(root, "record")
    assert rec.returncode == 0, rec.stdout + rec.stderr
    ripple_map = store.load_map(root)
    assert ripple_map["dirty"] is False
    write(root, {"calc.py": "def check(x):\n    return x > 0\n"})
    store.validate_map_provenance(root, ripple_map)
    listed = run_cli(root, "run", "--list")
    assert listed.returncode == 0, listed.stdout + listed.stderr
    assert "test_calc.py::test_check" in listed.stdout


def test_clean_map_skips_dirty_fingerprint(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    rec = run_cli(root, "record")
    assert rec.returncode == 0, rec.stdout + rec.stderr
    ripple_map = store.load_map(root)
    assert ripple_map["dirty"] is False

    def _boom(_root):
        raise AssertionError("dirty fingerprint should not run for clean map")

    monkeypatch.setattr(provenance, "git_dirty_state", _boom)
    store.validate_map_provenance(root, ripple_map)


# artifact 同时校验 checksum 与 schema_version;篡改 summary 但保留旧
# checksum 或版本不匹配都会失败。
def test_probe_artifact_checksum_and_schema_fail_closed(tmp_path):
    from rippletest.probe import artifact_builder
    from rippletest.runtime.sandbox import SandboxWorktree
    root = _repo(tmp_path)
    git(root, "tag", "base")
    write(root, {"calc.py": "def check(x):\n    return x > 0\n"})
    git(root, "commit", "-qam", "head")
    with SandboxWorktree.for_head(root) as sandbox_wt:
        from rippletest.probe.budget import ProbeBudget
        from rippletest.probe.coverage_bridge import collect_head_coverage
        bridge = collect_head_coverage(
            sandbox_wt, "base", {"test_calc.py::test_check"}, timeout=30)
        assert bridge.exit_code == 0, bridge.failed_nodeids
        artifact = artifact_builder.build_probe_artifact(
            sandbox_wt, "base", bridge, budget=ProbeBudget(), source_rel=".")
    path = str(tmp_path / "probe.json")
    artifact_builder.save_probe_artifact(path, artifact)
    loaded = artifact_builder.load_probe_artifact(path, verify_root=root)
    assert loaded["schema_version"] == artifact_builder.PROBE_SCHEMA_VERSION
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    data["summary"]["survived"] += 1
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    with pytest.raises(ValueError, match="checksum mismatch"):
        artifact_builder.load_probe_artifact(path, verify_root=root)
    data = provenance.with_checksum({
        k: v for k, v in data.items() if k != "checksum"})
    data["schema_version"] = artifact_builder.PROBE_SCHEMA_VERSION - 1
    data = provenance.with_checksum(data)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    with pytest.raises(ValueError, match="schema_version"):
        artifact_builder.load_probe_artifact(path, verify_root=root)
