import ast
import collections
import pathlib
import subprocess

import pytest

from rippletest.core import provenance, resolve, select, store
from rippletest.core.map_codec import MapExtras
from rippletest.eval import ablation_score
from rippletest.eval import shared as eval_shared
from rippletest.probe import artifacts as probe_artifacts
from rippletest.remote import map_store
from rippletest.triage.agent import loop as triage_loop


# 架构约束:将包内 import 归并为包级有向图,要求无环且 core/runtime
# 不得依赖 recording/remote 等上层包;io/paths/config 作为叶子工具例外。
def test_package_dependency_graph_is_strict_dag():
    root = pathlib.Path(store.__file__).resolve().parents[1]
    edges: dict[str, set[str]] = collections.defaultdict(set)
    for py in sorted(root.rglob("*.py")):
        rel = py.relative_to(root)
        pkg = rel.parts[0] if len(rel.parts) > 1 else "<root>"
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        for node in ast.walk(tree):
            target = None
            if isinstance(node, ast.Import):
                target = next((
                    alias.name for alias in node.names
                    if alias.name.startswith("rippletest.")),
                    None,
                )
            elif (isinstance(node, ast.ImportFrom)
                    and node.module
                    and node.module.startswith("rippletest.")):
                target = node.module
            if target:
                tpkg = target.split(".")[1]
                if tpkg != pkg and tpkg not in ("io", "paths", "config"):
                    edges[pkg].add(tpkg)

    assert "recording" not in edges["core"]
    assert "recording" not in edges["runtime"]
    assert "remote" not in edges["core"]

    visiting: set[str] = set()
    visited: set[str] = set()

    def dfs(node: str, trail: list[str]) -> None:
        visiting.add(node)
        for nxt in sorted(edges.get(node, ())):
            if nxt in visiting:
                cycle = " -> ".join([*trail[trail.index(nxt):], nxt])
                pytest.fail(f"package cycle detected: {cycle}")
            if nxt not in visited:
                dfs(nxt, [*trail, nxt])
        visiting.remove(node)
        visited.add(node)

    for pkg in sorted(edges):
        if pkg not in visited:
            dfs(pkg, [pkg])


def test_pull_map_atomic_returns_decoded_map_for_selection(tmp_path):
    repo = tmp_path / "repo"
    remote = tmp_path / "remote"
    repo.mkdir()
    remote.mkdir()
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "init", "-q"],
        cwd=repo, check=True,
    )
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A"],
        cwd=repo, check=True,
    )
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
        cwd=repo, check=True,
    )
    head = provenance.git_head_sha(str(repo))
    assert head is not None
    saved = store.save_map(
        str(repo),
        result={"test_calc.py::test_add": {"calc.py": {"add"}}},
        ref=head,
        extras=MapExtras(
            funcmaps={"calc.py": {1: "add", 2: "add"}},
            import_time={"calc.py": {"helper"}},
        ),
    )
    map_store.push(saved, str(remote), head)
    pathlib.Path(saved).unlink()

    resolved = map_store.resolve_map(str(repo), remote=str(remote))
    ripple_map = resolved.ripple_map
    assert isinstance(ripple_map["tests"]["test_calc.py::test_add"]["calc.py"], set)
    assert isinstance(ripple_map["import_time"]["calc.py"], set)
    assert 1 in ripple_map["funcmaps"]["calc.py"]

    selected = select.select_tests(
        ripple_map["tests"],
        func_changes={"calc.py": {"add"}},
        module_files=set(),
        data_changes=set(),
        reads={},
        all_nodeids={"test_calc.py::test_add"},
    )
    assert "test_calc.py::test_add" in selected


# 新增内容无法解析时 fail closed 到文件级 module_changes,不猜测函数归属。
def test_changed_functions_fails_closed_on_syntax_error_addition(tmp_path):
    (tmp_path / "broken.py").write_text("def broken(:\n    pass\n", encoding="utf-8")
    func_changes, module_changes = resolve.changed_functions(
        {"broken.py": {"mod": set(), "ins": {1, 2}}},
        ref="HEAD",
        cwd=str(tmp_path),
        funcmaps={"broken.py": {1: "ok"}},
        new_changes={"broken.py": {1, 2}},
    )
    assert "broken.py" in module_changes
    assert func_changes == {}


def test_verify_probe_freshness_rejects_missing_head_sha(tmp_path):
    payload = provenance.with_checksum({
        "schema_version": probe_artifacts.PROBE_SCHEMA_VERSION,
        "base_ref": "a" * 40,
        "head_sha": "",
        "dirty": False,
        "dirty_sha256": "0" * 64,
        "source_rel": ".",
        "operator_tier": "core",
        "budget": {
            "max_mutants": 50,
            "max_tests_per_mutant": 40,
            "per_mutant_timeout": 10.0,
            "time_budget": 90.0,
            "confirm_kills": False,
            "workers": 1,
        },
        "file_sha256": {},
        "summary": {
            "total_candidates": 0,
            "evaluated_mutants": 0,
            "killed": 0,
            "survived": 0,
            "inconclusive_test_cap": 0,
            "inconclusive_timeout": 0,
            "inconclusive_error": 0,
            "skipped_budget": 0,
            "invalid_syntax_dropped": 0,
        },
        "clusters": [],
        "unexecuted_branch_in_tested_func": [],
        "unexecuted_function": [],
        "unprobed_changes": [],
    })
    with pytest.raises(probe_artifacts.StaleProbeArtifactError, match="missing head_sha"):
        probe_artifacts.verify_probe_freshness(payload, str(tmp_path), check_head=True)


def test_triage_resume_fingerprint_tracks_token_budgets(tmp_path):
    artifact = {"schema_version": 2, "checksum": "abc"}
    fp_a = triage_loop._resume_fingerprint(
        artifact, object(),
        max_steps=5, max_gate_repairs=2, max_probes=3,
        max_tokens=1000, total_cap=2000,
        allowed_tools=None, intent_file=None, intent_text=None,
        patches_dir=str(tmp_path),
    )
    fp_b = triage_loop._resume_fingerprint(
        artifact, object(),
        max_steps=5, max_gate_repairs=2, max_probes=3,
        max_tokens=5000, total_cap=2000,
        allowed_tools=None, intent_file=None, intent_text=None,
        patches_dir=str(tmp_path),
    )
    assert fp_a != fp_b


def test_eval_resume_fingerprint_omits_llm_fields_when_client_is_none():
    fp = eval_shared.resume_fingerprint("replay", [{"case_id": "c1"}], config={"seed": 1}, client=None)
    fp_with_client = eval_shared.resume_fingerprint(
        "replay", [{"case_id": "c1"}], config={"seed": 1}, client=object())
    assert fp != fp_with_client


# 汇总 triaged_clusters 和 gate_pass_rate 时排除带 error 的 arm 行,
# 只统计产生有效 verdict 的结果。
def test_ablation_score_excludes_errored_rows_from_triaged_clusters():
    records = [
        {"case_id": "c1", "cluster_id": "cl1", "arm": "B1", "verdict": "unknown", "error": "boom", "gate_passed": False},
        {"case_id": "c1", "cluster_id": "cl2", "arm": "B1", "verdict": "needs_test", "gate_passed": True},
    ]
    blind_pack = [{"blind_id": "b1", "human_label": "sound_and_idiomatic"}]
    blind_key = [{"blind_id": "b1", "case_id": "c1", "cluster_id": "cl2", "arm": "B1"}]
    scored = ablation_score.score_ablation(records, blind_pack, blind_key)
    assert scored["arms"]["B1"]["triaged_clusters"] == 1
    assert scored["arms"]["B1"]["gate_pass_rate"] == 1.0


# 工作树 dirty 时不能信任 map 中烘焙的 funcmaps,避免未提交改动被映射错。
def test_dirty_map_disables_baked_funcmaps(tmp_path):
    from rippletest.core import selection_plan

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n",
        encoding="utf-8",
    )
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "init", "-q"],
        cwd=repo, check=True,
    )
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A"],
        cwd=repo, check=True,
    )
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
        cwd=repo, check=True,
    )
    head = provenance.git_head_sha(str(repo))
    assert head is not None
    (repo / "calc.py").write_text(
        "def add(a, b):\n    return a + b + 1\n",
        encoding="utf-8",
    )
    ripple_map = {
        "ref": head,
        "dirty": True,
        "source": ".",
        "tests": {"test_calc.py::test_add": {"calc.py": {"add"}}},
        "reads": {},
        "outside_reads": set(),
        "funcmaps": {"calc.py": {999: "wrong_dirty_line"}},
        "dynamic": {},
        "import_time": {},
        "durations": {},
    }
    plan = selection_plan.build_selection_plan(
        str(repo),
        ripple_map,
        head,
        {"test_calc.py::test_add"},
    )
    assert plan.func_changes == {"calc.py": {"add"}}
    assert "test_calc.py::test_add" in plan.selected


def test_resolve_map_error_includes_remote_miss_context(tmp_path):
    repo = tmp_path / "repo"
    remote = tmp_path / "remote"
    repo.mkdir()
    remote.mkdir()
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "init", "-q"],
        cwd=repo, check=True,
    )
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A"],
        cwd=repo, check=True,
    )
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
        cwd=repo, check=True,
    )
    ripple_dir = repo / ".ripple"
    ripple_dir.mkdir()
    (ripple_dir / "map.json").write_text("{invalid json", encoding="utf-8")
    with pytest.raises(ValueError, match="also has no map"):
        map_store.resolve_map(str(repo), remote=str(remote))


def test_triage_report_marks_reconcile_verification_failure():
    from rippletest.triage.report import render_triage_markdown

    md = render_triage_markdown({
        "items": [{
            "cluster_id": "a.py:10",
            "verdict": "unknown",
            "oracle_basis": "explicit_contract",
            "rationale": "merged patches conflicted",
            "verification": {
                "citation_verified": True,
                "execution_verified": False,
                "mutation_sensitive": True,
                "human_review_required": True,
            },
            "gate_detail": {
                "patch_path": ".ripple/patches/a_10.patch",
                "reconcile_verified": False,
            },
        }],
    })
    assert "[reconcile verification FAILED]" in md


def test_export_blind_review_pack_aligns_with_gate_passed(tmp_path):
    from rippletest.eval.ablation import export_blind_review_pack

    records = [
        {"arm": "B1", "case_id": "c1", "cluster_id": "cl1",
         "gate_passed": False, "patch_diff": "--- a/t.py\n+++ b/t.py\n"},
        {"arm": "B2", "case_id": "c1", "cluster_id": "cl1",
         "gate_passed": True, "patch_diff": ""},
    ]
    pack = str(tmp_path / "pack.jsonl")
    key = str(tmp_path / "key.jsonl")
    export_blind_review_pack(records, pack, key_path=key)
    key_rows = [
        line for line in pathlib.Path(key).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(key_rows) == 1
    assert '"B2"' in key_rows[0]
