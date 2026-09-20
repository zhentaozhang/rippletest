from pydantic import BaseModel, ConfigDict, Field

from rippletest.defaults import (
    PROBE_DEFAULT_CONFIRM_KILLS,
    PROBE_DEFAULT_MAX_MUTANTS,
    PROBE_DEFAULT_MAX_TESTS_PER_MUTANT,
    PROBE_DEFAULT_OPERATOR_TIER,
    PROBE_DEFAULT_PER_MUTANT_TIMEOUT,
    PROBE_DEFAULT_TIME_BUDGET,
    PROBE_DEFAULT_WORKERS,
)


# 探针预算不可变模型:字段约束 mutant 数、超时、总时长与并发度;
# extra="allow" 接受扩展字段,frozen=True 防止运行中被修改。
class ProbeBudgetConfig(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)

    max_mutants: int = Field(PROBE_DEFAULT_MAX_MUTANTS, ge=0)
    max_tests_per_mutant: int = Field(PROBE_DEFAULT_MAX_TESTS_PER_MUTANT, ge=1)
    per_mutant_timeout: float = Field(PROBE_DEFAULT_PER_MUTANT_TIMEOUT, gt=0.0)
    time_budget: float = Field(PROBE_DEFAULT_TIME_BUDGET, ge=0.0)
    confirm_kills: bool = PROBE_DEFAULT_CONFIRM_KILLS
    workers: int = Field(PROBE_DEFAULT_WORKERS, ge=1)


class ProbeBudget(ProbeBudgetConfig):
    operator_tier: str = PROBE_DEFAULT_OPERATOR_TIER
