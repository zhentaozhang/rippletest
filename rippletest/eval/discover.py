import os

from rippletest.core import astmap, resolve, semantic
from rippletest.defaults import EVAL_DEFAULT_MAX_COMMITS, EVAL_DEFAULT_SCAN_LIMIT
from rippletest.probe.accounting import classify_file_role
from rippletest.probe.operators import generate_mutants_detailed
from rippletest.runtime.sandbox import run_process


# 用 git diff --unified=0 取单个提交的新侧变更行;比较失败返回空映射
# 表示该提交无可评估变更。
def _new_side_lines(parent: str, commit: str, repo: str) -> dict[str, set[int]]:
    proc = run_process(
        ["git", "-C", repo, "diff", "--unified=0", "--no-color",
         "--no-renames", parent, commit],
        timeout=60)
    if proc.returncode != 0:
        return {}
    from rippletest.core.diff import new_side_lines_from_diff
    return new_side_lines_from_diff(proc.stdout)


# 统计单个提交中实际可变异候选数:只计 source 文件,已有旧源码时要求
# 语义确有变化,把变更行映射到语句 span 后用同 tier/span 生成 mutant,
# 只统计 lineno 落在受影响语句行内的候选。
def _commit_candidate_count(
    repo: str, parent: str, commit: str, changed: dict[str, set[int]],
    source_rel: str, operator_tier: str,
) -> int:
    total = 0
    for path, lines in changed.items():
        if classify_file_role(path, source_rel, set()) != "source":
            continue
        new_src = resolve.git_show(commit, path, repo)
        if new_src is None:
            continue
        old_src = resolve.git_show(parent, path, repo)
        if old_src is not None and not semantic.is_semantic_change(
                old_src, new_src):
            continue
        try:
            spans = astmap.body_stmt_spans(new_src)
        except (SyntaxError, ValueError):
            continue
        cand_lines: set[int] = set()
        cand_spans: list[tuple[int, int]] = []
        for start, end, _ in spans.values():
            span_lines = set(range(start, end + 1))
            if lines & span_lines:
                cand_lines |= span_lines
                cand_spans.append((start, end))
        if not cand_lines:
            continue
        gen = generate_mutants_detailed(
            new_src.encode("utf-8"), tier=operator_tier, filename=path,
            line_spans=cand_spans)
        total += sum(
            1 for cand in gen.candidates if cand.lineno in cand_lines)
    return total


# 从 git rev-list 取最近 scan_limit 个单父提交,跳过无 source 变更或
# 静态候选数为 0 的提交,按 max_commits 截断并生成 manifest 可用的 case。
def discover_commits(
    repo: str,
    *,
    source_rel: str = ".",
    rev_range: str = "HEAD",
    max_commits: int = EVAL_DEFAULT_MAX_COMMITS,
    scan_limit: int = EVAL_DEFAULT_SCAN_LIMIT,
    operator_tier: str = "core",
) -> list[dict]:
    repo = os.path.abspath(repo)
    proc = run_process(
        ["git", "-C", repo, "rev-list", "--no-merges", "--parents",
         "-n", str(scan_limit), rev_range],
        timeout=60)
    if proc.returncode != 0:
        raise ValueError(f"git rev-list failed: {proc.stderr.strip()}")
    if max_commits <= 0:
        return []
    rows: list[dict] = []
    repo_name = os.path.basename(repo.rstrip(os.sep)) or "repo"
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        commit, parent = parts
        changed = _new_side_lines(parent, commit, repo)
        if not changed:
            continue
        count = _commit_candidate_count(
            repo, parent, commit, changed, source_rel, operator_tier)
        if count < 1:
            continue
        rows.append({
            "id": f"{repo_name}-{commit[:8]}",
            "repo": repo,
            "source_rel": source_rel,
            "base": parent,
            "head": commit,
            "operator_tier": operator_tier,
            "static_candidates": count,
        })
        if len(rows) >= max(0, max_commits):
            break
    return rows
