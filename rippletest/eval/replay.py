import base64
import os
import random
import subprocess
from dataclasses import dataclass

from rippletest.core import provenance, store
from rippletest.defaults import EVAL_DEFAULT_SEED
from rippletest.eval.base_record import record_base_map
from rippletest.eval.jsonl import read_jsonl, write_jsonl
from rippletest.eval.manifest import (
    clean_source_rel,
    expand_manifest,
    load_manifest,
)
from rippletest.eval.metrics import (
    HUMAN_LABEL_KEY,
    M3_THRESHOLDS,
    evaluate_m3_readiness,
    extract_human_label,
    render_replay_markdown,
)
from rippletest.eval.resume import (
    prepare_resume_state,
    run_manifest_resumable,
)
from rippletest.eval.workflow import budget_from_case
from rippletest.io import write_text_file
from rippletest.probe import execution
from rippletest.probe.schema import empty_probe_summary
from rippletest.runtime.file_edit import replace_span, replaced_file
from rippletest.runtime.sandbox import (
    SandboxImportLeakError,
    SandboxWorktree,
    raise_for_import_leak,
    run_sandbox_pytest,
)
from rippletest.runtime.sandbox_process import failed_nodeids

__all__ = [
    "M3_THRESHOLDS",
    "ReplayOutcome",
    "evaluate_m3_readiness",
    "execute_replay",
    "expand_manifest",
    "load_manifest",
    "render_replay_markdown",
    "run_replay_case",
    "run_replay_manifest",
]

@dataclass(frozen=True)
class ReplayOutcome:
    results: tuple[dict, ...]
    readiness: dict
    out_path: str
    summary_md_path: str | None = None
    survivor_sample_path: str | None = None


def _survivor_samples(result_base: dict, artifact: dict) -> list[dict]:
    samples = []
    for cluster in artifact.get("clusters", []):
        for evaluation in cluster.get("evaluations", []):
            if evaluation.get("status") != "survived":
                continue
            samples.append({
                **result_base,
                "cluster_id": cluster["cluster_id"],
                "mutant_id": evaluation["mutant_id"],
                "operator": evaluation["operator"],
                "path": cluster["path"],
                "qualname": cluster.get("qualname"),
                "lineno": cluster.get("lineno"),
                "orig_preview": evaluation.get("orig_preview", ""),
                "mut_preview": evaluation.get("mut_preview", ""),
                "covering_tests": cluster.get("covering_tests", []),
                "human_label": "",
            })
    return samples


def _empty_summary() -> dict:
    return empty_probe_summary()


def _failed_nodeids(proc: subprocess.CompletedProcess) -> set[str]:
    return failed_nodeids(
        (proc.stdout or "") + "\n" + (proc.stderr or ""))


def _verify_survivor_false_negatives(
    head_worktree: SandboxWorktree,
    artifact: dict,
    *,
    sample_count: int,
    seed: int,
) -> tuple[int, int]:
    if sample_count <= 0:
        return 0, 0
    # 对抽样 survived mutant 在 head 上重新应用并跑测试:若出现基线之外的
    # 新失败,说明它其实被现有测试杀死,是 probe 的假阴性,计入 missed 审计。
    pool: list[tuple[str, dict]] = []
    for cluster in artifact.get("clusters", []):
        path = cluster.get("path", "")
        for evaluation in cluster.get("evaluations", []):
            if evaluation.get("status") == "survived" and "mut_b64" in evaluation:
                pool.append((path, evaluation))
    if not pool:
        return 0, 0
    try:
        baseline = run_sandbox_pytest(
            head_worktree, ["-q", "--tb=no"], timeout=300)
    except SandboxImportLeakError:
        raise
    except (OSError, RuntimeError, TimeoutError,
            subprocess.TimeoutExpired):
        return 0, 0
    raise_for_import_leak(baseline)
    if baseline.returncode not in (0, 1):
        return 0, 0
    baseline_failures = _failed_nodeids(baseline)
    k = min(sample_count, len(pool))
    chosen = random.Random(seed).sample(pool, k)
    checked = 0
    missed = 0
    for path, evaluation in chosen:
        target = os.path.join(head_worktree.worktree_root, *path.split("/"))
        try:
            with open(target, "rb") as fh:
                raw = fh.read()
            mutated = replace_span(
                raw, int(evaluation["byte_start"]), int(evaluation["byte_end"]),
                base64.b64decode(evaluation["mut_b64"]),
            )
            with replaced_file(target, mutated):
                proc = run_sandbox_pytest(
                    head_worktree, ["-q", "--tb=no"], timeout=300)
        except SandboxImportLeakError:
            raise
        except (OSError, ValueError, RuntimeError, TimeoutError,
                subprocess.TimeoutExpired):
            continue
        raise_for_import_leak(proc)
        if proc.returncode not in (0, 1):
            continue
        checked += 1
        if _failed_nodeids(proc) - baseline_failures:
            missed += 1
    return checked, missed


def run_replay_case(
    case: dict,
    *,
    verify_full_suite: bool = False,
    verify_survivor_false_negative_sample: int = 0,
    seed: int = EVAL_DEFAULT_SEED,
    map_cache_dir: str | None = None,
) -> dict:
    repo = case["repo"]
    base_ref = case["base"]
    head_ref = case["head"]
    source_rel = clean_source_rel(case.get("source_rel"))
    base_sha = provenance.resolve_commit(repo, base_ref)
    head_sha = provenance.resolve_commit(repo, head_ref)
    result_base = {
        "case_id": case.get("case_id", ""),
        "repo": repo,
        "base_ref": base_sha or base_ref,
        "head_sha": head_sha or head_ref,
        "source_rel": source_rel,
    }
    if case.get("labels") is not None:
        result_base["labels"] = case["labels"]
    if case.get("label") is not None:
        result_base["label"] = case["label"]

    # 构造统一的失败 case 行；leak=True 时标 sandbox_leak，否则记 commit_error，
    # 供 readiness 统计区分普通执行失败与沙箱隔离泄漏。
    def failed(msg: str, *, leak: bool = False,
               rc: int | None = None) -> dict:
        return {
            **result_base,
            "commit_error": not leak,
            "error": msg,
            "sandbox_leak": leak,
            "exit_code": rc,
            "summary": _empty_summary(),
            "head_run_sec": 0.0,
            "probe_only_sec": 0.0,
            "clusters": [],
            "survivors": [],
            "survivor_count": 0,
            "full_suite_verified": False,
            "full_suite_returncode": None,
        }

    if not base_sha or not head_sha:
        return failed(f"cannot resolve refs: base={base_ref} head={head_ref}")

    base_worktree = None
    head_worktree = None
    try:
        budget = budget_from_case(case)
        base_worktree = SandboxWorktree.for_ref(
            repo, base_sha, source_rel=source_rel)
        rc, out = record_base_map(
            repo, base_worktree.worktree_root, source_rel, map_cache_dir=map_cache_dir)
        if rc != 0:
            return failed(f"base record failed rc={rc}: {out[-500:]}")
        base_map = store.load_map(base_worktree.worktree_root)
        base_worktree.close()
        base_worktree = None

        head_worktree = SandboxWorktree.for_ref(
            repo, head_sha, source_rel=source_rel)
        selection = execution.select_probe_tests(
            head_worktree, base_map, base_sha, source=source_rel)
        full_rc = None
        full_verified = False
        if verify_full_suite:
            try:
                full = run_sandbox_pytest(
                    head_worktree, ["-q", "--tb=no"], timeout=600)
                raise_for_import_leak(full)
                full_rc = int(full.returncode)
                full_verified = full_rc == 0
            except SandboxImportLeakError:
                raise
            except Exception:  # noqa: BLE001
                full_rc = -1
        result = execution.execute_probe_snapshot(
            head_worktree, base_sha, base_map, selection=selection,
            source_rel=source_rel, budget=budget)
        if result.artifact is None:
            failed_result = failed(
                result.error or f"probe failed rc={result.exit_code}",
                leak=(result.error_kind == execution.PROBE_ERROR_IMPORT_LEAK),
                rc=result.exit_code)
            failed_result["full_suite_verified"] = full_verified
            failed_result["full_suite_returncode"] = full_rc
            return failed_result
        artifact = result.artifact
        summary = artifact["summary"]
        survivors = _survivor_samples(result_base, artifact)
        checked, missed = _verify_survivor_false_negatives(
            head_worktree, artifact,
            sample_count=verify_survivor_false_negative_sample, seed=seed)
        return {
            **result_base,
            "commit_error": False,
            "error": None,
            "sandbox_leak": False,
            "exit_code": 0,
            "summary": summary,
            "head_run_sec": summary.get("head_run_sec", 0.0),
            "probe_only_sec": summary.get("probe_only_sec", 0.0),
            "clusters": artifact.get("clusters", []),
            "survivors": survivors,
            "survivor_count": len(survivors),
            "full_suite_verified": full_verified,
            "full_suite_returncode": full_rc,
            "survivor_fn_checked": checked,
            "survivor_fn_missed": missed,
        }
    # 普通错误包装成 error 结果行让批量回放继续;沙箱 import leak 必须向上传播。
    except SandboxImportLeakError:
        raise
    except Exception as exc:  # noqa: BLE001
        return failed(f"{type(exc).__name__}: {exc}")
    finally:
        if base_worktree is not None:
            base_worktree.close()
        if head_worktree is not None:
            head_worktree.close()


def run_replay_manifest(
    rows: list[dict],
    *,
    manifest_dir: str | None = None,
    seed: int = EVAL_DEFAULT_SEED,
    verify_full_suite_sample: int = 0,
    verify_survivor_false_negative_sample: int = 0,
    progress_path: str | None = None,
    resume: bool = False,
    map_cache_dir: str | None = None,
    jobs: int = 1,
) -> list[dict]:
    cases = expand_manifest(rows, manifest_dir=manifest_dir)
    fingerprint, existing_by_case = prepare_resume_state(
        cases,
        out_path=progress_path,
        kind="replay",
        config={
            "seed": seed,
            "verify_full_suite_sample": verify_full_suite_sample,
            "verify_survivor_fn_sample": verify_survivor_false_negative_sample,
            "map_cache_dir": map_cache_dir,
        },
        resume=resume,
        key_fn=lambda row: (),
    )
    # 按 seed 可复现地抽取要运行全量测试验证的 case,避免每个 case 都付出全量耗时。
    n_verify = max(0, min(int(verify_full_suite_sample), len(cases)))
    verify_idx = set(
        random.Random(seed).sample(range(len(cases)), n_verify)
    ) if n_verify else set()

    def _cached_rows(
        case: dict, cached_map: dict | None,
    ) -> list[dict] | None:
        if not cached_map:
            return None
        return [next(iter(cached_map.values()))]

    def _run_case(idx: int, case: dict, _tmp: str) -> list[dict]:
        extra_kwargs: dict = {}
        if verify_survivor_false_negative_sample:
            extra_kwargs["verify_survivor_false_negative_sample"] = (
                verify_survivor_false_negative_sample)
            extra_kwargs["seed"] = seed + idx
        if map_cache_dir:
            extra_kwargs["map_cache_dir"] = map_cache_dir
        return [run_replay_case(
            case, verify_full_suite=idx in verify_idx, **extra_kwargs)]

    chunks = run_manifest_resumable(
        cases,
        progress_path=progress_path,
        fingerprint=fingerprint,
        existing_by_case=existing_by_case,
        jobs=jobs,
        cached_rows=_cached_rows,
        execute_case=_run_case,
    )
    return [row for chunk in chunks for row in chunk]


def execute_replay(
    manifest_path: str,
    out_path: str,
    *,
    seed: int = EVAL_DEFAULT_SEED,
    sample_survivors: str | None = None,
    summary_md: str | None = None,
    verify_full_suite_sample: int = 0,
    verify_survivor_false_negative_sample: int = 0,
    resume: bool = False,
    map_cache_dir: str | None = None,
    jobs: int = 1,
) -> ReplayOutcome:
    manifest_path = os.path.abspath(manifest_path)
    rows = load_manifest(manifest_path)
    manifest_dir = os.path.dirname(manifest_path)
    results = run_replay_manifest(
        rows, manifest_dir=manifest_dir, seed=seed,
        verify_full_suite_sample=verify_full_suite_sample,
        verify_survivor_false_negative_sample=verify_survivor_false_negative_sample,
        progress_path=out_path, resume=resume,
        map_cache_dir=map_cache_dir, jobs=jobs)
    write_jsonl(out_path, results)

    active_case_ids = {str(r.get("case_id", "")) for r in results}
    sample_rows = read_jsonl(sample_survivors) if sample_survivors else []
    existing_labels: list[object] = [
        obj for obj in sample_rows
        if extract_human_label(obj) is not None
        and str(obj.get("case_id", "")) in active_case_ids
    ]
    if sample_survivors:
        samples = [
            survivor for result in results
            for survivor in result.get("survivors", [])
        ]
        if not sample_rows:
            write_jsonl(sample_survivors, samples)
        elif samples:
            def sample_key(row: dict) -> tuple:
                return (
                    str(row.get("case_id", "")),
                    str(row.get("cluster_id", "")),
                    str(row.get("mutant_id", "")),
                )

            # 合并 survivor 抽样时保留旧行中人工填写的标签/备注/reviewer,
            # 并保留本次结果中已不存在的历史行,避免重跑丢弃已有评审。
            label_keys = (HUMAN_LABEL_KEY, "notes", "reviewer")
            old_by_key = {
                sample_key(row): row for row in sample_rows
            }
            merged = []
            seen = set()
            for sample in samples:
                key = sample_key(sample)
                seen.add(key)
                old = old_by_key.get(key)
                if old:
                    preserved = {
                        k: old[k] for k in label_keys
                        if k in old and old[k] is not None
                    }
                    merged.append({**sample, **preserved})
                else:
                    merged.append(sample)
            for row in sample_rows:
                key = sample_key(row)
                if key not in seen:
                    seen.add(key)
                    merged.append(row)
            write_jsonl(sample_survivors, merged)
    readiness = evaluate_m3_readiness(
        results, labels=existing_labels if existing_labels else None)
    if summary_md:
        write_text_file(
            summary_md, render_replay_markdown(results, readiness))
    return ReplayOutcome(
        results=tuple(results),
        readiness=readiness,
        out_path=out_path,
        summary_md_path=summary_md,
        survivor_sample_path=sample_survivors,
    )
