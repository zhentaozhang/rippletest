import copy
import hashlib
import json
import os
import random
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from rippletest.defaults import EVAL_ABLATION_ARMS, EVAL_DEFAULT_SEED
from rippletest.eval.jsonl import read_jsonl, write_jsonl
from rippletest.eval.manifest import load_manifest
from rippletest.eval.resume import (
    prepare_manifest_run,
    run_manifest_resumable,
)
from rippletest.eval.shared import prepare_base_map, probe_head_artifact
from rippletest.eval.workflow import (
    EVAL_VERDICT_NAIVE_TEST,
    EVAL_VERDICT_NO_GAP,
    budget_from_case,
    managed_eval_client,
    run_naive_b1_arm,
)
from rippletest.io import write_text_file
from rippletest.probe.budget import ProbeBudget
from rippletest.runtime.sandbox import SandboxImportLeakError, SandboxWorktree
from rippletest.triage.agent.loop import run_triage_from_artifact
from rippletest.triage.agent.tools import build_seed_context
from rippletest.triage.config import DEFAULT_TRIAGE_CONFIG
from rippletest.triage.decision.patch import read_patch_diff

__all__ = [
    "EVAL_ABLATION_ARMS",
    "export_blind_review_pack",
    "render_ablation_markdown",
    "run_ablation_case",
    "run_ablation_manifest",
]


def _build_artifact(
    case: dict,
    budget: ProbeBudget,
    *,
    map_cache_dir: str | None = None,
) -> dict:
    repo = case["repo"]
    source_rel = case.get("source_rel", ".")
    base_sha = case["base"]
    head_sha = case["head"]
    base_map = prepare_base_map(
        repo, base_sha, source_rel, map_cache_dir=map_cache_dir)
    head_worktree = SandboxWorktree.for_ref(repo, head_sha, source_rel=source_rel)
    try:
        return probe_head_artifact(
            head_worktree, base_map, base_sha, source_rel, budget)
    finally:
        head_worktree.close()


def _base_result(
    arm: str,
    case: dict,
    sandbox_root: str,
    cluster: dict | None,
    *,
    probe_sec: float,
    triage_sec: float,
) -> dict:
    total_sec = float(probe_sec) + float(triage_sec)
    return {
        "arm": arm,
        "case_id": case.get("case_id", ""),
        "cluster_id": cluster.get("cluster_id") if cluster else None,
        "sandbox_root": sandbox_root,
        "probe_sec": round(float(probe_sec), 3),
        "triage_sec": round(float(triage_sec), 3),
        "elapsed_sec": round(total_sec, 3),
        "timing_scope": "probe_plus_triage",
        "runs": 1,
    }


def _review_context(cluster: dict, seed) -> dict:
    return {
        "cluster_id": cluster.get("cluster_id"),
        "path": cluster.get("path"),
        "lineno": cluster.get("lineno"),
        "qualname": cluster.get("qualname"),
        "target_source": seed.target_source,
        "diff_hunk": seed.diff_hunk,
        "primary_mutant": seed.primary_mutant,
    }


def _arm_worktree(case: dict) -> SandboxWorktree:
    return SandboxWorktree.for_ref(
        case["repo"], case["head"],
        source_rel=case.get("source_rel", "."))


def _run_single_arm(
    arm: str,
    case: dict,
    case_id: str,
    artifact: dict,
    cluster: dict,
    client,
    *,
    patches_dir: str,
    b0_worktree: SandboxWorktree,
    probe_sec: float,
) -> dict:
    # 各 arm 会修改 cluster(登记语义 mutant 等),先深拷贝避免相互污染;
    # B0 复用传入的 b0_worktree 且不跑 triage,B1 跑 naive arm,B2 禁用 probe,
    # B3 跑完整工具集;非 B0 arm 各自创建独立 worktree 并在 finally 关闭。
    cluster = copy.deepcopy(cluster)
    sandbox_wt = b0_worktree if arm == "B0" else _arm_worktree(case)
    started = time.perf_counter()
    try:
        ctx = build_seed_context(sandbox_wt, artifact, cluster)
        review = _review_context(cluster, ctx)
        if arm == "B0":
            summary = artifact.get("summary", {})
            result = _base_result(
                "B0", case, sandbox_wt.worktree_root, cluster,
                probe_sec=probe_sec, triage_sec=0.0)
            result.update({
                "verdict": "probe_only",
                "summary": summary,
                "clusters": len(artifact.get("clusters", [])),
                "patch_path": None,
                "patch_diff": "",
                "gate_passed": False,
                "tokens": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "cached_tokens": 0,
                "review_context": review,
            })
            return result
        if arm == "B1":
            arm_patches = os.path.join(patches_dir, f"{case_id}_{arm}")
            b1_usage: dict[str, int] = {}
            gate, tokens = run_naive_b1_arm(
                sandbox_wt, artifact, cluster, client, arm_patches,
                ctx=ctx, usage_out=b1_usage)
            result = _base_result(
                "B1", case, sandbox_wt.worktree_root, cluster,
                probe_sec=probe_sec,
                triage_sec=time.perf_counter() - started)
            result.update({
                "verdict": EVAL_VERDICT_NAIVE_TEST,
                "patch_path": gate.patch_path,
                "patch_diff": read_patch_diff(gate.patch_path),
                "gate_passed": gate.passed,
                "siblings_killed": gate.siblings_killed,
                "siblings_total": gate.siblings_total,
                "tokens": tokens,
                "prompt_tokens": b1_usage.get("prompt_tokens", 0),
                "completion_tokens": b1_usage.get("completion_tokens", 0),
                "cached_tokens": b1_usage.get("cached_tokens", 0),
                "review_context": review,
            })
            return result
        arm_patches = os.path.join(patches_dir, f"{case_id}_{arm}")
        artifact_one = {**artifact, "clusters": [cluster]}
        out = run_triage_from_artifact(
            sandbox_wt, artifact_one, client, max_items=1,
            patches_dir=arm_patches,
            allowed_tools=({"submit_decision"} if arm == "B2" else None))
        items = out.get("items") if isinstance(out, dict) else None
        first_item = (
            items[0] if isinstance(items, list) and items else None
        )
        item: dict = first_item if isinstance(first_item, dict) else {
            "verdict": "unknown", "gate_detail": {},
            "usage": {}, "verification": {}}
        gate_detail = item.get("gate_detail")
        if not isinstance(gate_detail, dict):
            gate_detail = {}
        usage = item.get("usage")
        if not isinstance(usage, dict):
            usage = {}
        patch_path = gate_detail.get("patch_path")
        result = _base_result(
            arm, case, sandbox_wt.worktree_root, cluster,
            probe_sec=probe_sec,
            triage_sec=time.perf_counter() - started)
        result.update({
            "verdict": item.get("verdict", "unknown"),
            "reason": item.get("reason"),
            "patch_path": patch_path,
            "patch_diff": read_patch_diff(patch_path),
            "gate_passed": bool(patch_path),
            "siblings_killed": gate_detail.get("siblings_killed", 0),
            "siblings_total": gate_detail.get("siblings_total", 0),
            "verification": item.get("verification", {}),
            "steps": int(usage.get("steps", 0)),
            "probes": int(usage.get("probes", 0)),
            "gate_repairs": int(usage.get("gate_repairs", 0)),
            "tokens": (int(usage.get("prompt_tokens", 0))
                       + int(usage.get("completion_tokens", 0))),
            "prompt_tokens": int(usage.get("prompt_tokens", 0)),
            "completion_tokens": int(usage.get("completion_tokens", 0)),
            "cached_tokens": int(usage.get("cached_tokens", 0)),
            "review_context": review,
        })
        return result
    finally:
        if arm != "B0":
            sandbox_wt.close()


def run_ablation_case(
    case: dict,
    client: Any,
    *,
    patches_dir: str = DEFAULT_TRIAGE_CONFIG.patches_dir,
    max_items: int = 1,
    map_cache_dir: str | None = None,
    parallel_arms: bool = False,
) -> list[dict]:
    budget = budget_from_case(case)
    case_id = str(case.get("case_id", "case")).replace("/", "_")
    artifact = _build_artifact(case, budget, map_cache_dir=map_cache_dir)
    summary = artifact.get("summary") or {}
    probe_sec = (
        float(summary.get("head_run_sec", 0.0))
        + float(summary.get("probe_only_sec", 0.0))
    )
    # probe 耗时只计入第一个 cluster,后续 cluster 复用同一 artifact;
    # 没有 survived cluster 时为每个 arm 输出 no_gap 行,保持结果矩阵完整。
    clusters = artifact.get("clusters", [])[:max_items]
    targets: list[dict | None] = list(clusters) if clusters else [None]
    results: list[dict] = []
    b0_worktree = _arm_worktree(case)
    try:
        for cluster_idx, cluster in enumerate(targets):
            cluster_probe_sec = probe_sec if cluster_idx == 0 else 0.0
            if cluster is None:
                for arm in EVAL_ABLATION_ARMS:
                    result = _base_result(
                        arm, case, b0_worktree.worktree_root, None,
                        probe_sec=cluster_probe_sec, triage_sec=0.0)
                    result.update({
                        "verdict": EVAL_VERDICT_NO_GAP, "patch_path": None,
                        "patch_diff": "", "gate_passed": False,
                        "tokens": 0, "prompt_tokens": 0,
                        "completion_tokens": 0, "cached_tokens": 0,
                        "review_context": None,
                    })
                    results.append(result)
                continue
            if not parallel_arms:
                for arm in EVAL_ABLATION_ARMS:
                    results.append(_run_single_arm(
                        arm, case, case_id, artifact, cluster, client,
                        patches_dir=patches_dir, b0_worktree=b0_worktree,
                        probe_sec=cluster_probe_sec))
            else:
                results.append(_run_single_arm(
                    "B0", case, case_id, artifact, cluster, client,
                    patches_dir=patches_dir, b0_worktree=b0_worktree,
                    probe_sec=cluster_probe_sec))
                llm_arms = [a for a in EVAL_ABLATION_ARMS if a != "B0"]
                by_arm: dict[str, dict] = {}
                with ThreadPoolExecutor(max_workers=len(llm_arms)) as exc:
                    futs = {
                        arm: exc.submit(
                            _run_single_arm, arm, case, case_id,
                            artifact, cluster, client,
                            patches_dir=patches_dir, b0_worktree=b0_worktree,
                            probe_sec=cluster_probe_sec)
                        for arm in llm_arms
                    }
                    for arm, fut in futs.items():
                        by_arm[arm] = fut.result()
                for arm in llm_arms:
                    results.append(by_arm[arm])
    finally:
        b0_worktree.close()
    for row in results:
        row["expected_clusters"] = len(targets)
    return results


def _blind_id(row: dict) -> str:
    key = "\x00".join(str(row.get(k, "")) for k in (
        "case_id", "cluster_id", "arm"))
    return "blind_" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


def export_blind_review_pack(
    results: list[dict],
    path: str,
    *,
    key_path: str | None = None,
    seed: int = EVAL_DEFAULT_SEED,
    only_patched: bool = True,
    preserve_existing: bool = False,
) -> str:
    # 按 seed 打乱待审行并生成稳定盲审 id;review_context 去掉 case_id/
    # cluster_id 避免评审者从上下文猜到 arm 或 case;preserve_existing 时
    # 按 blind_id 保留旧人工标签/备注,同时另写 key 文件保存 arm 映射。
    candidates = [
        row for row in results
        if (not only_patched) or bool(row.get("gate_passed"))
    ]
    random.Random(seed).shuffle(candidates)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    key_path = key_path or os.path.join(
        parent or ".", "blind_key.jsonl")
    key_parent = os.path.dirname(key_path)
    if key_parent:
        os.makedirs(key_parent, exist_ok=True)
    existing = {}
    if preserve_existing and os.path.exists(path):
        existing = {
            row.get("blind_id"): row for row in read_jsonl(path)
            if row.get("blind_id")
        }
    blind_lines: list[str] = []
    key_lines: list[str] = []
    seen: set[str] = set()
    for row in candidates:
        blind_id = _blind_id(row)
        if blind_id in seen:
            continue
        seen.add(blind_id)
        old = existing.get(blind_id) or {}
        review_context = row.get("review_context")
        if isinstance(review_context, dict):
            review_context = {
                key: value
                for key, value in review_context.items()
                if key not in ("case_id", "cluster_id")
            }
        blind = {
            "blind_id": blind_id,
            "review_context": review_context,
            "patch_diff": row.get("patch_diff", ""),
            "siblings_killed": row.get("siblings_killed", 0),
            "siblings_total": row.get("siblings_total", 0),
            "human_label": old.get("human_label", ""),
            "notes": old.get("notes", ""),
        }
        blind_lines.append(json.dumps(blind, ensure_ascii=False) + "\n")
        key = {
            "blind_id": blind_id,
            "case_id": row.get("case_id"),
            "cluster_id": row.get("cluster_id"),
            "arm": row.get("arm"),
            "tokens": row.get("tokens", 0),
            "elapsed_sec": row.get("elapsed_sec", 0.0),
        }
        key_lines.append(json.dumps(key, ensure_ascii=False) + "\n")
    write_text_file(path, "".join(blind_lines))
    write_text_file(key_path, "".join(key_lines))
    return path


def render_ablation_markdown(results: list[dict]) -> str:
    arms: dict[str, list[dict]] = {}
    for row in results:
        arms.setdefault(row["arm"], []).append(row)
    out = ["## 🧪 ripple eval ablation (B0-B3)", "",
           ("| Arm | Cases | Gate-passed patches | Tokens | "
            "Probe sec | Triage sec | Total sec |"),
           ("|-----|-------|---------------------|--------|"
            "-----------|------------|-----------|")]
    for arm in EVAL_ABLATION_ARMS:
        rows = arms.get(arm, [])
        passed = sum(1 for r in rows if r.get("gate_passed"))
        tokens = sum(int(r.get("tokens", 0)) for r in rows)
        probe = sum(float(r.get("probe_sec", 0.0)) for r in rows)
        triage = sum(float(r.get("triage_sec", 0.0)) for r in rows)
        total = sum(float(r.get("elapsed_sec", 0.0)) for r in rows)
        out.append(
            f"| {arm} | {len(rows)} | {passed} | {tokens} | "
            f"{probe:.3f} | {triage:.3f} | {total:.3f} |")
    out += ["", ("Single run per arm/cluster (runs=1); no repeat-run "
                 "consistency, confidence-interval, or equivalence claim "
                 "is made."), ""]
    return "\n".join(out)


def run_ablation_manifest(
    manifest_path: str,
    out_path: str,
    *,
    client: Any = None,
    seed: int = EVAL_DEFAULT_SEED,
    summary_md: str | None = None,
    blind_pack_path: str | None = None,
    blind_key_path: str | None = None,
    max_items: int = 1,
    resume: bool = False,
    map_cache_dir: str | None = None,
    jobs: int = 1,
    parallel_arms: bool = False,
) -> list[dict]:
    with managed_eval_client(
        client, seed=seed,
        error_message="RIPPLE_LLM_API_KEY is required for ablation arms",
    ) as active_client:
        return _run_ablation_manifest_inner(
            manifest_path, out_path, client=active_client, seed=seed,
            summary_md=summary_md, blind_pack_path=blind_pack_path,
            blind_key_path=blind_key_path, max_items=max_items,
            resume=resume, map_cache_dir=map_cache_dir, jobs=jobs,
            parallel_arms=parallel_arms)


def _run_ablation_manifest_inner(
    manifest_path: str,
    out_path: str,
    *,
    client,
    seed: int,
    summary_md: str | None,
    blind_pack_path: str | None,
    blind_key_path: str | None,
    max_items: int,
    resume: bool,
    map_cache_dir: str | None,
    jobs: int,
    parallel_arms: bool,
) -> list[dict]:
    cases, fingerprint, existing_by_case = prepare_manifest_run(
        load_manifest(manifest_path),
        manifest_path,
        out_path,
        kind="ablation",
        config={
            "seed": seed,
            "max_items": max_items,
            "arms": list(EVAL_ABLATION_ARMS),
        },
        client=client,
        resume=resume,
        key_fn=lambda row: (
            str(row.get("cluster_id") or ""),
            str(row.get("arm", "")),
        ),
    )

    def _cached_rows(
        case: dict, cached_map: dict | None,
    ) -> list[dict] | None:
        if not cached_map:
            return None
        # 只有缓存覆盖预期数量的 cluster 且每个 cluster 都有全部 arms
        # 时才直接复用,否则重跑,避免部分缓存造成缺失行。
        arms_by_cluster: dict[str, set[str]] = {}
        expected_clusters = 0
        for (cluster_id, arm), cached_row in cached_map.items():
            arms_by_cluster.setdefault(cluster_id, set()).add(arm)
            raw_exp = cached_row.get("expected_clusters")
            if isinstance(raw_exp, int) and raw_exp > expected_clusters:
                expected_clusters = raw_exp
        if (arms_by_cluster
                and len(arms_by_cluster) >= expected_clusters
                and all(set(EVAL_ABLATION_ARMS).issubset(g)
                        for g in arms_by_cluster.values())):
            return list(cached_map.values())
        return None

    def _run_case(idx: int, case: dict, tmp: str) -> list[dict]:
        case_id = str(case.get("case_id", ""))
        case_kwargs: dict[str, Any] = {
            "patches_dir": os.path.join(tmp, f"case_{idx}"),
            "max_items": max_items,
            "parallel_arms": parallel_arms,
        }
        if map_cache_dir:
            case_kwargs["map_cache_dir"] = map_cache_dir
        # SandboxImportLeakError 直接上抛(全局安全中止),其余单 case 异常
        # 转为每个 arm 的 unknown 行并带 error,保证 manifest 结果完整。
        try:
            return run_ablation_case(case, client, **case_kwargs)
        except SandboxImportLeakError:
            raise
        except Exception as exc:  # noqa: BLE001
            return [{
                "arm": arm,
                "case_id": case_id,
                "cluster_id": None,
                "verdict": "unknown",
                "patch_path": None,
                "patch_diff": "",
                "gate_passed": False,
                "tokens": 0,
                "error": f"{type(exc).__name__}: {exc}",
            } for arm in EVAL_ABLATION_ARMS]

    chunks = run_manifest_resumable(
        cases,
        progress_path=out_path,
        fingerprint=fingerprint,
        existing_by_case=existing_by_case,
        jobs=jobs,
        cached_rows=_cached_rows,
        execute_case=_run_case,
        tmp_prefix="ripple-ablation-",
    )
    results = [row for chunk in chunks for row in chunk]
    write_jsonl(out_path, results)
    blind = blind_pack_path or os.path.join(
        os.path.dirname(out_path) or ".", "blind_review_pack.jsonl")
    export_blind_review_pack(
        results, blind, key_path=blind_key_path, seed=seed,
        preserve_existing=resume)
    if summary_md:
        write_text_file(summary_md, render_ablation_markdown(results))
    return results
