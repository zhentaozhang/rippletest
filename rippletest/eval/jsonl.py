import json
import os
import sys
from collections.abc import Iterable
from typing import Any

from rippletest.io import append_text_file, write_text_file


# strict=False 时文件缺失返回空,坏行/读取错误打印 warning 跳过;
# strict=True 时缺文件/坏 JSON/非对象行都抛错,供 manifest 与评测结果校验。
def read_jsonl(path: str, *, strict: bool = False) -> list[dict]:
    out: list[dict] = []
    if not strict and not os.path.exists(path):
        return out
    try:
        with open(path, encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, 1):
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError as exc:
                    if strict:
                        raise ValueError(
                            f"invalid JSON in {path} line {lineno}: {exc}"
                        ) from exc
                    print(
                        f"[ripple] warning: invalid JSON in {path} "
                        f"line {lineno}: {exc}",
                        file=sys.stderr,
                    )
                    continue
                if isinstance(obj, dict):
                    out.append(obj)
                elif strict:
                    raise ValueError(
                        f"non-object JSONL row in {path} line {lineno}")
    except OSError as exc:
        if strict:
            raise
        print(
            f"[ripple] warning: cannot read {path}: {exc}",
            file=sys.stderr,
        )
        return out
    return out


def reset_jsonl(path: str) -> None:
    write_text_file(path, "")


def _dump_jsonl(records: Iterable[Any]) -> str:
    return "".join(
        json.dumps(record, ensure_ascii=False) + "\n" for record in records
    )


def append_jsonl(path: str, records: Iterable[Any]) -> None:
    lines = _dump_jsonl(records)
    if lines:
        append_text_file(path, lines)


def write_jsonl(path: str, records: Iterable[Any]) -> None:
    write_text_file(path, _dump_jsonl(records))
