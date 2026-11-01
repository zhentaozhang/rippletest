# 注入到探针脚本前缀的轻量观测运行时:将值、返回值或异常规范化并脱敏后
# 追加写入 RIPPLE_PROBE_OBS_PATH 的 JSONL,供 gate 比较 base/head/mutant。
OBSERVE_RUNTIME_SOURCE = '''import json as _json
import os as _os
import re as _re

_OBS_PATH = _os.environ.get("RIPPLE_PROBE_OBS_PATH")
_ROOT = _os.environ.get("RIPPLE_PROBE_ROOT", "")


def _scrub(text: str) -> str:
    if _ROOT:
        text = text.replace(_ROOT, "<ROOT>")
    text = _re.sub(r"0x[0-9a-fA-F]+", "0xADDR", text)
    return text


def _canonical(value: object, _depth: int = 0) -> str:
    if value is None or isinstance(value, (bool, int, float)):
        return repr(value)
    if isinstance(value, str):
        return _scrub(repr(value))[:2000]
    if _depth >= 8:
        return "<max-depth>"
    if isinstance(value, BaseException):
        text = f"{type(value).__name__}({value})"
    elif isinstance(value, (list, tuple)):
        return ("[" + ",".join(
            _canonical(v, _depth + 1) for v in value) + "]")[:2000]
    elif isinstance(value, (set, frozenset)):
        items = sorted(_canonical(v, _depth + 1) for v in value)
        prefix = "frozenset({" if isinstance(value, frozenset) else "{"
        suffix = "})" if isinstance(value, frozenset) else "}"
        return (prefix + ",".join(items) + suffix)[:2000]
    elif isinstance(value, dict):
        return ("{" + ",".join(
            f"{_canonical(k, _depth + 1)}:{_canonical(v, _depth + 1)}"
            for k, v in sorted(
                value.items(),
                key=lambda kv: _canonical(kv[0], _depth + 1),
            )) + "}")[:2000]
    else:
        text = repr(value)
    return _scrub(text)[:2000]


def _emit(label: str, kind: str, value: object) -> None:
    if not _OBS_PATH:
        return
    record = {
        "label": str(label),
        "kind": kind,
        "type_name": type(value).__name__,
        "canonical_value": _canonical(value),
    }
    with open(_OBS_PATH, "a", encoding="utf-8") as fh:
        fh.write(_json.dumps(record, sort_keys=True) + "\\n")


def ripple_observe(label: str, value: object) -> object:
    _emit(label, "value", value)
    return value


def ripple_observe_call(label: str, fn, *args, **kwargs) -> object:
    try:
        value = fn(*args, **kwargs)
    except Exception as exc:
        _emit(label, "exception", exc)
        return None
    _emit(label, "return", value)
    return value
'''

OBSERVE_HEADER = "\n" + OBSERVE_RUNTIME_SOURCE
