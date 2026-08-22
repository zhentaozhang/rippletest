import json
import os

from rippletest.core import provenance
from rippletest.core.map_codec import (
    MapExtras,
    build_map_payload,
    decode_map_payload,
)
from rippletest.core.map_schema import (  # noqa: F401
    MAP_SCHEMA_VERSION,
    validate_map_payload,
)
from rippletest.io import write_text_file

RIPPLE_DIR = ".ripple"
MAP_NAME = "map.json"


def ripple_dir(root: str) -> str:
    return os.path.join(root, RIPPLE_DIR)


def map_path(root: str) -> str:
    return os.path.join(ripple_dir(root), MAP_NAME)


def save_map(
    root: str,
    result: dict[str, dict[str, set[str]]],
    ref: str | None,
    *,
    extras: MapExtras | None = None,
) -> str:
    os.makedirs(ripple_dir(root), exist_ok=True)
    payload = build_map_payload(root, result, ref, extras=extras)
    return write_text_file(
        map_path(root),
        provenance.serialize_with_checksum(payload),
    )


def load_map(root: str) -> dict:
    with open(map_path(root), encoding="utf-8") as stream:
        raw = json.load(stream)
    validated = validate_map_payload(raw)
    return decode_map_payload(validated)


def load_map_cached(
    root: str,
    cache: dict[tuple[str, int, int], dict],
) -> dict:
    path = map_path(root)
    try:
        info = os.stat(path)
    except OSError:
        return load_map(root)
    # map 可能被 record/pull 原子替换;用 (path, mtime_ns, size) 失效缓存,
    # 并只保留最新一项,避免进程内长期持有旧版本。
    cache_key = (path, info.st_mtime_ns, info.st_size)
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    decoded = load_map(root)
    cache.clear()
    cache[cache_key] = decoded
    return decoded


def validate_map_provenance(
    root: str,
    ripple_map: dict,
    *,
    since: str | None = None,
    allow_stale: bool = False,
) -> str | None:
    """Fail closed when the map cannot be trusted for this checkout."""
    # 校验顺序:先确认 ref 是仓库内精确 commit,再检查它仍是 HEAD 的祖先、
    # 不早于 --since;dirty map 还必须与当前工作树指纹一致。
    map_ref = ripple_map.get("ref")
    if not isinstance(map_ref, str) or not map_ref:
        raise ValueError("map has no recorded git ref; run `ripple record`")
    resolved_ref = provenance.resolve_commit(root, map_ref)
    if resolved_ref is None or resolved_ref != map_ref:
        raise ValueError(
            f"map ref {map_ref!r} is not an exact commit in this repository")
    head_sha = provenance.git_head_sha(root)
    if head_sha is None:
        raise ValueError("cannot resolve HEAD for map provenance check")

    stale: str | None = None
    if not provenance.is_ancestor(root, map_ref, head_sha):
        stale = (
            f"map ref {map_ref[:8]} is not an ancestor of HEAD {head_sha[:8]}")
    if stale is None and since:
        since_sha = provenance.resolve_commit(root, since)
        if since_sha is None:
            raise ValueError(f"cannot resolve --since ref {since!r}")
        if not provenance.is_ancestor(root, since_sha, map_ref):
            stale = (
                f"map ref {map_ref[:8]} is older than --since "
                f"{since_sha[:8]}")
    if stale is None and ripple_map.get("dirty"):
        try:
            dirty_now, dirty_digest = provenance.git_dirty_state(root)
        except (OSError, RuntimeError) as error:
            if not allow_stale:
                raise ValueError(
                    f"cannot fingerprint working tree: {error}") from error
            stale = f"cannot fingerprint working tree: {error}"
        else:
            if not dirty_now or dirty_digest != ripple_map.get("dirty_sha256"):
                stale = (
                    "working tree differs from the dirty snapshot recorded in "
                    "the map")
    if stale is not None:
        if not allow_stale:
            raise ValueError(
                f"stale map: {stale}; re-run `ripple record` or pass "
                "--allow-stale to proceed explicitly")
        return f"using stale map (--allow-stale): {stale}"
    return None
