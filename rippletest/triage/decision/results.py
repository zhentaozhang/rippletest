from dataclasses import dataclass, field


# 决策验证标记:三个 verified 字段分别表示执行、变异敏感性和引文已验证,
# 默认仍要求人工审核。
@dataclass(frozen=True)
class VerificationBadge:
    execution_verified: bool
    mutation_sensitive: bool
    citation_verified: bool
    human_review_required: bool = True


# gate 执行结果:passed/errors 与首个失败步骤;siblings 计数仅用于披露,
# patch_path 和 counterexample 供 triage 结果与报告展示。
@dataclass
class GateResult:
    passed: bool
    failed_step: int | None
    errors: list[str]
    verification: VerificationBadge
    siblings_killed: int = 0
    siblings_total: int = 0
    cluster_operator_results: list[dict] = field(default_factory=list)
    patch_path: str | None = None
    counterexample: dict | None = None


