import ast
import os

from rippletest.core import provenance
from rippletest.probe.artifacts import (
    PROBE_SCHEMA_VERSION,
    StaleProbeArtifactError,
    hash_files,
    load_probe_artifact,
    save_probe_artifact,
)
from rippletest.probe.budget import ProbeBudget
from rippletest.probe.candidates import (
    SourceCandidateCache,
    line_spans_by_path,
)
from rippletest.probe.cluster import (
    MutantEvaluation,
    MutantStatus,
    build_clusters,
    operator_payload,
    summarize_evaluations,
)
from rippletest.probe.coverage_bridge import (
    HeadCoverageBridgeResult,
    ScopedStatement,
)
from rippletest.probe.mutation import evaluate_mutants
from rippletest.probe.operators import MutantCandidate
from rippletest.runtime.sandbox import SandboxWorktree, run_process

__all__ = [
    "MutantStatus",
    "StaleProbeArtifactError",
    "build_probe_artifact",
    "load_probe_artifact",
    "save_probe_artifact",
]


def _git_out(args: list[str], cwd: str) -> str | None:
    proc = run_process(["git", *args], cwd=cwd, timeout=30)
    return proc.stdout.strip() if proc.returncode == 0 else None


def _git_log_summary(root: str, base_ref: str, limit: int = 4000) -> str:
    summary = _git_out(
        ["log", "--format=%h %s%n%b", f"{base_ref}..HEAD"], root) or ""
    return summary[:limit]


# 哈希 artifact 依赖的关键文件:被评估/未探测/语句覆盖的源码、cosmetic 文件、
# 测试文件及其各级父目录 conftest.py,供 freshness 校验发现后续改动。
def _hash_relevant_files(
    sandbox: SandboxWorktree,
    bridge: HeadCoverageBridgeResult,
    evaluations: list[MutantEvaluation],
) -> dict[str, str]:
    paths: set[str] = {evaluation.path for evaluation in evaluations}
    for stmt in (
        bridge.executed
        + bridge.unexecuted_branch_in_tested_func
        + bridge.unexecuted_function
    ):
        paths.add(stmt.path)
    paths.update(u.path for u in bridge.unprobed_changes)
    paths.update(bridge.cosmetic_files)
    test_files = {nodeid.split("::", 1)[0] for nodeid in bridge.durations}
    paths.update(test_files)
    for test_file in test_files:
        parts = test_file.replace("\\", "/").split("/")[:-1]
        for i in range(len(parts) + 1):
            cand = "/".join([*parts[:i], "conftest.py"])
            if os.path.isfile(os.path.join(sandbox.worktree_root, *cand.split("/"))):
                paths.add(cand)
    return hash_files(sandbox.worktree_root, paths)


# 该语句没有 operator mutant 时的兜底:把整条语句替换为 pass;
# 先尝试语句自身行区间,若破坏语法(如多行复合语句 header)则回退到整个
# 复合语句块;替换前后 compile 验证,无效则返回 None。
def _fallback_pass_mutant(
    raw: bytes,
    stmt: ScopedStatement,
    counter: list[int],
    operator_name: str,
    prefix: str,
) -> dict | None:
    if not raw:
        return None
    lines = raw.splitlines(keepends=True)
    if not (1 <= stmt.span_start <= len(lines)):
        return None
    start_idx = stmt.span_start - 1
    end_idx = min(len(lines), max(stmt.span_end, stmt.span_start))
    byte_start = sum(len(lines[i]) for i in range(start_idx))
    byte_end = sum(len(lines[i]) for i in range(end_idx))
    if byte_end <= byte_start:
        return None
    first_line = lines[start_idx]
    stripped = first_line.lstrip(b" \t")
    if not stripped or stripped.startswith(b"#"):
        return None
    indent = first_line[: len(first_line) - len(stripped)]
    replacement = indent + b"pass\n"
    if replacement.rstrip(b"\r\n") == raw[byte_start:byte_end].rstrip(b"\r\n"):
        return None
    mutated = raw[:byte_start] + replacement + raw[byte_end:]
    try:
        compile(mutated, stmt.path, "exec")
    except SyntaxError:
        block = _compound_block_span(raw, stmt.span_start)
        if block is None:
            return None
        block_start, block_end = block
        block_byte_start = sum(len(lines[i]) for i in range(block_start - 1))
        block_byte_end = sum(len(lines[i]) for i in range(block_end))
        replacement = indent + b"pass\n"
        mutated = (
            raw[:block_byte_start] + replacement + raw[block_byte_end:]
        )
        byte_start, byte_end = block_byte_start, block_byte_end
        try:
            compile(mutated, stmt.path, "exec")
        except SyntaxError:
            return None
    counter[0] += 1
    cand = MutantCandidate(
        operator=operator_name,
        priority=5,
        byte_start=byte_start,
        byte_end=byte_end,
        orig_bytes=raw[byte_start:byte_end],
        mut_bytes=replacement,
        lineno=stmt.span_start,
    )
    return operator_payload(f"{prefix}_{counter[0]:03d}", cand, raw)


_COMPOUND_NODES = (
    ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith,
    ast.Try, ast.Match,
)


def _compound_block_span(
    raw: bytes, header_start: int,
) -> tuple[int, int] | None:
    """Return the 1-based inclusive line span of a compound statement."""
    try:
        tree = ast.parse(raw)
    except (SyntaxError, ValueError):
        return None
    for node in ast.walk(tree):
        if not isinstance(node, _COMPOUND_NODES):
            continue
        if node.lineno != header_start or node.end_lineno is None:
            continue
        if node.end_lineno < node.lineno:
            continue
        return node.lineno, node.end_lineno
    return None


# 优先用 operators 为未执行语句生成候选并编码为 gate_mutants;
# 候选为空时用 pass 兜底,确保每个未覆盖分支至少有可验证入口。
def _gate_mutants_for_stmt(
    sandbox: SandboxWorktree,
    stmt: ScopedStatement,
    counter: list[int],
    cache: SourceCandidateCache,
    spans_by_path: dict[str, list[tuple[int, int]]] | None = None,
    *,
    tier: str = "core",
) -> list[dict]:
    raw = cache.raw(stmt.path)
    cands = cache.candidates_for_span(
        stmt.path, tier=tier,
        span=(stmt.span_start, stmt.span_end),
        line_spans=(spans_by_path or {}).get(stmt.path),
    )
    out = []
    for cand in cands:
        counter[0] += 1
        out.append(operator_payload(f"ub_{counter[0]:03d}", cand, raw))
    if not out:
        fallback = _fallback_pass_mutant(
            raw, stmt, counter, "stmt_to_pass", "ub")
        if fallback is not None:
            out.append(fallback)
    return out


def _serialize_unexecuted_branches(
    sandbox: SandboxWorktree,
    branches: list[ScopedStatement],
    *,
    tier: str = "core",
) -> list[dict]:
    counter = [0]
    cache = SourceCandidateCache(sandbox.worktree_root)
    spans_by_path = line_spans_by_path(branches)
    return [{
        "path": stmt.path,
        "qualname": stmt.qualname,
        "span": [stmt.span_start, stmt.span_end],
        "diff_lines": list(stmt.diff_lines),
        "covering_tests": list(stmt.covering_tests),
        "gate_mutants": _gate_mutants_for_stmt(
            sandbox, stmt, counter, cache, spans_by_path, tier=tier),
    } for stmt in branches]


# 未覆盖函数只放一个 body_to_pass 兜底变体,不做 operator 全量生成,
# 控制 artifact 体积与后续验证成本。
def _serialize_unexecuted_functions(
    sandbox: SandboxWorktree,
    functions: list[ScopedStatement],
) -> list[dict]:
    counter = [0]
    raw_cache = SourceCandidateCache(sandbox.worktree_root)
    out = []
    for stmt in functions:
        fallback = _fallback_pass_mutant(
            raw_cache.raw(stmt.path), stmt, counter, "body_to_pass", "uf")
        out.append({
            "path": stmt.path,
            "qualname": stmt.qualname,
            "span": [stmt.span_start, stmt.span_end],
            "diff_lines": list(stmt.diff_lines),
            "gate_mutants": [fallback] if fallback is not None else [],
        })
    return out


def build_probe_artifact(
    sandbox: SandboxWorktree,
    ref: str,
    bridge: HeadCoverageBridgeResult,
    *,
    budget: ProbeBudget | None = None,
    source_rel: str | None = None,
) -> dict:
    budget = budget or ProbeBudget()
    source_rel = source_rel if source_rel is not None else sandbox.source_rel
    run = evaluate_mutants(sandbox, bridge, budget)
    evaluations = list(run.evaluations)
    summary = summarize_evaluations(
        evaluations,
        total_candidates=len(evaluations) + run.invalid_syntax_dropped,
        invalid_syntax_dropped=run.invalid_syntax_dropped,
        head_run_sec=bridge.head_run_sec,
        probe_only_sec=run.probe_only_sec,
    )
    worktree_root = sandbox.worktree_root
    base_ref = provenance.resolve_commit(worktree_root, ref) or ref
    dirty, dirty_sha256 = provenance.git_dirty_state(worktree_root)
    # base_ref 解析为精确 commit,同时写入 head/dirty 指纹与相关文件哈希;
    # 未执行分支/函数的 gate_mutants 与已评估 mutant 的 clusters 一起落盘,
    # 最后统一加 checksum 供加载与缓存校验。
    payload = {
        "schema_version": PROBE_SCHEMA_VERSION,
        "base_ref": base_ref,
        "head_sha": provenance.git_head_sha(worktree_root) or "",
        "dirty": dirty,
        "dirty_sha256": dirty_sha256,
        "source_rel": source_rel,
        "operator_tier": budget.operator_tier,
        "git_log_summary": _git_log_summary(worktree_root, base_ref),
        "file_sha256": _hash_relevant_files(sandbox, bridge, evaluations),
        "budget": budget.model_dump(exclude={"operator_tier"}),
        "summary": summary,
        "unexecuted_branch_in_tested_func":
            _serialize_unexecuted_branches(
                sandbox, bridge.unexecuted_branch_in_tested_func,
                tier=budget.operator_tier),
        "unexecuted_function": _serialize_unexecuted_functions(
            sandbox, bridge.unexecuted_function),
        "unprobed_changes": [
            {"path": u.path, "lines": list(u.lines), "reason": u.reason}
            for u in bridge.unprobed_changes
        ],
        "durations": dict(sorted(bridge.durations.items())),
        "clusters": build_clusters(evaluations),
    }
    return provenance.with_checksum(payload)
