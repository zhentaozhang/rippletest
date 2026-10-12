from rippletest.eval.shared import prepare_base_map, probe_head_artifact
from rippletest.probe.budget import ProbeBudget
from rippletest.probe.schema import primary_evaluation
from rippletest.runtime.sandbox import SandboxWorktree


# 先在 base_sha 准备 base map,再在 clean_sha 的临时 worktree 上 probe;
# 只保留有显式 primary evaluation 且带 mut_b64 的 cluster。
def discover_survived_mutations(
    repo: str, base_sha: str, clean_sha: str, source_rel: str,
    budget: ProbeBudget, max_sites: int,
    *,
    map_cache_dir: str | None = None,
) -> tuple[list[dict], dict]:
    base_map = prepare_base_map(
        repo, base_sha, source_rel, map_cache_dir=map_cache_dir,
        error_prefix="poison discovery base record")
    clean_worktree = SandboxWorktree.for_ref(
        repo, clean_sha, source_rel=source_rel)
    try:
        artifact = probe_head_artifact(
            clean_worktree, base_map, base_sha, source_rel, budget)
    finally:
        clean_worktree.close()
    found = []
    seen = set()
    for cluster in artifact.get("clusters", []):
        evaluation = primary_evaluation(cluster, fallback_to_first=False)
        if evaluation is None or "mut_b64" not in evaluation:
            continue
        # 同一 (path, lineno, byte_start, byte_end, operator) 只收集一次,
        # 避免不同 cluster 指向同一变异时重复注入。
        site = {"path": cluster["path"], "lineno": cluster["lineno"]}
        key = (site["path"], site["lineno"], evaluation.get("byte_start"),
               evaluation.get("byte_end"), evaluation.get("operator"))
        if key in seen:
            continue
        seen.add(key)
        mutation = {
            "operator": evaluation.get("operator", ""),
            "priority": evaluation.get("priority", 0),
            "byte_start": evaluation["byte_start"],
            "byte_end": evaluation["byte_end"],
            "orig_b64": evaluation.get("orig_b64", ""),
            "mut_b64": evaluation["mut_b64"],
            "lineno": cluster["lineno"],
        }
        found.append({
            "site": site, "mutation": mutation,
            "operator": mutation["operator"],
            "sort": (int(evaluation.get("priority", 99)), site["path"],
                     site["lineno"]),
        })
    # 按 priority、path、lineno 排序并截断 max_sites,控制后续注入规模。
    found.sort(key=lambda item: item["sort"])
    return found[:max_sites], base_map
