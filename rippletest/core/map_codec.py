import datetime
from collections.abc import Iterator, Mapping
from dataclasses import dataclass

from rippletest.core import provenance
from rippletest.core.map_schema import MAP_SCHEMA_VERSION
from rippletest.paths import normalize_relpath


def _dump_tests(tests: dict[str, dict[str, set[str]]]) -> dict:
    return {
        nodeid: {
            path: sorted(qualnames)
            for path, qualnames in files.items()
        }
        for nodeid, files in sorted(tests.items())
    }


def _dump_list_map(mapping: dict[str, set[str]] | None) -> dict:
    return {
        key: sorted(values)
        for key, values in sorted((mapping or {}).items())
    }


def _encode_rle_lines(entries: Mapping[int, str]) -> list[list]:
    spans: list[list] = []
    for line, qualname in sorted(entries.items()):
        if spans and spans[-1][2] == qualname and spans[-1][1] + 1 == line:
            spans[-1][1] = line
        else:
            spans.append([line, line, qualname])
    return spans


# funcmap 以 [start, end, qualname] RLE 存储以压缩 JSON;解码时展开成逐行
# 映射,并兼容旧的 dict 行号格式。
def _decode_funcmap_entry(entries: object) -> dict[int, str]:
    if isinstance(entries, list):
        expanded: dict[int, str] = {}
        for start, end, qualname in entries:
            for line in range(start, end + 1):
                expanded[line] = qualname
        return expanded
    if isinstance(entries, dict):
        return {int(line): qualname for line, qualname in entries.items()}
    return {}


# 惰性展开 per-file funcmap,只在选择/记录逻辑实际访问某路径时解码并缓存,
# 避免加载大 map 时一次性展开所有文件的 RLE。
class _LazyFuncMaps(Mapping[str, dict[int, str]]):
    """Lazily expands per-file RLE/dict funcmaps only for accessed paths."""

    def __init__(self, raw: Mapping[str, object]) -> None:
        self._raw = dict(raw)
        self._cache: dict[str, dict[int, str]] = {}

    def __getitem__(self, key: str) -> dict[int, str]:
        if key not in self._raw:
            raise KeyError(key)
        cached = self._cache.get(key)
        if cached is None:
            cached = _decode_funcmap_entry(self._raw[key])
            self._cache[key] = cached
        return cached

    def __iter__(self) -> Iterator[str]:
        return iter(self._raw)

    def __len__(self) -> int:
        return len(self._raw)

    def __contains__(self, key: object) -> bool:
        return key in self._raw


def _dump_funcmaps(funcmaps: Mapping[str, Mapping[int, str]] | None) -> dict:
    return {
        path: _encode_rle_lines(entries)
        for path, entries in sorted((funcmaps or {}).items())
    }


@dataclass(frozen=True)
class MapExtras:
    reads: dict[str, set[str]] | None = None
    funcmaps: dict[str, dict[int, str]] | None = None
    dynamic: dict[str, list[str]] | None = None
    durations: dict[str, float] | None = None
    import_time: dict[str, set[str]] | None = None
    source: str | None = None
    outside_reads: set[str] | None = None
    partial: bool = False


# set 类型字段在序列化前排序转 list 保证输出稳定;同时写入 dirty 状态、
# dirty_sha256、source 与 partial,读取方据此判断 map 能否复用或必须回退。
def build_map_payload(
    root: str,
    result: dict[str, dict[str, set[str]]],
    ref: str | None,
    *,
    extras: MapExtras | None = None,
) -> dict:
    extras = extras or MapExtras()
    dirty, dirty_digest = provenance.git_dirty_state(root)
    return {
        "version": MAP_SCHEMA_VERSION,
        "ref": ref,
        "dirty": dirty,
        "dirty_sha256": dirty_digest,
        "created": datetime.datetime.now().isoformat(timespec="seconds"),
        "tests": _dump_tests(result),
        "reads": _dump_list_map(extras.reads),
        "outside_reads": sorted(set(extras.outside_reads or ())),
        "funcmaps": _dump_funcmaps(extras.funcmaps),
        "dynamic": dict(sorted((extras.dynamic or {}).items())),
        "durations": {
            nodeid: round(seconds, 3)
            for nodeid, seconds in sorted((extras.durations or {}).items())
        },
        "import_time": _dump_list_map(extras.import_time),
        "source": normalize_relpath(extras.source, default="."),
        "partial": bool(extras.partial),
    }


# JSON 中 tests/reads/import_time 是 list,解码回 set 以匹配选择逻辑;
# funcmaps 保持惰性映射,source 统一归一化以兼容缺省/旧 map。
def decode_map_payload(data: dict) -> dict:
    decoded = dict(data)
    decoded["tests"] = {
        nodeid: {
            path: set(qualnames)
            for path, qualnames in files.items()
        }
        for nodeid, files in data["tests"].items()
    }
    decoded["reads"] = {
        nodeid: set(files)
        for nodeid, files in data.get("reads", {}).items()
    }
    decoded["outside_reads"] = set(data.get("outside_reads", []))
    decoded["funcmaps"] = _LazyFuncMaps(data.get("funcmaps", {}))
    decoded["dynamic"] = data.get("dynamic", {})
    decoded["durations"] = data.get("durations", {})
    import_time = data.get("import_time")
    decoded["import_time"] = (
        {
            path: set(qualnames)
            for path, qualnames in import_time.items()
        }
        if import_time is not None else None
    )
    decoded["source"] = normalize_relpath(data.get("source"), default=".")
    return decoded
