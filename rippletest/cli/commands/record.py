import argparse
import os

from rippletest.cli.output import print_error, print_info, print_warning
from rippletest.recording.record import record_map


# 记录失败沿用 outcome.exit_code;退出码为 0 但测试数为 0 时提示检查
# 是否因 pytest 插件在子进程运行导致未采集到测试。
def cmd_record(args: argparse.Namespace) -> int:
    root = os.getcwd()
    outcome = record_map(
        root,
        path=args.path,
        source=args.source,
        allow_xdist=not getattr(args, "no_xdist", False),
        allow_failing_tests=getattr(args, "allow_failing_tests", False),
    )
    if outcome.error:
        print_error(f"record: {outcome.error}")
        return outcome.exit_code
    worker_note = (
        f", {outcome.workers} xdist workers" if outcome.workers else "")
    print()
    print_info(
        f"recorded {outcome.tests_count} tests "
        f"({outcome.read_deps_count} non-py read deps, "
        f"{outcome.dynamic_files_count} dynamic files"
        f"{worker_note}) -> {outcome.map_path}")
    if not outcome.tests_count and outcome.exit_code == 0:
        print_warning(
            "tests ran but none were recorded. Is a plugin running them "
            "in subprocesses?")
    return outcome.exit_code
