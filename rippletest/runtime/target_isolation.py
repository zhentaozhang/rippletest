import importlib.machinery
import os
import sys

from rippletest._path_core import filter_sys_path
from rippletest.paths import IGNORED_DIRS, is_within, normalize_relpath


# 从 source_rel 向上找连续带 __init__.py 的目录,返回包父目录作为
# import root 与最顶层包名;用于设置 sys.path 及识别沙箱项目自己的包。
def import_root_and_pkg(
    worktree_real: str, source_rel: str,
) -> tuple[str, str | None]:
    cur = os.path.realpath(os.path.join(worktree_real, source_rel or "."))
    top_pkg: str | None = None
    while (cur != worktree_real and is_within(cur, worktree_real)
           and os.path.isdir(cur)
           and os.path.isfile(os.path.join(cur, "__init__.py"))):
        top_pkg = os.path.basename(cur)
        cur = os.path.dirname(cur)
    return cur, top_pkg


# 先移除指向原始仓库和工具自身目录的 sys.path 项,再前置沙箱 import root、
# src 与 worktree,确保沙箱内导入命中 worktree 副本而不是宿主源码。
def prepare_sys_path(
    orig_root: str, worktree_root: str, source_rel: str,
) -> None:
    worktree_real = os.path.realpath(worktree_root)
    cleaned = filter_sys_path(
        sys.path, orig_root=orig_root, worktree_root=worktree_root,
        tool_dir=os.path.dirname(os.path.abspath(__file__)))
    prepend: list[str] = []
    import_root, _ = import_root_and_pkg(worktree_real, source_rel)
    for candidate in (
        import_root,
        os.path.join(worktree_real, "src"),
        worktree_real,
    ):
        if os.path.isdir(candidate) and candidate not in prepend:
            prepend.append(candidate)
    sys.path[:] = prepend + [e for e in cleaned if e not in prepend]


def detect_target_pkgs(
    worktree_real: str,
    source_rel: str,
    expect_relpaths: list[str] | tuple[str, ...],
) -> set[str]:
    # 从 import root/src 扫描候选顶层模块与包,跳过隐藏/忽略目录、
    # conftest 和 test_*.py;expect_relpaths 的首段路径也补充为目标包。
    roots: list[str] = []
    import_root, top_pkg = import_root_and_pkg(worktree_real, source_rel)
    for root in (import_root, worktree_real, os.path.join(worktree_real, "src")):
        if os.path.isdir(root) and root not in roots:
            roots.append(root)
    pkgs: set[str] = set()
    if top_pkg:
        pkgs.add(top_pkg)
    skip_dirs = IGNORED_DIRS
    src_dir = os.path.realpath(os.path.join(worktree_real, "src"))
    for root in roots:
        try:
            entries = os.listdir(root)
        except OSError:
            continue
        is_src = os.path.realpath(root) == src_dir
        for entry in entries:
            full = os.path.join(root, entry)
            if entry.startswith(".") or entry in skip_dirs:
                continue
            if entry.endswith(".py"):
                stem = entry[:-3]
                if stem != "conftest" and not stem.startswith("test_"):
                    pkgs.add(stem)
            elif (os.path.isdir(full)
                  and (os.path.isfile(os.path.join(full, "__init__.py"))
                       or (is_src
                           and not entry.endswith((".egg-info", ".dist-info"))
                           and entry not in ("tests", "test")))):
                pkgs.add(entry)
    for rel in expect_relpaths:
        norm = normalize_relpath(rel, strip_leading_slash=True)
        top = norm.split("/", 1)[0]
        top = top.removesuffix(".py")
        if top:
            pkgs.add(top)
    return pkgs


class TargetProxyFinder:

    def __init__(self, wrapped, target_pkgs: set[str]):
        self.wrapped = wrapped
        self.target_pkgs = target_pkgs

    # 对目标顶层包返回 None,让导入继续落到 PathFinder 从 worktree 加载;
    # 只包装非内置 finder,避免 pytest/第三方 finder 展示或缓存原始版本。
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".", 1)[0] in self.target_pkgs:
            return None
        fn = getattr(self.wrapped, "find_spec", None)
        if fn is None:
            return None
        return fn(fullname, path, target)

    def find_module(self, fullname, path=None):
        if fullname.split(".", 1)[0] in self.target_pkgs:
            return None
        fn = getattr(self.wrapped, "find_module", None)
        return fn(fullname, path) if fn is not None else None


def install_meta_path_proxy(target_pkgs: set[str]) -> None:
    builtins = (
        importlib.machinery.BuiltinImporter,
        importlib.machinery.FrozenImporter,
        importlib.machinery.PathFinder,
    )
    for idx, finder in enumerate(list(sys.meta_path)):
        if finder in builtins or isinstance(finder, TargetProxyFinder):
            continue
        sys.meta_path[idx] = TargetProxyFinder(finder, target_pkgs)
