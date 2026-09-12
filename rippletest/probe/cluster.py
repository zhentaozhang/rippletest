import base64
from dataclasses import dataclass

from rippletest.probe.operators import MutantCandidate, apply_mutant
from rippletest.probe.schema import (
    MUTANT_STATUSES,
    MutantStatus,
    ProbeCluster,
    ProbeEvaluation,
    ProbeGateMutant,
    ProbeSummary,
)


@dataclass(frozen=True)
class MutantEvaluation:
    mutant_id: str
    operator: str
    priority: int
    path: str
    qualname: str
    lineno: int
    span_start: int
    span_end: int
    byte_start: int
    byte_end: int
    orig_bytes: bytes
    mut_bytes: bytes
    orig_preview: str
    mut_preview: str
    covering_tests: tuple[str, ...]
    status: MutantStatus
    returncode: int | None
    tests_run: int
    tests_total: int
    killed_by: str | None
    elapsed_sec: float


# 定位 1-based 行,返回不含换行的行 bytes 与该行起始字节偏移;
# 行号越界或源码为空时返回 (None, 0)。
def _line_slice(source: bytes, lineno: int) -> tuple[bytes | None, int]:
    if lineno < 1 or not source:
        return None, 0
    start = 0
    for _ in range(lineno - 1):
        newline = source.find(b"\n", start)
        if newline < 0:
            return None, 0
        start = newline + 1
    end = source.find(b"\n", start)
    if end < 0:
        end = len(source)
    line = source[start:end]
    if line.endswith(b"\r"):
        line = line[:-1]
    return line, start


def preview_line(source: bytes, lineno: int, limit: int = 160) -> str:
    line, _ = _line_slice(source, lineno)
    text = line.decode("utf-8", errors="replace").strip() if line is not None else ""
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


# 优先在单行切片上直接拼接 mutant 生成预览,避免 apply_mutant 处理整份源码;
# 若字节区间跨行或超出该行范围,再回退到 apply_mutant 后取对应行。
def _mutated_preview(source: bytes, candidate: MutantCandidate) -> str:
    line, line_start = _line_slice(source, candidate.lineno)
    if line is not None:
        rel_start = candidate.byte_start - line_start
        rel_end = candidate.byte_end - line_start
        if 0 <= rel_start <= rel_end <= len(line):
            mutated = (
                line[:rel_start] + candidate.mut_bytes + line[rel_end:]
            )
            text = mutated.decode("utf-8", errors="replace").strip()
            if len(text) > 160:
                text = text[:159] + "…"
            return text
    return preview_line(
        apply_mutant(source, candidate), candidate.lineno)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def operator_payload(
    mutant_id: str,
    candidate: MutantCandidate,
    source: bytes,
) -> dict:
    return ProbeGateMutant(
        mutant_id=mutant_id,
        operator=candidate.operator,
        priority=candidate.priority,
        byte_start=candidate.byte_start,
        byte_end=candidate.byte_end,
        orig_b64=_b64(candidate.orig_bytes),
        mut_b64=_b64(candidate.mut_bytes),
        orig_preview=preview_line(source, candidate.lineno),
        mut_preview=_mutated_preview(source, candidate),
    ).model_dump(mode="json")


def evaluation_payload(evaluation: MutantEvaluation) -> dict:
    return ProbeEvaluation(
        mutant_id=evaluation.mutant_id,
        operator=evaluation.operator,
        priority=evaluation.priority,
        byte_start=evaluation.byte_start,
        byte_end=evaluation.byte_end,
        orig_b64=_b64(evaluation.orig_bytes),
        mut_b64=_b64(evaluation.mut_bytes),
        orig_preview=evaluation.orig_preview,
        mut_preview=evaluation.mut_preview,
        status=evaluation.status,
        returncode=evaluation.returncode,
        tests_run=evaluation.tests_run,
        tests_total=evaluation.tests_total,
        killed_by=evaluation.killed_by,
        elapsed_sec=round(evaluation.elapsed_sec, 3),
    ).model_dump(mode="json")


def _safe_div(num: float, den: float) -> float:
    return round(num / den, 4) if den else 0.0


def summarize_evaluations(
    evaluations: list[MutantEvaluation],
    *,
    total_candidates: int,
    invalid_syntax_dropped: int,
    head_run_sec: float,
    probe_only_sec: float,
) -> dict:
    counts = dict.fromkeys(MUTANT_STATUSES, 0)
    for evaluation in evaluations:
        counts[evaluation.status] += 1
    # skipped_budget 不计入已评估;conditional_kill_rate 只在 killed+survived
    # 中算(排除 inconclusive),strict_kill_rate 对全部已评估 mutant 计算。
    evaluated = sum(
        count for status, count in counts.items()
        if status != "skipped_budget"
    )
    inconclusive = (
        counts["inconclusive_test_cap"]
        + counts["inconclusive_timeout"]
        + counts["inconclusive_error"]
    )
    return ProbeSummary(
        total_candidates=total_candidates,
        invalid_syntax_dropped=invalid_syntax_dropped,
        evaluated_mutants=evaluated,
        **counts,
        evaluated_fraction=_safe_div(evaluated, total_candidates),
        conditional_kill_rate=_safe_div(
            counts["killed"], counts["killed"] + counts["survived"]),
        strict_kill_rate=_safe_div(counts["killed"], evaluated),
        inconclusive_rate=_safe_div(inconclusive, evaluated),
        head_run_sec=round(head_run_sec, 3),
        probe_only_sec=round(probe_only_sec, 3),
    ).model_dump(mode="json")


def build_clusters(evaluations: list[MutantEvaluation]) -> list[dict]:
    grouped: dict[tuple[str, int, int], list[MutantEvaluation]] = {}
    for evaluation in evaluations:
        grouped.setdefault(
            (evaluation.path, evaluation.span_start, evaluation.span_end),
            [],
        ).append(evaluation)
    # 只输出至少含一个 survived 的语句 span 簇;cluster_id 优先 path:lineno,
    # 同行有多个 span 时追加 span 后缀或序号保证唯一。
    clusters = []
    seen_ids: set[str] = set()
    for (path, span_start, span_end), group in sorted(grouped.items()):
        if not any(evaluation.status == "survived" for evaluation in group):
            continue
        group.sort(
            key=lambda evaluation: (evaluation.priority, evaluation.mutant_id))
        survived = next(
            evaluation for evaluation in group
            if evaluation.status == "survived")
        covering = sorted({
            test for evaluation in group for test in evaluation.covering_tests
        })
        lineno = min(evaluation.lineno for evaluation in group)
        cid = f"{path}:{lineno}"
        if cid in seen_ids:
            cid = f"{path}:{span_start}-{span_end}"
        suffix = 2
        base_cid = cid
        while cid in seen_ids:
            cid = f"{base_cid}#{suffix}"
            suffix += 1
        seen_ids.add(cid)
        clusters.append(ProbeCluster(
            cluster_id=cid,
            gap_kind="survived",
            path=path,
            qualname=group[0].qualname,
            lineno=lineno,
            span=[span_start, span_end],
            covering_tests=covering,
            primary_mutant_id=survived.mutant_id,
            evaluations=[evaluation_payload(evaluation) for evaluation in group],
        ).model_dump(mode="json"))
    return clusters
