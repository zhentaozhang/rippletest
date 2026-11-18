import os
import sys
from collections.abc import Iterable

from rippletest.paths import is_within, resolve_path


def print_info(message: str) -> None:
    print(f"[ripple] {message}")


def print_note(message: str) -> None:
    print(f"[ripple] note: {message}", file=sys.stderr)


def print_warning(message: str) -> None:
    print(f"[ripple] warning: {message}", file=sys.stderr)


def print_error(message: str) -> None:
    print(f"[ripple] error: {message}", file=sys.stderr)


# 输出路径只允许在仓库外或 .ripple/ 下;拒绝写入仓库其它位置,
# 避免报告和产物混入源码目录。
def validate_repo_output_path(root: str, path: str | None, *, label: str) -> None:
    if not path or path == "-":
        return
    root_real = resolve_path(root)
    target = resolve_path(path)
    ripple_root = os.path.join(root_real, ".ripple")
    inside_repo = is_within(target, root_real)
    inside_ripple_dir = is_within(target, ripple_root)
    if inside_repo and not inside_ripple_dir:
        raise ValueError(
            f"{label} path {path!r} is inside the repository; write it "
            "outside the repository or under .ripple/")


def validate_repo_output_paths(
    root: str,
    entries: Iterable[tuple[str | None, str]],
) -> None:
    for path, label in entries:
        validate_repo_output_path(root, path, label=label)


# 未显式指定 --report 时,回退到 GitHub Actions 的 step summary 环境变量。
def report_destination(report: str | None) -> str | None:
    return report or os.environ.get("GITHUB_STEP_SUMMARY")


# "-" 直接以 UTF-8 写入 stdout 二进制缓冲;文件目标默认追加(供 audit
# 连续写 probe 与 triage 报告),写入失败只打印错误而不抛异常。
def write_markdown_report(
    dest: str,
    markdown: str,
    *,
    append: bool = True,
) -> None:
    if dest == "-":
        buf = getattr(sys.stdout, "buffer", None)
        if buf is not None:
            sys.stdout.flush()
            buf.write(markdown.encode("utf-8"))
            buf.flush()
        else:
            sys.stdout.write(markdown)
        return
    mode = "a" if append else "w"
    try:
        parent = os.path.dirname(dest)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(dest, mode, encoding="utf-8") as fh:
            fh.write(markdown)
    except OSError as exc:
        print_error(f"could not write report to {dest}: {exc}")
