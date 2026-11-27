import argparse
import os

from rippletest.cli.output import print_error, print_info
from rippletest.core import store
from rippletest.remote import map_store, server


# push 要求本地存在已记录 git ref 的 map,否则返回 2;上传实现由
# map_store.push 按目标后端处理。
def cmd_push(args: argparse.Namespace) -> int:
    root = os.getcwd()
    if not os.path.exists(store.map_path(root)):
        print_error("no local map to push. Run `ripple record` first.")
        return 2
    try:
        ref = store.load_map(root).get("ref")
        if not isinstance(ref, str) or not ref:
            raise ValueError("map has no recorded git ref")
        dst = map_store.push(store.map_path(root), args.to, ref)
    except Exception as exc:  # noqa: BLE001
        print_error(f"push: {exc}")
        return 2
    print_info(f"pushed map (ref {ref[:8]}) -> {dst}")
    return 0


# 拉取时启用 provenance 校验并原子写入;远端没有该 ref 的 map 时返回 2。
def cmd_pull(args: argparse.Namespace) -> int:
    root = os.getcwd()
    try:
        got, _ = map_store.pull_map_atomic(
            root, args.from_, args.ref, validate_provenance=True)
    except Exception as exc:  # noqa: BLE001
        print_error(f"pull: {exc}")
        return 2
    if not got:
        print_error(f"no map found in remote {args.from_}")
        return 2
    print_info(f"pulled map from {got} -> {store.map_path(root)}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    server.serve(args.dir, args.host, args.port)
    return 0
