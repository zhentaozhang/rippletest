import argparse
import os

from rippletest.cli.output import print_error, print_info
from rippletest.core import store


# 缺少 map 视为未录制并返回 0;加载失败打印错误返回 2;否则统计测试数与覆盖文件数。
def cmd_status(args: argparse.Namespace) -> int:
    root = os.getcwd()
    if not os.path.exists(store.map_path(root)):
        print_info("no map recorded yet.")
        return 0
    try:
        ripple_map = store.load_map(root)
    except (OSError, RuntimeError, ValueError) as error:
        print_error(f"status: {error}")
        return 2
    files = {
        path for per_test in ripple_map["tests"].values() for path in per_test
    }
    print_info(
        f"map: {len(ripple_map['tests'])} tests covering {len(files)} files "
        f"(recorded {ripple_map['created']}).")
    return 0
