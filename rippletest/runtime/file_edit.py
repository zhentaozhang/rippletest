from collections.abc import Iterator
from contextlib import contextmanager


# 按字节区间替换源码;调用方需保证 byte_start/byte_end 来自同一份原始 bytes,
# 且替换后字节长度变化不影响后续偏移计算。
def replace_span(
    source: bytes,
    byte_start: int,
    byte_end: int,
    mutant: bytes,
) -> bytes:
    return source[:byte_start] + mutant + source[byte_end:]


@contextmanager
# 临时把文件内容替换为 replacement,finally 必须写回原始字节,否则后续
# 沙箱运行会看到变异内容;恢复失败时 OSError 被忽略,调用方需自行保证环境可丢弃。
def replaced_file(path: str, replacement: bytes) -> Iterator[bytes]:
    with open(path, "rb") as fh:
        original = fh.read()
    with open(path, "wb") as fh:
        fh.write(replacement)
    try:
        yield original
    finally:
        try:
            with open(path, "wb") as fh:
                fh.write(original)
        except OSError:
            pass
