import base64
import os
import subprocess
import sys
from types import SimpleNamespace

from rippletest.core import provenance, store
from rippletest.io import read_python_source
from rippletest.mcp import tools as mcp_tools
from rippletest.probe import coverage_bridge
from rippletest.triage.agent.tools import SandboxToolset
from rippletest.triage.decision import _gate_exec, patch


# CLI 顶层导入必须保持轻量:不能提前加载 pydantic、remote、probe、triage 或 eval。
def test_cli_import_does_not_load_pydantic_or_heavy_packages():
    proc = subprocess.run(
        [
            sys.executable, "-c",
            "import sys; from rippletest.cli import main; "
            "bad = [m for m in sys.modules if m == 'pydantic' or "
            "m.startswith(('pydantic.', 'rippletest.remote', "
            "'rippletest.probe', 'rippletest.triage', 'rippletest.eval'))]; "
            "assert not bad, bad",
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


# run_base_for_probe 的结果按 probe 代码/变异参数缓存,后续 include_base
# 的 probe 复用 base 结果而不重复执行。
def test_base_probe_cache_key_reused_after_run_base_for_probe(tmp_path):
    (tmp_path / "calc.py").write_text("def f(x):\n    return x >= 1\n", encoding="utf-8")
    raw = (tmp_path / "calc.py").read_bytes()
    pos = raw.index(b">=")
    cluster = {
        "cluster_id": "calc.py:2", "path": "calc.py", "qualname": "f",
        "lineno": 2, "span": [2, 2], "primary_mutant_id": "m1",
        "evaluations": [{
            "mutant_id": "m1", "operator": "cmp_boundary", "priority": 1,
            "byte_start": pos, "byte_end": pos + 2,
            "orig_b64": base64.b64encode(b">=").decode(),
            "mut_b64": base64.b64encode(b">").decode(),
        }],
    }
    artifact = {"base_ref": "base", "head_sha": "head", "clusters": [cluster]}
    sandbox_wt = SimpleNamespace(worktree_root=str(tmp_path), orig_root=str(tmp_path), source_rel=".")
    base_calls = 0

    with SandboxToolset(sandbox_wt, artifact, cluster, max_probes=2) as ts:
        ts._get_base_sandbox = lambda: sandbox_wt
        ts._base_location = lambda _sb: (False, (2, 2))

        def fake_run(_sb, _rel, _code, *, mutated_source=None, mutate_path=None,
                     hit_span=None, timeout=None):
            nonlocal base_calls
            if hit_span is not None:
                base_calls += 1
            return {
                "status": "passed", "returncode": 0, "hit_target_line": True,
                "observations": [{"label": "c1", "canonical_value": "1"}],
                "output_tail": "",
            }

        ts._run_probe_case = fake_run
        code = "def test_p():\n    assert True\n"
        first = ts.run_sandbox_probe(code, include_base=False)
        assert "base" not in first
        assert base_calls == 0

        ts.run_base_for_probe(0)
        assert base_calls == 1

        second = ts.run_sandbox_probe(code, include_base=True)
        assert second["base"]["status"] == "passed"
        assert base_calls == 1


# git 命令超时时 provenance 查询应降级为 None/False,不向调用方抛异常。
def test_provenance_handles_git_timeout_gracefully(monkeypatch, tmp_path):
    def raise_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=["git"], timeout=30)

    monkeypatch.setattr(provenance, "run_process", raise_timeout)
    assert provenance.resolve_commit(str(tmp_path), "HEAD") is None
    assert provenance.git_head_sha(str(tmp_path)) is None
    assert provenance.is_ancestor(str(tmp_path), "aaa", "bbb") is False


# 首个 sibling 超时后其余 sibling 标 skipped_timeout,但 total 仍保留完整分母,
# 避免超时虚增 kill rate。
def test_sibling_mutants_preserve_full_denominator_on_timeout(tmp_path):
    target = tmp_path / "calc.py"
    target.write_bytes(b"def f(x):\n    return x >= 1\n")
    pos = target.read_bytes().index(b">=")
    ge_b64 = base64.b64encode(b">=").decode()
    evals = [
        {"mutant_id": "primary", "status": "survived", "operator": "cmp_boundary",
         "byte_start": pos, "byte_end": pos + 2,
         "orig_b64": ge_b64, "mut_b64": base64.b64encode(b">").decode()},
        {"mutant_id": "s1", "status": "survived", "operator": "cmp_negate",
         "byte_start": pos, "byte_end": pos + 2,
         "orig_b64": ge_b64, "mut_b64": base64.b64encode(b"<").decode()},
        {"mutant_id": "s2", "status": "survived", "operator": "eq_flip",
         "byte_start": pos, "byte_end": pos + 2,
         "orig_b64": ge_b64, "mut_b64": base64.b64encode(b"==").decode()},
        {"mutant_id": "s3", "status": "survived", "operator": "cmp_boundary",
         "byte_start": pos, "byte_end": pos + 2,
         "orig_b64": ge_b64, "mut_b64": base64.b64encode(b"<=").decode()},
    ]

    def fake_run(_sb, _nodeids, *, timeout=10.0):
        return 124, "", ""

    killed, total, results = _gate_exec.run_sibling_mutants(
        SimpleNamespace(worktree_root=str(tmp_path)),
        str(target), evals, "primary", ["test_calc.py::test_f"], fake_run, 5.0,
    )
    assert killed == 0
    assert total == 3
    assert len(results) == 3
    assert results[0]["timed_out"] is True
    assert results[1]["skipped_timeout"] is True
    assert results[2]["skipped_timeout"] is True


# MCP 写路径限制在 .ripple/ 内并拒绝仓库源码;triage 结果最多返回 50 个 cluster
# 且剥离 evaluations 中原始变异 base64,减少上下文膨胀。
def test_mcp_write_path_fence_and_cluster_compaction(tmp_path, monkeypatch):
    res_escape = mcp_tools.call_tool(
        str(tmp_path), "ripple_probe_changes", {"out": "../escape.json"})
    assert res_escape["ok"] is False
    assert ".ripple/" in res_escape["error"]

    res_repo = mcp_tools.call_tool(
        str(tmp_path), "ripple_probe_changes", {"out": "calc.py"})
    assert res_repo["ok"] is False
    assert ".ripple/" in res_repo["error"]

    probe_file = tmp_path / ".ripple" / "probe.json"
    probe_file.parent.mkdir(parents=True)
    probe_file.write_text("{}", encoding="utf-8")
    many_clusters = [
        {
            "cluster_id": f"calc.py:{i}",
            "evaluations": [{
                "mutant_id": f"m{i}", "operator": "cmp_boundary",
                "orig_b64": "Pj0=", "mut_b64": "Pg==",
            }],
        }
        for i in range(60)
    ]
    monkeypatch.setattr(
        mcp_tools.probe_artifact_builder, "load_probe_artifact",
        lambda path, verify_root=None: {"summary": {}, "clusters": many_clusters},
    )
    monkeypatch.setattr(mcp_tools, "client_from_env", lambda: None)
    triaged = mcp_tools.call_tool(
        str(tmp_path), "ripple_triage_blindspots", {"probe_file": str(probe_file)})
    assert triaged["ok"] is True
    assert triaged["clusters_truncated"] is True
    assert len(triaged["clusters"]) == 50
    ev0 = triaged["clusters"][0]["evaluations"][0]
    assert "orig_b64" not in ev0 and "mut_b64" not in ev0


# 覆盖率桥读源码需遵循 PEP 263 编码声明,latin-1 文件不能因 UTF-8 解码失败。
def test_pep263_latin1_source_read_by_coverage_bridge(tmp_path):
    mod = tmp_path / "latin.py"
    mod.write_bytes(b"# -*- coding: latin-1 -*-\ndef greet():\n    return 'caf\xe9'\n")
    text = read_python_source(str(mod))
    assert "café" in text
    sources = coverage_bridge._read_sources(str(tmp_path), {"latin.py": {2, 3}})
    assert "latin.py" in sources
    assert "café" in sources["latin.py"]


# allow_stale 仅绕过严格版本校验,同时返回明确警告提示 --allow-stale 被使用。
def test_allow_stale_returns_explicit_warning(tmp_path, monkeypatch):
    monkeypatch.setattr(provenance, "resolve_commit", lambda _r, ref: ref)
    monkeypatch.setattr(provenance, "git_head_sha", lambda _r: "bbbbbbbbbbbb")
    monkeypatch.setattr(provenance, "is_ancestor", lambda _r, _a, _b: False)
    warn = store.validate_map_provenance(
        str(tmp_path), {"ref": "aaaaaaaaaaaa", "dirty": False}, allow_stale=True)
    assert warn is not None
    assert "--allow-stale" in warn


# 同一文件多个 class-targeted patch 无法安全自动合并时标为 unverified,
# 保留原 patch 内容且错误信息幂等不重复累加。
def test_reconcile_marks_class_target_patches_unverified(tmp_path):
    test_file = tmp_path / "test_cls.py"
    test_file.write_text("class TestA:\n    def test_one(self):\n        assert True\n", encoding="utf-8")
    p1 = tmp_path / "p1.patch"
    p2 = tmp_path / "p2.patch"
    original = {}
    for p, name in ((p1, "test_a"), (p2, "test_b")):
        original[p] = (
            "# target_test_class: TestA\n\n"
            "--- a/test_cls.py\n+++ b/test_cls.py\n"
            f"@@ -1,3 +1,5 @@\n+    def {name}(self):\n+        assert True\n"
        )
        p.write_text(original[p], encoding="utf-8")
    items = [
        {"gate_detail": {"patch_path": str(p1)}, "verdict": "needs_test"},
        {"gate_detail": {"patch_path": str(p2)}, "verdict": "needs_test"},
    ]
    patch.reconcile_same_file_patches(str(tmp_path), str(tmp_path), items)
    patch.reconcile_same_file_patches(str(tmp_path), str(tmp_path), items)
    assert items[0]["gate_detail"]["reconcile_verified"] is False
    assert items[1]["gate_detail"]["reconcile_verified"] is False
    assert any("class-targeted" in e for e in items[0]["gate_detail"]["errors"])
    assert len(items[0]["gate_detail"]["errors"]) == 1
    assert p1.read_text(encoding="utf-8") == original[p1]
    assert p2.read_text(encoding="utf-8") == original[p2]


# streaming 脏树指纹需覆盖未跟踪文件内容,同一路径内容变化后 digest 必须变化。
def test_streaming_git_dirty_fingerprint_detects_untracked_changes(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A"],
        cwd=tmp_path, check=True,
    )
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
        cwd=tmp_path, check=True,
    )
    extra = tmp_path / "extra.txt"
    extra.write_bytes(b"hello" * 20000)
    dirty1, digest1 = provenance.git_dirty_state(str(tmp_path))
    assert dirty1 is True
    extra.write_bytes(b"world" * 20000)
    dirty2, digest2 = provenance.git_dirty_state(str(tmp_path))
    assert dirty2 is True
    assert digest1 != digest2
    assert os.path.isfile(extra)
