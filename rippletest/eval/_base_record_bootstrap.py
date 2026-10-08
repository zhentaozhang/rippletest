"""Isolated subprocess entry point for recording a base-commit RIPPLE map."""

import importlib.util
import os
import sys


def _load_path_core():
    path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "_path_core.py")
    spec = importlib.util.spec_from_file_location("_ripple_path_core", path)
    if spec is None or spec.loader is None:
        raise ImportError("cannot load internal path helpers")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_PATH_CORE = _load_path_core()


def _real(path: str) -> str:
    return os.path.realpath(path or os.getcwd())


# 通过标准库 _path_core 清理 sys.path 并前置工具根目录,再安装目标包
# 隔离代理后记录 base map,避免导入宿主或已安装版本。
def _run(argv: list[str]) -> int:
    orig = os.path.realpath(argv[1])
    worktree = os.path.realpath(argv[2])
    source_rel = argv[3] or "."
    tool_root = os.path.realpath(argv[4])

    sys.path[:] = _PATH_CORE.filter_sys_path(
        sys.path, orig_root=orig, worktree_root=worktree)
    if tool_root not in [_real(e) for e in sys.path]:
        sys.path.insert(0, tool_root)

    from rippletest.recording.record import record_map
    from rippletest.runtime import target_isolation as iso

    target_pkgs = iso.detect_target_pkgs(worktree, source_rel, [])
    iso.install_meta_path_proxy(target_pkgs)
    iso.prepare_sys_path(orig, worktree, source_rel)
    outcome = record_map(worktree, source=source_rel, allow_xdist=False)
    if outcome.error:
        print(f"[ripple] error: record: {outcome.error}", file=sys.stderr)
    return int(outcome.exit_code)


if __name__ == "__main__":
    raise SystemExit(_run(sys.argv))
