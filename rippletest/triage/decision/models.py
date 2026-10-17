import ast
import io
import re
import textwrap
import tokenize
from dataclasses import dataclass
from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field

from rippletest.core import astmap

Verdict = Literal["needs_test", "needs_review",
                  "likely_equivalent", "unknown"]
OracleBasis = Literal[
    "explicit_contract",
    "type_contract",
    "regression_invariant",
    "inferred_convention",
    "conflict_or_undefined",
    "unknown",
    "budget_exhausted",
]
VALID_VERDICTS = frozenset(get_args(Verdict))
VALID_ORACLE_BASES = frozenset(get_args(OracleBasis))
NEEDS_TEST_BASIS_VALUES = frozenset({
    "explicit_contract",
    "type_contract",
    "regression_invariant",
})
TRIAGE_SCHEMA_VERSION = 1
MIN_CONTRACT_QUOTE_CHARS = 8
_TOP_LEVEL_OK = (ast.Import, ast.ImportFrom,
                 ast.FunctionDef, ast.AsyncFunctionDef)


class TriageDecision(BaseModel):
    model_config = ConfigDict(extra="ignore")

    cluster_id: str
    gap_kind: str
    verdict: Verdict
    oracle_basis: OracleBasis
    rationale: str
    contract_quote: str = ""
    citation_verified: bool = False
    test_function_code: str | None = None
    target_test_file: str | None = None
    target_test_class: str | None = None
    reason: str | None = None
    counterexample: dict | None = None
    usage: dict | None = None


class TriageVerification(BaseModel):
    model_config = ConfigDict(extra="allow")

    execution_verified: bool = False
    mutation_sensitive: bool = False
    citation_verified: bool = False
    human_review_required: bool = True


class TriageGateDetail(BaseModel):
    model_config = ConfigDict(extra="allow")

    failed_step: int | None = None
    patch_path: str | None = None
    siblings_killed: int = 0
    siblings_total: int = 0
    cluster_operator_results: list[dict] = Field(default_factory=list)


class TriageUsage(BaseModel):
    model_config = ConfigDict(extra="allow")

    steps: int = 0
    probes: int = 0
    gate_repairs: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0


class TriageItem(BaseModel):
    model_config = ConfigDict(extra="allow")

    cluster_id: str
    gap_kind: str
    verdict: Verdict
    oracle_basis: OracleBasis
    rationale: str
    reason: str | None = None
    verification: TriageVerification
    gate_detail: TriageGateDetail
    counterexample: dict | None = None
    usage: TriageUsage


class TriageSummary(BaseModel):
    model_config = ConfigDict(extra="allow")

    total: int
    verdicts: dict[str, int] = Field(default_factory=dict)
    patches: int = 0


class TriageResult(BaseModel):
    model_config = ConfigDict(extra="allow")

    schema_version: int = TRIAGE_SCHEMA_VERSION
    metadata: dict[str, Any] = Field(default_factory=dict)
    items: list[TriageItem] = Field(default_factory=list)
    summary: TriageSummary


@dataclass(frozen=True)
class ValidationResult:
    decision: TriageDecision
    errors: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.errors


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _citation_window(source: str, lineno: int | None) -> str:
    if not source:
        return ""
    if lineno is None:
        return source
    lines = source.splitlines()
    if lineno > len(lines):
        return source
    start = max(0, lineno - 1 - 5)
    end = min(len(lines), lineno + 5)
    return "\n".join(lines[start:end])


# 校验生成测试代码只包含顶层 import 与 test_* 测试函数，且至少有一个测试函数；
# 普通顶层 self/cls 参数默认拒绝，allow_method 时才允许。
def _validate_test_code(code: str, *, allow_method: bool = False) -> list[str]:
    errors: list[str] = []
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return [f"test_function_code syntax error: {exc}"]
    has_test = False
    for node in tree.body:
        if not isinstance(node, _TOP_LEVEL_OK):
            errors.append(
                "test_function_code top-level nodes must be import or "
                "def/test function")
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("test_"):
                errors.append(
                    f"top-level function {node.name!r} must be named test_*")
                continue
            has_test = True
            posargs = [*node.args.posonlyargs, *node.args.args]
            if not allow_method and posargs and posargs[0].arg in ("self", "cls"):
                errors.append(
                    f"test function {node.name!r} must be a top-level "
                    f"function without self/cls parameter")
    if not has_test:
        errors.append("test_function_code must define at least one test_*")
    return errors


def extract_doc_and_comment_text(source: str) -> str:
    # 独立契约只采信注释和 docstring,不采信实现代码本身。
    parts: list[str] = []
    if not source:
        return ""
    source = textwrap.dedent(source)
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type == tokenize.COMMENT:
                comment = tok.string.lstrip("#").strip()
                if comment:
                    parts.append(comment)
    except (tokenize.TokenError, IndentationError):
        pass
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return "\n".join(parts)
    for node in ast.walk(tree):
        if isinstance(
            node,
            (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef),
        ):
            doc = ast.get_docstring(node)
            if doc:
                parts.append(doc)
    return "\n".join(parts)


def _strip_mutated_lines(
    source: str,
    mutated_snippets: tuple[str, ...] | list[str],
) -> str:
    # 从契约/类型证据文本中剔除 mutant 片段,避免循环论证:
    # agent 可能把突变后的代码行或其行内注释当作“独立契约”引用回来。
    if not source or not mutated_snippets:
        return source
    needles: list[str] = []
    for s in mutated_snippets:
        norm = _normalize_ws(s)
        if norm:
            needles.append(norm)
        for sub in str(s).splitlines():
            sub_norm = _normalize_ws(sub)
            if sub_norm and sub_norm not in needles:
                needles.append(sub_norm)
            if "#" in sub:
                comment = _normalize_ws(sub.split("#", 1)[1])
                if comment and comment not in needles:
                    needles.append(comment)
    if not needles:
        return source
    kept = []
    for line in source.splitlines():
        norm_line = _normalize_ws(line)
        if norm_line and any(n in norm_line for n in needles):
            continue
        kept.append(line)
    return "\n".join(kept)


def _safe_unparse(node: ast.AST | None) -> str | None:
    return astmap.safe_unparse(node)


# 仅从签名、返回注解、装饰器和注解赋值中提取类型契约，不采信函数体实现；
# 最后剔除 mutant 片段，避免引用变异后代码形成循环论证。
def _extract_type_contract_text(
    source: str,
    mutated_snippets: tuple[str, ...] | list[str] = (),
) -> str:
    if not source:
        return ""
    dedented = textwrap.dedent(source)
    try:
        tree = ast.parse(dedented)
    except SyntaxError:
        return ""
    parts: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                rendered = _safe_unparse(dec)
                if rendered:
                    parts.append("@" + rendered)
            args_str = _safe_unparse(node.args) or ""
            ret = _safe_unparse(node.returns)
            sig = astmap.function_signature(node)
            if node.returns is not None or ":" in args_str or "=" in args_str:
                parts.append(sig)
            if ret is not None:
                parts.append(f"-> {ret}")
        elif isinstance(node, ast.AnnAssign):
            rendered = _safe_unparse(node)
            if rendered:
                parts.append(rendered)
    joined = "\n".join(parts)
    return _strip_mutated_lines(joined, mutated_snippets)


def _has_verified_quote_tokens(quote: str) -> bool:
    # 至少两个标识符/数字 token,避免单个标识符偶然出现在源码中就通过
    # 独立契约引用校验。
    tokens = re.findall(r"[A-Za-z0-9_]+", quote)
    return len(tokens) >= 2


def validate_decision_mechanics(
    decision: TriageDecision | dict,
    *,
    target_source: str = "",
    target_line: int | None = None,
    commit_msg: str = "",
    intent_text: str = "",
    has_non_divergent_line_hitting_probe: bool = False,
    has_regression_invariant_probe: bool = False,
    extra_sources: tuple[str, ...] | list[str] = (),
    mutated_snippets: tuple[str, ...] | list[str] = (),
    require_independent_contract: bool = False,
    target_test_class: str | None = None,
) -> ValidationResult:
    # dict 输入先把非法枚举归一化以便通过 Pydantic 校验,原始值保留用于下方
    # 逐条收集错误;否则非法 verdict/oracle_basis 会直接触发 ValidationError。
    if isinstance(decision, dict):
        raw = dict(decision)
        raw_verdict = raw.get("verdict")
        raw_basis = raw.get("oracle_basis")
        if "verdict" in raw and raw_verdict not in VALID_VERDICTS:
            raw["verdict"] = "unknown"
        if "oracle_basis" in raw and raw_basis not in VALID_ORACLE_BASES:
            raw["oracle_basis"] = "unknown"
        decision = TriageDecision.model_validate(raw)
        verdict_value = raw_verdict
        basis_value = raw_basis
    else:
        decision = decision.model_copy(deep=True)
        verdict_value = decision.verdict
        basis_value = decision.oracle_basis
    # citation_verified 是校验派生值,先清零避免复用旧决策对象时残留过期状态。
    decision.citation_verified = False
    errors: list[str] = []
    if verdict_value not in VALID_VERDICTS:
        errors.append(f"invalid verdict: {verdict_value!r}")
    if basis_value not in VALID_ORACLE_BASES:
        errors.append(f"invalid oracle_basis: {basis_value!r}")
    if decision.verdict == "needs_test" and \
            decision.oracle_basis not in NEEDS_TEST_BASIS_VALUES:
        errors.append(
            "needs_test requires verified explicit_contract, type_contract, "
            "or regression_invariant; route conflict_or_undefined or "
            "unverified bases to needs_review or unknown")
    if decision.oracle_basis == "explicit_contract":
        quote = _normalize_ws(decision.contract_quote)
        if len(quote) < MIN_CONTRACT_QUOTE_CHARS:
            errors.append(
                "explicit_contract quote must be at least "
                f"{MIN_CONTRACT_QUOTE_CHARS} chars")
            decision.citation_verified = False
        elif require_independent_contract and not _has_verified_quote_tokens(quote):
            errors.append(
                "explicit_contract quote must contain at least 2 tokens "
                "(cannot rely on a single identifier)")
            decision.citation_verified = False
        else:
            history = _normalize_ws(_strip_mutated_lines(
                commit_msg + "\n" + intent_text, mutated_snippets))
            extras = [
                _normalize_ws(_strip_mutated_lines(s, mutated_snippets))
                for s in extra_sources if s
            ]
            # 存在 mutant/要求独立契约时只采信 docstring/注释/提交或 intent/外部来源,
            # 先剔除 mutant 片段,避免引用实现代码或变异后的行形成循环论证。
            if require_independent_contract or mutated_snippets:
                doc_comments = _normalize_ws(_strip_mutated_lines(
                    extract_doc_and_comment_text(target_source),
                    mutated_snippets))
                in_independent = (
                    (quote in doc_comments)
                    or (quote in history)
                    or any(quote in exc for exc in extras)
                )
                if in_independent:
                    decision.citation_verified = True
                else:
                    decision.citation_verified = False
                    full_window = _normalize_ws(
                        _citation_window(target_source, target_line))
                    if quote in full_window:
                        errors.append(
                            "contract citation cannot rely solely on "
                            "implementation code; cite a docstring, "
                            "comment, commit/intent, doc, or existing test")
                    else:
                        errors.append("contract citation not verified")
            else:
                window = _normalize_ws(_citation_window(
                    target_source, target_line))
                if ((quote in window) or (quote in history)
                        or any(quote in exc for exc in extras)):
                    decision.citation_verified = True
                else:
                    decision.citation_verified = False
                    errors.append("contract citation not verified")
    elif decision.oracle_basis == "type_contract":
        quote = _normalize_ws(decision.contract_quote)
        type_text = _normalize_ws(_extract_type_contract_text(
            target_source, mutated_snippets))
        if len(quote) < 4:
            errors.append("type_contract quote must be at least 4 chars")
            decision.citation_verified = False
        elif type_text and quote in type_text:
            decision.citation_verified = True
        else:
            decision.citation_verified = False
            errors.append(
                "type_contract citation not matched in non-mutated AST "
                "signature, annotations, defaults, or decorators")
    elif decision.oracle_basis == "regression_invariant":
        if has_regression_invariant_probe:
            decision.citation_verified = True
        else:
            decision.citation_verified = False
            errors.append(
                "regression_invariant requires an include_base=True probe "
                "where base and head both hit the target, agree on all "
                "ripple_observe observations, and mutant diverges from head")
    # 无证明“变异前后该行行为不同”的线级命中探针时不允许等价断言,降级为 unknown。
    if decision.verdict == "likely_equivalent" and \
            not has_non_divergent_line_hitting_probe:
        decision.verdict = "unknown"
        decision.reason = "unprobed_equivalence_claim"
    if decision.verdict == "needs_test":
        if not decision.test_function_code:
            errors.append("needs_test requires test_function_code")
        else:
            errors.extend(_validate_test_code(
                decision.test_function_code,
                allow_method=bool(target_test_class)))
    return ValidationResult(decision=decision, errors=tuple(errors))
