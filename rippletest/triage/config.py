from pydantic import BaseModel, ConfigDict, Field

from rippletest.defaults import (
    TRIAGE_DEFAULT_GATE_REVIEW_TIMEOUT_SEC,
    TRIAGE_DEFAULT_GATE_TIMEOUT_SEC,
    TRIAGE_DEFAULT_GATE_TOTAL_TIMEOUT_SEC,
    TRIAGE_DEFAULT_MAX_GATE_REPAIRS,
    TRIAGE_DEFAULT_MAX_ITEMS,
    TRIAGE_DEFAULT_MAX_PROBES,
    TRIAGE_DEFAULT_MAX_STEPS,
    TRIAGE_DEFAULT_MAX_TOKENS,
    TRIAGE_DEFAULT_PATCHES_DIR,
    TRIAGE_DEFAULT_PROBE_TIMEOUT_SEC,
    TRIAGE_DEFAULT_WORKERS,
)

__all__ = [
    "DEFAULT_TRIAGE_CONFIG",
    "TriageConfig",
]


# triage 运行配置不可变模型:用例数、步骤、探针、token、超时和 worker
# 数量均有下界约束;extra="allow" 接受扩展字段并保持对象不可变。
class TriageConfig(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)

    max_items: int = Field(TRIAGE_DEFAULT_MAX_ITEMS, ge=1)
    max_steps: int = Field(TRIAGE_DEFAULT_MAX_STEPS, ge=1)
    max_gate_repairs: int = Field(TRIAGE_DEFAULT_MAX_GATE_REPAIRS, ge=0)
    max_probes: int = Field(TRIAGE_DEFAULT_MAX_PROBES, ge=0)
    max_tokens: int = Field(TRIAGE_DEFAULT_MAX_TOKENS, gt=0)
    patches_dir: str = TRIAGE_DEFAULT_PATCHES_DIR
    triage_workers: int = Field(TRIAGE_DEFAULT_WORKERS, ge=1)
    probe_timeout_sec: float = Field(TRIAGE_DEFAULT_PROBE_TIMEOUT_SEC, gt=0.0)
    gate_timeout_sec: float = Field(TRIAGE_DEFAULT_GATE_TIMEOUT_SEC, gt=0.0)
    gate_total_timeout_sec: float = Field(
        TRIAGE_DEFAULT_GATE_TOTAL_TIMEOUT_SEC, gt=0.0)
    gate_review_timeout_sec: float = Field(
        TRIAGE_DEFAULT_GATE_REVIEW_TIMEOUT_SEC, gt=0.0)


DEFAULT_TRIAGE_CONFIG = TriageConfig()
