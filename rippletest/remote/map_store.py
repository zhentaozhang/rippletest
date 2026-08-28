import hashlib
import json
import os
import tempfile
from dataclasses import dataclass

from rippletest.io import write_bytes_file
from rippletest.remote import backends
from rippletest.remote.constants import MAX_MAP_BYTES

_SAFE_REF_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._")


def _encode_ref(ref: str) -> str:
    return "".join(
        character if character in _SAFE_REF_CHARS else "_"
        for character in ref)


def _key(ref: str) -> str:
    if not ref:
        raise ValueError("remote map requires a recorded git ref")
    encoded = _encode_ref(ref)
    if encoded != ref:
        suffix = hashlib.sha256(ref.encode("utf-8")).hexdigest()[:12]
        encoded = f"{encoded}-{suffix}"
    return f"{encoded}.json"


def _checksum_key(name: str) -> str:
    return f"{name}.sha256"


def _checksum_payload(payload: bytes) -> bytes:
    return hashlib.sha256(payload).hexdigest().encode("ascii")


def _write(destination: str, payload: bytes) -> None:
    write_bytes_file(destination, payload, prefix=".ripple-tmp-", fsync=True)


def _s3_client():
    try:
        import boto3
    except ImportError as error:
        raise RuntimeError(
            "s3:// remotes need boto3 — `pip install boto3` (or `rippletest[s3]`)."
        ) from error
    return boto3.client("s3")


def _gcs_client():
    try:
        from google.cloud import storage
    except ImportError as error:
        raise RuntimeError(
            "gs:// remotes need google-cloud-storage — "
            "`pip install google-cloud-storage` (or `rippletest[gcs]`)."
        ) from error
    return storage.Client()


def _gcs_not_found():
    from google.cloud import exceptions
    return exceptions.NotFound


def _backend(remote: str):
    return backends.open_store(
        remote,
        s3_client=_s3_client,
        gcs_client=_gcs_client,
        gcs_not_found=_gcs_not_found,
    )


def _store_bundle(storage, name: str, payload: bytes) -> None:
    storage.write(name, payload)
    storage.write(_checksum_key(name), _checksum_payload(payload))


def push(local_map_path: str, remote: str, ref: str) -> str:
    with open(local_map_path, "rb") as handle:
        payload = handle.read()
    storage = _backend(remote)
    primary = _key(ref)
    _store_bundle(storage, primary, payload)
    return storage.describe(primary)


# 远程 map 必须通过大小限制与独立 checksum 校验后才写入目标文件;
# 缺失或不匹配时拒绝使用,避免传输错误或被篡改的地图生效。
def pull(remote: str, ref: str, dest: str) -> str | None:
    storage = _backend(remote)
    name = _key(ref)
    payload = storage.read(name)
    if payload is None:
        return None
    if len(payload) > MAX_MAP_BYTES:
        raise RuntimeError(
            f"remote map {name!r} exceeds size limit")
    checksum = storage.read(_checksum_key(name))
    if checksum is None:
        raise RuntimeError(
            f"remote map {name!r} has no checksum; refusing to use it")
    if checksum.strip() != _checksum_payload(payload):
        raise RuntimeError(
            f"remote map {name!r} checksum mismatch; refusing to use it")
    _write(dest, payload)
    return storage.describe(name)


def pull_map_atomic(
    root: str,
    remote: str,
    ref: str,
    *,
    since: str | None = None,
    allow_stale: bool = False,
    validate_provenance: bool = True,
) -> tuple[str | None, dict | None]:
    from rippletest.core import store
    from rippletest.core.map_codec import decode_map_payload
    from rippletest.core.map_schema import validate_map_payload

    map_dir = store.ripple_dir(root)
    os.makedirs(map_dir, exist_ok=True)
    # 先拉到同目录临时文件并完成 JSON/schema/ref/provenance 校验,最后
    # os.replace 原子替换;失败时清理临时文件,绝不暴露半成品 map。
    wanted = _resolve_wanted_ref(root, ref)
    descriptor, temporary = tempfile.mkstemp(
        prefix=".ripple-pull-", suffix=".json", dir=map_dir)
    os.close(descriptor)
    try:
        source = pull(remote, wanted, temporary)
        if source is None:
            return None, None
        try:
            with open(temporary, encoding="utf-8") as stream:
                raw_document = json.load(stream)
        except json.JSONDecodeError as error:
            raise ValueError(
                f"invalid remote map JSON: {error}") from error
        map_data = validate_map_payload(raw_document)
        actual = map_data.get("ref")
        if actual != wanted:
            raise ValueError(
                f"pulled map ref {actual!r} does not match "
                f"requested ref {wanted!r}")
        if validate_provenance:
            store.validate_map_provenance(
                root, map_data, since=since, allow_stale=allow_stale)
        decoded = decode_map_payload(map_data)
        os.replace(temporary, store.map_path(root))
        return source, decoded
    finally:
        if os.path.exists(temporary):
            try:
                os.unlink(temporary)
            except OSError:
                pass


def _resolve_wanted_ref(root: str, ref: str) -> str:
    """Resolve ``ref`` to the full commit SHA that ``push`` keys maps by."""
    from rippletest.core import provenance

    resolved = provenance.resolve_commit(root, ref)
    if resolved:
        return resolved
    candidate = (ref or "").strip()
    if len(candidate) == 40 and all(c in "0123456789abcdef" for c in candidate):
        return candidate
    raise ValueError(
        f"cannot resolve git ref {ref!r} to a commit; remote maps are keyed "
        "by full commit SHA — pass the commit SHA or fetch it locally first")


@dataclass(frozen=True)
class MapResolution:
    ripple_map: dict
    notes: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


def _behind_warning(root: str, map_ref: str | None) -> str | None:
    if not map_ref:
        return None
    from rippletest.runtime.sandbox_process import run_process

    dist = run_process(
        ["git", "rev-list", "--count", f"{map_ref}..HEAD"],
        cwd=root, timeout=15)
    if dist.returncode != 0:
        return None
    try:
        behind = int(dist.stdout.strip())
    except ValueError:
        return None
    if behind > 50:
        return (
            f"impact map ref {str(map_ref)[:8]} is {behind} commits "
            "behind HEAD; consider running `ripple record` to refresh."
        )
    return None


def resolve_map(
    root: str,
    *,
    since: str | None = None,
    remote: str | None = None,
    allow_stale: bool = False,
    warn_behind: bool = False,
    decoded_map_cache: dict[tuple[str, int, int], dict] | None = None,
) -> MapResolution:
    """Resolve and validate the impact map from local store or remote."""
    from rippletest.core import resolve, store

    notes: list[str] = []
    warnings: list[str] = []
    local_exists = os.path.exists(store.map_path(root))
    ripple_map: dict | None = None
    local_error: Exception | None = None

    if local_exists:
        try:
            candidate = (
                store.load_map_cached(root, decoded_map_cache)
                if decoded_map_cache is not None
                else store.load_map(root)
            )
            stale_warn = store.validate_map_provenance(
                root, candidate, since=since, allow_stale=allow_stale)
            if stale_warn:
                warnings.append(stale_warn)
            ripple_map = candidate
        except (OSError, RuntimeError, ValueError) as exc:
            local_error = exc

    if ripple_map is None and remote:
        wanted = since or resolve.git_head_sha(root)
        if not wanted:
            raise RuntimeError("cannot resolve ref for remote map pull")
        got, pulled = pull_map_atomic(
            root, remote, wanted, since=since, allow_stale=allow_stale)
        if got and pulled is not None:
            notes.append(f"pulled map from {got}")
            ripple_map = pulled
        else:
            if local_error is not None:
                raise ValueError(
                    f"{local_error} (remote {remote} also has no map for "
                    f"{wanted})"
                ) from local_error
            raise FileNotFoundError(
                f"no map found (remote {remote} has no map for {wanted}). "
                "Run `ripple record` first."
            )

    if ripple_map is None:
        if local_error is not None:
            raise local_error
        raise FileNotFoundError("no map found. Run `ripple record` first.")

    if warn_behind:
        warning = _behind_warning(root, ripple_map.get("ref"))
        if warning:
            warnings.append(warning)

    return MapResolution(
        ripple_map=ripple_map,
        notes=tuple(notes),
        warnings=tuple(warnings),
    )
