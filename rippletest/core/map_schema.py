from rippletest.core import provenance

MAP_SCHEMA_VERSION = 6


def _ensure(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _is_string_list_map(value: object) -> bool:
    return isinstance(value, dict) and all(
        isinstance(key, str)
        and isinstance(item, list)
        and all(isinstance(element, str) for element in item)
        for key, item in value.items()
    )


# 逐层确认 tests 是 nodeid -> {path: [qualname]} 的字符串结构,
# 任一层类型错误都抛出带字段语义的 ValueError。
def _validate_tests_section(tests: object) -> None:
    if not isinstance(tests, dict):
        raise ValueError("map tests must be an object")
    for nodeid, files in tests.items():
        if not (isinstance(nodeid, str) and isinstance(files, dict)):
            raise ValueError("map tests entry must map nodeid to files")
        for path, qualnames in files.items():
            if not (isinstance(path, str) and isinstance(qualnames, list)):
                raise ValueError("map tests file entry must map path to list")
            _ensure(
                all(isinstance(entry, str) for entry in qualnames),
                "map test qualnames must be strings",
            )


# funcmaps 兼容 RLE span 列表与旧 dict 行号映射两种 JSON 形态;
# span 必须是 [int, int, str] 且 start <= end,bool 不能被当作 int。
def _validate_funcmaps_section(funcmaps: object) -> None:
    if not isinstance(funcmaps, dict):
        raise ValueError("map funcmaps must be an object")
    for path, entries in funcmaps.items():
        if not isinstance(path, str):
            raise ValueError("map funcmap must map path to line map")
        if isinstance(entries, list):
            for span in entries:
                if (not isinstance(span, list) or len(span) != 3
                        or not isinstance(span[0], int)
                        or isinstance(span[0], bool)
                        or not isinstance(span[1], int)
                        or isinstance(span[1], bool)
                        or span[1] < span[0]
                        or not isinstance(span[2], str)):
                    raise ValueError(
                        "map funcmap span must be [start, end, qualname]")
            continue
        if not isinstance(entries, dict):
            raise ValueError("map funcmap must map path to line map")
        for line, qualname in entries.items():
            try:
                int(line)
            except (TypeError, ValueError) as error:
                raise ValueError(
                    "map funcmap line must be an integer") from error
            _ensure(
                isinstance(qualname, str),
                "map funcmap qualname must be a string",
            )


# durations 只接受 int/float 且排除 bool,nodeid 键必须是字符串。
def _validate_durations_section(durations: object) -> None:
    valid = isinstance(durations, dict) and all(
        isinstance(key, str)
        and isinstance(value, (int, float))
        and not isinstance(value, bool)
        for key, value in durations.items()
    )
    _ensure(valid, "map durations must map nodeids to numbers")


# dirty 必须是 bool;dirty_sha256 必须为 64 字符十六进制串,
# 防止空串或伪造格式通过工作树 freshness 校验。
def _validate_head_state(data: dict) -> None:
    _ensure(isinstance(data.get("dirty"), bool), "map dirty must be a boolean")
    digest = data.get("dirty_sha256")
    if not (isinstance(digest, str) and len(digest) == 64):
        raise ValueError("map dirty_sha256 must be a hex digest")
    try:
        int(digest, 16)
    except ValueError as error:
        raise ValueError("map dirty_sha256 must be a hex digest") from error


def validate_map_payload(data: object) -> dict:
    if not isinstance(data, dict):
        raise ValueError("map must be a JSON object")
    # 校验顺序:对象类型 -> schema version -> checksum -> 各 section 类型 ->
    # dirty 状态;旧版本或损坏 map 在此 fail closed,调用方提示重新 record。
    version = data.get("version")
    _ensure(
        version == MAP_SCHEMA_VERSION,
        f"unsupported map schema version: {version!r} "
        f"(expected {MAP_SCHEMA_VERSION}); run `ripple record` again",
    )
    provenance.validate_checksum(data, label="map")
    _validate_tests_section(data.get("tests"))
    _ensure(
        _is_string_list_map(data.get("reads", {})),
        "map reads must map nodeids to string lists",
    )
    outside = data.get("outside_reads", [])
    _ensure(
        isinstance(outside, list)
        and all(isinstance(item, str) for item in outside),
        "map outside_reads must be a string list",
    )
    _validate_funcmaps_section(data.get("funcmaps", {}))
    _ensure(
        _is_string_list_map(data.get("dynamic", {})),
        "map dynamic must map paths to string lists",
    )
    _validate_durations_section(data.get("durations", {}))
    import_time = data.get("import_time")
    if import_time is not None:
        _ensure(
            _is_string_list_map(import_time),
            "map import_time must map paths to string lists",
        )
    ref = data.get("ref")
    _ensure(
        ref is None or isinstance(ref, str),
        "map ref must be a string or null",
    )
    _ensure(
        isinstance(data.get("source", "."), str),
        "map source must be a string",
    )
    _ensure(
        isinstance(data.get("partial", False), bool),
        "map partial must be a boolean",
    )
    _validate_head_state(data)
    return data
