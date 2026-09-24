from collections.abc import Mapping
from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field

from rippletest.probe.budget import ProbeBudgetConfig

MutantStatus = Literal[
    "killed", "survived", "inconclusive_test_cap",
    "inconclusive_timeout", "inconclusive_error", "skipped_budget",
]
MUTANT_STATUSES = get_args(MutantStatus)
GapKind = Literal[
    "survived", "unexecuted_branch_in_tested_func", "unexecuted_function"]


class ProbeSummary(BaseModel):
    model_config = ConfigDict(extra="allow")

    total_candidates: int = 0
    invalid_syntax_dropped: int = 0
    evaluated_mutants: int = 0
    killed: int = 0
    survived: int = 0
    inconclusive_test_cap: int = 0
    inconclusive_timeout: int = 0
    inconclusive_error: int = 0
    skipped_budget: int = 0
    evaluated_fraction: float = 0.0
    conditional_kill_rate: float = 0.0
    strict_kill_rate: float = 0.0
    inconclusive_rate: float = 0.0
    head_run_sec: float = 0.0
    probe_only_sec: float = 0.0


def empty_probe_summary() -> dict:
    return ProbeSummary().model_dump(mode="json")


# 优先取显式 span;缺失时退化为 lineno 单行,统一返回 (start, end)
# 供记账、调度与报告使用。
def cluster_span(cluster: Mapping[str, Any]) -> tuple[int, int]:
    span = cluster.get("span")
    if isinstance(span, (list, tuple)) and len(span) >= 2:
        return int(span[0]), int(span[1])
    lineno = int(cluster.get("lineno", 1))
    return lineno, lineno


# 先按 primary_mutant_id 精确匹配;缺失且 fallback_to_first=True 时取首条
# evaluation;fallback_to_first=False 供只接受显式 primary 的路径使用。
def primary_evaluation(
    cluster: Mapping[str, Any],
    *,
    fallback_to_first: bool = True,
) -> dict[str, Any] | None:
    evaluations = cluster.get("evaluations") or []
    if not isinstance(evaluations, list):
        return None
    primary_id = cluster.get("primary_mutant_id")
    for entry in evaluations:
        if isinstance(entry, dict) and entry.get("mutant_id") == primary_id:
            return entry
    if fallback_to_first and evaluations and isinstance(evaluations[0], dict):
        return evaluations[0]
    return None


class ProbeGateMutant(BaseModel):
    model_config = ConfigDict(extra="allow")

    mutant_id: str
    operator: str = ""
    priority: int = 0
    byte_start: int = 0
    byte_end: int = 0
    orig_b64: str = ""
    mut_b64: str = ""
    orig_preview: str = ""
    mut_preview: str = ""


class ProbeStatement(BaseModel):
    model_config = ConfigDict(extra="allow")

    path: str
    qualname: str = ""
    span: list[int]
    diff_lines: list[int] = Field(default_factory=list)


class ProbeBranch(ProbeStatement):
    covering_tests: list[str] = Field(default_factory=list)
    gate_mutants: list[ProbeGateMutant] = Field(default_factory=list)


class ProbeUnprobedChange(BaseModel):
    model_config = ConfigDict(extra="allow")

    path: str
    lines: list[int] = Field(default_factory=list)
    reason: str = ""


class ProbeEvaluation(BaseModel):
    model_config = ConfigDict(extra="allow")

    mutant_id: str
    operator: str = ""
    priority: int = 0
    byte_start: int
    byte_end: int
    orig_b64: str = ""
    mut_b64: str = ""
    orig_preview: str = ""
    mut_preview: str = ""
    status: MutantStatus
    returncode: int | None = None
    tests_run: int = 0
    tests_total: int = 0
    killed_by: str | None = None
    elapsed_sec: float = 0.0


class ProbeCluster(BaseModel):
    model_config = ConfigDict(extra="allow")

    cluster_id: str
    gap_kind: GapKind = "survived"
    path: str
    qualname: str = ""
    lineno: int
    span: list[int]
    covering_tests: list[str] = Field(default_factory=list)
    primary_mutant_id: str = ""
    evaluations: list[ProbeEvaluation] = Field(default_factory=list)


# probe artifact 主模型:extra='allow' 保留扩展字段;版本/base/head/budget/
# summary 为必填,校验和与文件哈希用来检测工作树或依赖文件变化。
class ProbeArtifact(BaseModel):
    model_config = ConfigDict(extra="allow")

    schema_version: int
    base_ref: str
    head_sha: str
    dirty: bool
    source_rel: str
    operator_tier: str
    git_log_summary: str = ""
    file_sha256: dict[str, str] = Field(default_factory=dict)
    dirty_sha256: str = ""
    checksum: str = ""
    budget: ProbeBudgetConfig
    summary: ProbeSummary
    unexecuted_branch_in_tested_func: list[ProbeBranch] = Field(
        default_factory=list)
    unexecuted_function: list[ProbeStatement] = Field(default_factory=list)
    unprobed_changes: list[ProbeUnprobedChange] = Field(default_factory=list)
    durations: dict[str, float] = Field(default_factory=dict)
    clusters: list[ProbeCluster] = Field(default_factory=list)
