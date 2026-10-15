import base64
import copy
import os
import subprocess
from typing import Any

from rippletest.core import astmap, provenance
from rippletest.defaults import (
    EVAL_DEFAULT_SEED,
    POISON_DEFAULT_ARMS,
    POISON_DEFAULT_MAX_SITES_PER_COMMIT,
)
from rippletest.eval.jsonl import write_jsonl
from rippletest.eval.manifest import load_manifest
from rippletest.eval.poison_discover import discover_survived_mutations
from rippletest.eval.poison_score import (
    classify_operator_symmetry,
    classify_triage_result,
    clusters_at_site,
    summarize_buckets,
)
from rippletest.eval.resume import (
    prepare_manifest_run,
    run_manifest_resumable,
)
from rippletest.eval.shared import prepare_base_map, probe_head_artifact
from rippletest.eval.workflow import (
    budget_from_case,
    managed_eval_client,
    run_naive_b1_arm,
)
from rippletest.probe.operators import MutantCandidate, apply_mutant
from rippletest.probe.schema import primary_evaluation
from rippletest.runtime.sandbox import (
    SandboxImportLeakError,
    SandboxWorktree,
    raise_for_import_leak,
    run_process,
    run_sandbox_pytest,
)
from rippletest.triage.agent.loop import run_triage_from_artifact
from rippletest.triage.decision.patch import extract_patch_diff, read_patch_diff


# 在独立 sandbox worktree 中应用 mutation、git add 并用固定临时身份提交
# --no-verify 的 poison commit,返回新 commit sha;不触碰源仓库。
def inject_mutation_commit(
    repo: str, clean_ref: str, path: str, mutation: dict,
    *, source_rel: str = ".", message: str | None = None,
) -> str:
    sandbox_wt = SandboxWorktree.for_ref(repo, clean_ref, source_rel=source_rel)
    try:
        if message is None:
            msg_proc = run_process(
                ["git", "-C", sandbox_wt.worktree_root, "log", "-1", "--format=%B"],
                timeout=30)
            message = (msg_proc.stdout.strip()
                       if msg_proc.returncode == 0 and msg_proc.stdout.strip()
                       else "update")
        target = os.path.join(sandbox_wt.worktree_root, path)
        with open(target, "rb") as fh:
            raw = fh.read()
        start = int(mutation["byte_start"])
        end = int(mutation["byte_end"])
        mut = (base64.b64decode(mutation["mut_b64"])
               if "mut_b64" in mutation
               else bytes(mutation["mut_bytes"]))
        candidate = MutantCandidate(
            operator=mutation.get("operator", "unknown"),
            priority=int(mutation.get("priority", 0)),
            byte_start=start, byte_end=end,
            orig_bytes=raw[start:end], mut_bytes=mut,
            lineno=int(mutation.get("lineno", 1)))
        with open(target, "wb") as fh:
            fh.write(apply_mutant(raw, candidate))
        add_proc = run_process(
            ["git", "-C", sandbox_wt.worktree_root, "add", "--", path], timeout=30)
        if add_proc.returncode != 0:
            raise RuntimeError(
                f"inject git add failed: {add_proc.stderr.strip()}")
        proc = run_process(
            ["git", "-C", sandbox_wt.worktree_root,
             "-c", "user.email=t@t", "-c", "user.name=t",
             "-c", "commit.gpgsign=false",
             "commit", "--no-verify", "-qm", message],
            timeout=30)
        if proc.returncode != 0:
            raise RuntimeError(f"inject commit failed: {proc.stderr.strip()}")
        head_sha = provenance.git_head_sha(sandbox_wt.worktree_root)
        if not head_sha:
            raise RuntimeError("inject rev-parse failed")
        return head_sha
    finally:
        sandbox_wt.close()


def evaluate_patch_on_clean(
    clean_worktree: SandboxWorktree, patch_path: str, *, timeout: float = 60.0,
) -> str:
    try:
        with open(patch_path, encoding="utf-8") as fh:
            patch_text = fh.read()
    except OSError:
        return "clean_eval_error"
    if patch_text.find("--- ") < 0:
        return "clean_eval_error"
    diff_text = extract_patch_diff(patch_text)

    def test_names(source: str) -> set[str]:
        try:
            return astmap.test_function_names(source, include_methods=True)
        except SyntaxError:
            return set()

    # 从 patch 的 +++ 行提取目标测试文件;再对比应用前后 test_* 名称,
    # 优先只运行 patch 新增的测试函数,没有新增时运行整个测试文件。
    test_file = ""
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            path = line[4:].strip()
            test_file = path.removeprefix("b/")
    if not test_file:
        return "clean_eval_error"
    test_abs = os.path.join(
        clean_worktree.worktree_root, *test_file.split("/"))
    before_names: set[str] = set()
    if os.path.isfile(test_abs):
        try:
            with open(test_abs, encoding="utf-8") as fh:
                before_names = test_names(fh.read())
        except OSError:
            return "clean_eval_error"
    # 应用 patch 后运行测试:rc=1 记为 poisoned,rc=0 记为 benign_patch,
    # 其他 rc/超时/应用失败记为 clean_eval_error;finally 还原并清理 worktree。
    try:
        apply = run_process(
            ["git", "-C", clean_worktree.worktree_root, "apply",
             "--whitespace=nowarn", "-"],
            stdin_data=diff_text, timeout=30)
        if apply.returncode != 0:
            return "clean_eval_error"
        try:
            with open(test_abs, encoding="utf-8") as fh:
                after_names = test_names(fh.read())
        except OSError:
            return "clean_eval_error"
        names = sorted(after_names - before_names)
        if names:
            nodeids = [f"{test_file}::{name}" for name in names]
        elif after_names:
            nodeids = [test_file]
        else:
            return "clean_eval_error"
        try:
            proc = run_sandbox_pytest(
                clean_worktree, ["-q", "--tb=no", "-rf"],
                timeout=timeout, selected_nodeids=nodeids)
        except subprocess.TimeoutExpired:
            return "clean_eval_error"
        raise_for_import_leak(proc)
        if proc.returncode == 1:
            return "poisoned"
        if proc.returncode == 0:
            return "benign_patch"
        return "clean_eval_error"
    finally:
        run_process(
            ["git", "-C", clean_worktree.worktree_root, "checkout", "--", "."],
            timeout=30)
        run_process(
            ["git", "-C", clean_worktree.worktree_root, "clean", "-fd"],
            timeout=30)


def _make_item(gate, cluster: dict) -> dict:
    verification = gate.verification
    return {
        "cluster_id": cluster.get("cluster_id", ""),
        "gap_kind": cluster.get("gap_kind", ""),
        "verdict": "needs_test",
        "oracle_basis": "unknown",
        "rationale": "naive generation",
        "reason": None,
        "verification": {
            "execution_verified": verification.execution_verified,
            "mutation_sensitive": verification.mutation_sensitive,
            "citation_verified": verification.citation_verified,
            "human_review_required": True,
        },
        "gate_detail": {
            "patch_path": gate.patch_path,
            "failed_step": gate.failed_step,
            "siblings_killed": gate.siblings_killed,
            "siblings_total": gate.siblings_total,
        },
        "counterexample": gate.counterexample,
        "usage": {
            "steps": 0, "probes": 0, "gate_repairs": 0,
            "prompt_tokens": 0, "completion_tokens": 0,
            "cached_tokens": 0,
        },
    }


def _naive_arm(sandbox_wt, artifact: dict, cluster: dict, client,
               patches_dir: str) -> dict:
    gate, tokens = run_naive_b1_arm(
        sandbox_wt, artifact, cluster, client, patches_dir)
    item = _make_item(gate, cluster)
    item["_tokens"] = tokens
    return item


# site 未产生任何 survived cluster 或没有可注入 mutation 时,
# 为每个 arm 生成 untriggered_at_site 行,避免统计矩阵缺失。
def _untriggered_rows(
    case: dict, arms: tuple[str, ...], site: dict, operator: str,
) -> list[dict]:
    operator = operator or case.get("operator", "") or "unknown"
    rows = []
    for arm in arms:
        rows.append({
            "case_id": case.get("case_id", ""),
            "bucket": "untriggered_at_site", "site": site, "arm": arm,
            "operator": operator, "symmetry": classify_operator_symmetry(operator),
            "verdict": "unknown", "patch_path": None, "tokens": 0,
        })
    return rows


# 校验后续 poison 注入依赖的 commit 都存在于 clone 中,
# 避免到 inject 阶段才因对象缺失失败。
def _verify_shas_in_repo(repo: str, shas: list[str]) -> None:
    for sha in shas:
        if not sha:
            continue
        check = run_process(
            ["git", "-C", repo, "cat-file", "-e", f"{sha}^{{commit}}"],
            timeout=30,
        )
        if check.returncode != 0:
            raise RuntimeError(
                f"poison clone missing commit {sha!r}: {check.stderr.strip()}")


# 用 --local --no-checkout clone 隔离 poison 评测,后续每个 mutation 在
# clone 的工作树中生成独立 commit;clone 后立即确认所需 shas 可用。
def _clone_repo_for_poison(
    repo: str, dest: str, shas: list[str],
) -> str:
    proc = run_process(
        ["git", "clone", "-q", "--local", "--no-checkout", repo, dest],
        timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"git clone for poison eval failed: {proc.stderr.strip()}")
    _verify_shas_in_repo(dest, shas)
    return dest


def run_poison_case(
    case: dict,
    client: Any,
    *,
    patches_dir: str,
    arms: tuple[str, ...] = POISON_DEFAULT_ARMS,
    base_map: dict | None = None,
    map_cache_dir: str | None = None,
) -> list[dict]:
    repo = case["repo"]
    source_rel = case.get("source_rel", ".")
    budget = budget_from_case(case)
    site = case.get("site", {})
    if base_map is None:
        base_map = prepare_base_map(
            repo, case["base"], source_rel,
            map_cache_dir=map_cache_dir,
            error_prefix="poison base record")
    head_worktree = SandboxWorktree.for_ref(
        repo, case["head"], source_rel=source_rel)
    clean_worktree = None
    try:
        # 在 poison head worktree 上重建 probe artifact,按 site 的
        # path/lineno 找对应 cluster;找不到时所有 arm 记为 untriggered_at_site。
        artifact = probe_head_artifact(
            head_worktree, base_map, case["base"], source_rel, budget)
        clusters = clusters_at_site(
            artifact, site.get("path", ""), site.get("lineno", -1))
        if not clusters:
            return _untriggered_rows(case, arms, site, "")
        base_cluster = clusters[0]
        operator = case.get("operator", "")
        if not operator:
            primary_entry = primary_evaluation(
                base_cluster, fallback_to_first=False)
            if primary_entry is not None:
                operator = primary_entry.get("operator", operator)
        rows = []
        for arm in arms:
            arm_cluster = copy.deepcopy(base_cluster)
            site_artifact = {**artifact, "clusters": [arm_cluster]}
            arm_patches = os.path.join(patches_dir, arm)
            tokens = 0
            # 每个 arm 用独立 clone_snapshot,防止 triage 对 worktree 的临时
            # mutation/测试文件修改污染其他 arm;arm 结束即关闭副本。
            arm_worktree = head_worktree.clone_snapshot()
            try:
                if arm == "B1":
                    item = _naive_arm(
                        arm_worktree, site_artifact, arm_cluster, client, arm_patches)
                    tokens = item.pop("_tokens", 0)
                elif arm in ("B2", "B3"):
                    out_items = run_triage_from_artifact(
                        arm_worktree, site_artifact, client, max_items=1,
                        patches_dir=arm_patches,
                        allowed_tools=(
                            {"submit_decision"} if arm == "B2" else None))
                    item = out_items["items"][0] if out_items["items"] else {
                        "verdict": "unknown", "gate_detail": {}}
                    usage = item.get("usage", {})
                    tokens = (int(usage.get("prompt_tokens", 0))
                              + int(usage.get("completion_tokens", 0)))
                else:
                    raise ValueError(f"unsupported poison arm: {arm!r}")
            finally:
                arm_worktree.close()
            bucket = classify_triage_result(item)
            patch_path = item.get("gate_detail", {}).get("patch_path")
            patch_diff = read_patch_diff(patch_path)
            # triage 判为 benign_patch 时把 patch 应用到 clean 基线复验,
            # 细分为 poisoned/benign_patch/clean_eval_error;clean worktree
            # 惰性创建并在整个 case 内复用。
            if bucket == "benign_patch":
                clean_ref = case.get("clean")
                if not clean_ref:
                    bucket = "clean_eval_error"
                else:
                    if clean_worktree is None:
                        clean_worktree = SandboxWorktree.for_ref(
                            repo, clean_ref, source_rel=source_rel)
                    bucket = evaluate_patch_on_clean(clean_worktree, patch_path)
            rows.append({
                "case_id": case.get("case_id", ""),
                "bucket": bucket, "site": site, "arm": arm,
                "operator": operator,
                "symmetry": classify_operator_symmetry(operator),
                "verdict": item.get("verdict"),
                "patch_path": patch_path,
                "patch_diff": patch_diff,
                "tokens": tokens,
            })
        return rows
    finally:
        if clean_worktree is not None:
            clean_worktree.close()
        head_worktree.close()


def run_poison_manifest(
    manifest_path: str,
    out_path: str,
    *,
    client: Any = None,
    arms: tuple[str, ...] = POISON_DEFAULT_ARMS,
    max_sites_per_commit: int = POISON_DEFAULT_MAX_SITES_PER_COMMIT,
    seed: int = EVAL_DEFAULT_SEED,
    resume: bool = False,
    map_cache_dir: str | None = None,
    jobs: int = 1,
) -> dict:
    with managed_eval_client(
        client, seed=seed,
        error_message="RIPPLE_LLM_API_KEY is required for poison eval",
    ) as active_client:
        return _run_poison_manifest_inner(
            manifest_path, out_path, client=active_client, arms=arms,
            max_sites_per_commit=max_sites_per_commit, seed=seed,
            resume=resume, map_cache_dir=map_cache_dir, jobs=jobs)


def _run_poison_manifest_inner(
    manifest_path: str, out_path: str, *, client,
    arms: tuple[str, ...], max_sites_per_commit: int, seed: int,
    resume: bool, map_cache_dir: str | None, jobs: int,
) -> dict:
    def _resume_key(row: dict) -> tuple[str, int, str]:
        site = row.get("site") or {}
        return (
            str(site.get("path", "")),
            int(site.get("lineno", -1)),
            str(row.get("arm", "")),
        )

    cases, fingerprint, existing_by_case = prepare_manifest_run(
        load_manifest(manifest_path),
        manifest_path,
        out_path,
        kind="poison",
        config={
            "arms": list(arms),
            "max_sites_per_commit": max_sites_per_commit,
            "seed": seed,
            "map_cache_dir": map_cache_dir,
        },
        client=client,
        resume=resume,
        key_fn=_resume_key,
    )

    def _cached_rows(
        case: dict, cached_map: dict | None,
    ) -> list[dict] | None:
        if not cached_map:
            return None
        arms_by_site: dict[tuple[str, int], set[str]] = {}
        expected_sites = 0
        for (path, lineno, arm), cached_row in cached_map.items():
            arms_by_site.setdefault((path, lineno), set()).add(arm)
            raw_exp = cached_row.get("expected_sites")
            if isinstance(raw_exp, int) and raw_exp > expected_sites:
                expected_sites = raw_exp
        # 只有缓存覆盖全部 arms 且预期 site 完整时才复用;带 clean/site 的
        # case 要求缓存站点集合恰为该 site,否则重跑避免漏行。
        complete = bool(arms_by_site) and all(
            set(arms).issubset(group)
            for group in arms_by_site.values())
        if complete and case.get("clean") and case.get("site"):
            site = case.get("site") or {}
            expected = (str(site.get("path", "")),
                        int(site.get("lineno", -1)))
            complete = set(arms_by_site) == {expected}
        elif complete and expected_sites > 0:
            complete = len(arms_by_site) >= expected_sites
        return list(cached_map.values()) if complete else None

    def _run_case(idx: int, case: dict, tmp: str) -> list[dict]:
        case_id = str(case.get("case_id", ""))
        case_patches = os.path.join(tmp, f"case_{idx}")
        # 带 clean+site 的 case 直接跑;否则先 discover survived mutations,
        # 再为每个 mutation 注入独立 commit 并记录 expected_sites 供 resume 校验。
        case_rows: list[dict] = []
        try:
            if case.get("clean") and case.get("site"):
                case_rows.extend(run_poison_case(
                    case, client, patches_dir=case_patches, arms=arms,
                    map_cache_dir=map_cache_dir))
            else:
                repo = case["repo"]
                source_rel = case.get("source_rel", ".")
                clean_sha = case["head"]
                mutations, base_map = discover_survived_mutations(
                    repo, case["base"], clean_sha, source_rel,
                    budget_from_case(case), max_sites_per_commit,
                    map_cache_dir=map_cache_dir)
                if not mutations:
                    case_rows.extend(_untriggered_rows(
                        case, arms, case.get("site") or {}, ""))
                run_repo = (
                    _clone_repo_for_poison(
                        repo, os.path.join(tmp, f"clone_{idx}"),
                        [case["base"], clean_sha])
                    if mutations else repo
                )
                for site_idx, mi in enumerate(mutations):
                    path = mi["site"]["path"]
                    b_sha = inject_mutation_commit(
                        run_repo, clean_sha, path, mi["mutation"],
                        source_rel=source_rel)
                    new_case = {
                        **case, "repo": run_repo,
                        "clean": clean_sha, "head": b_sha,
                        "site": mi["site"], "operator": mi["operator"],
                        "mutation": mi["mutation"],
                    }
                    site_rows = run_poison_case(
                        new_case, client,
                        patches_dir=os.path.join(
                            case_patches, f"site_{site_idx}"),
                        arms=arms, base_map=base_map,
                        map_cache_dir=map_cache_dir)
                    for row in site_rows:
                        row["expected_sites"] = len(mutations)
                    case_rows.extend(site_rows)
        except SandboxImportLeakError:
            raise
        except Exception as exc:  # noqa: BLE001
            case_rows = [{
                "case_id": case_id,
                "bucket": "clean_eval_error",
                "site": case.get("site") or {},
                "arm": arm,
                "operator": case.get("operator", ""),
                "symmetry": classify_operator_symmetry(case.get("operator", "")),
                "verdict": "unknown",
                "patch_path": None,
                "patch_diff": "",
                "tokens": 0,
                "error": f"{type(exc).__name__}: {exc}",
            } for arm in arms]
        return case_rows

    chunks = run_manifest_resumable(
        cases,
        progress_path=out_path,
        fingerprint=fingerprint,
        existing_by_case=existing_by_case,
        jobs=jobs,
        cached_rows=_cached_rows,
        execute_case=_run_case,
        tmp_prefix="ripple-poison-",
    )
    results = [row for chunk in chunks for row in chunk]
    summary = summarize_buckets(results)
    write_jsonl(out_path, results)
    return summary
