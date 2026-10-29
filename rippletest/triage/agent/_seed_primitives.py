import os
import re
from dataclasses import dataclass

from rippletest.defaults import RippleError
from rippletest.paths import is_within, normalize_relpath, resolve_path
from rippletest.runtime import sandbox

_NEW_TEST_CONSTRAINT = (
    "New tests must be appended as new test_* functions: top-level "
    "def test_*(...) functions without self/cls, or methods with self when "
    "target_test_class is set. Do not modify production source files."
)
_SECRET_VALUE_RE = re.compile(
    r"(?i)((?:api[_-]?key|token|secret|password)\s*[:=]\s*)([^\s,;]+)")
_TOKEN_RE = re.compile(r"\b(?:sk|ghp|gho|AKIA)[A-Za-z0-9_-]{8,}\b")
MAX_READ_LINES = 150
MAX_REFERENCE_LINES = 30
MAX_TOOL_CHARS = 12000
TEST_FILE_IMPORTS_HEADER = "# test file imports:"
AVAILABLE_FIXTURES_HEADER = "# available fixtures:"


class ToolError(RippleError):
    pass


class ProbeBudgetExceededError(ToolError):
    pass


@dataclass(frozen=True)
class SeedContext:
    cluster_id: str
    path: str
    qualname: str
    lineno: int
    target_source: str
    diff_hunk: str
    primary_mutant: dict
    docstring: str
    intent: str
    test_file: str
    covering_test_source: str
    constraints: str = _NEW_TEST_CONSTRAINT
    slice_note: str = ""
    test_class: str = ""


# 先替换常见 key/token 赋值和已知前缀令牌,再按字符上限截断;
# 工具输出与种子上下文进入模型前都会经过这里,避免泄露凭据。
def redact_sensitive(text: str, limit: int = MAX_TOOL_CHARS) -> str:
    text = _SECRET_VALUE_RE.sub(r"\1<redacted>", text)
    text = _TOKEN_RE.sub("<redacted>", text)
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


# 解析真实路径后仍须位于 root 内,并拒绝绝对路径、../ 与敏感路径
# (含符号链接解析后的相对路径),防止工具读写越界。
def safe_path(root: str, relpath: str) -> tuple[str, str]:
    if not isinstance(relpath, str) or not relpath:
        raise ToolError("path must be a non-empty relative path")
    rel = normalize_relpath(relpath)
    if os.path.isabs(relpath) or rel.startswith("../") or rel == "..":
        raise ToolError(f"path escapes sandbox: {relpath!r}")
    full = resolve_path(rel, base=root)
    real_root = resolve_path(root)
    if not is_within(full, real_root):
        raise ToolError(f"path escapes sandbox: {relpath!r}")
    if sandbox.is_excluded_from_untracked_scan(rel):
        raise ToolError(f"access to sensitive path denied: {relpath!r}")
    resolved_rel = os.path.relpath(full, real_root).replace(os.sep, "/")
    if sandbox.is_excluded_from_untracked_scan(resolved_rel):
        raise ToolError(f"access to sensitive path denied: {relpath!r}")
    return full, rel
