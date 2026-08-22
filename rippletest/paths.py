import fnmatch
import os

from rippletest._path_core import is_real_within, is_within

__all__ = [
    "IGNORED_DIRS",
    "is_excluded_from_untracked_scan",
    "is_real_within",
    "is_secret_path",
    "is_within",
    "normalize_relpath",
    "resolve_path",
]

IGNORED_DIRS = frozenset({
    ".git", ".ripple", "__pycache__", ".pytest_cache", ".mypy_cache", ".tox",
    ".nox", "node_modules", ".venv", "venv", "env", "site-packages", "build",
    "dist",
})
_SECRET_BASENAMES = (".env", ".netrc", ".pypirc")
_SECRET_PATTERNS = ("*.pem", "*.key", "*.p12", "*.pfx",
                    "*secret*", "*credential*")
_UNTRACKED_EXCLUDED_DIRS = frozenset({
    ".git", ".ripple", ".aws", ".ssh", ".venv", "venv", "__pycache__",
})




# 相对路径先相对 base 拼接,再 abspath+realpath 归一符号链接;
# 与 is_within/is_real_within 配合防止路径穿越。
def resolve_path(path: str, *, base: str | None = None) -> str:
    if base is not None and not os.path.isabs(path):
        path = os.path.join(base, path)
    return os.path.realpath(os.path.abspath(path))


# 统一反斜杠为 '/',去掉开头 './' 片段;默认保留前导 '/'(由调用方用
# strip_leading_slash 决定是否去掉),空结果返回 default。
def normalize_relpath(
    value: str | None,
    *,
    default: str = "",
    strip_leading_slash: bool = False,
) -> str:
    rel = (value or "").replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    if strip_leading_slash:
        rel = rel.lstrip("/")
    return rel or default


# 敏感路径规则:禁止 .aws/.ssh 目录,.env/.netrc/.pypirc 文件名与
# .env.* 前缀,以及 *.pem/*.key/*.p12/*.pfx/*secret*/*credential* 通配
# (大小写不敏感),供 sandbox 快照、工具读取和未跟踪扫描共同过滤。
def is_secret_path(relpath: str) -> bool:
    rel = normalize_relpath(relpath, strip_leading_slash=True)
    parts = [p.lower() for p in rel.split("/") if p]
    if not parts:
        return False
    if any(p in {".aws", ".ssh"} for p in parts):
        return True
    name = parts[-1]
    if name in _SECRET_BASENAMES or name.startswith(".env."):
        return True
    return any(
        fnmatch.fnmatchcase(part, pat)
        for part in parts
        for pat in _SECRET_PATTERNS
    )


# 未跟踪扫描排除目录(.git/.ripple/.aws/.ssh/.venv/venv/__pycache__)
# 叠加 is_secret_path,用于 dirty 指纹、沙箱快照和工具访问的统一过滤。
def is_excluded_from_untracked_scan(relpath: str) -> bool:
    rel = normalize_relpath(relpath, strip_leading_slash=True)
    parts = [p.lower() for p in rel.split("/") if p]
    if any(p in _UNTRACKED_EXCLUDED_DIRS for p in parts):
        return True
    return is_secret_path(rel)
