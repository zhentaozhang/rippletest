import hashlib
import json
import os
from collections.abc import Iterable

from rippletest.core import provenance
from rippletest.core.resolve import git_head_sha
from rippletest.defaults import RippleError
from rippletest.io import write_json_file
from rippletest.paths import is_within, resolve_path
from rippletest.probe.schema import (  # noqa: F401
    GapKind,
    MutantStatus,
    ProbeArtifact,
    ProbeBranch,
    ProbeCluster,
    ProbeEvaluation,
    ProbeGateMutant,
    ProbeStatement,
    ProbeSummary,
    ProbeUnprobedChange,
)

PROBE_SCHEMA_VERSION = 2


class StaleProbeArtifactError(RippleError):
    pass


# 校验 artifact 的 HEAD、base_ref 是否为精确 commit、dirty 指纹及相关文件
# sha256;任一变化都抛 StaleProbeArtifactError,避免用旧 probe 结果做判断。
def verify_freshness_of_model(
    artifact: ProbeArtifact,
    verify_root: str,
    *,
    check_head: bool = True,
) -> None:
    expected_head = artifact.head_sha
    if check_head:
        if not expected_head:
            raise StaleProbeArtifactError(
                "probe artifact freshness cannot verify HEAD: missing head_sha"
            )
        actual_head = git_head_sha(verify_root)
        if actual_head is None:
            raise StaleProbeArtifactError(
                "probe artifact freshness cannot verify HEAD: not a git repository"
            )
        if actual_head != expected_head:
            raise StaleProbeArtifactError(
                f"probe artifact is stale: HEAD changed "
                f"({expected_head[:8]} -> {actual_head[:8]})"
            )
    resolved_base = provenance.resolve_commit(verify_root, artifact.base_ref)
    if resolved_base is None or resolved_base != artifact.base_ref:
        raise StaleProbeArtifactError(
            f"probe artifact base_ref {artifact.base_ref!r} is not an exact "
            "commit in this repository")
    try:
        _, current_dirty_sha = provenance.git_dirty_state(
            verify_root)
    except (OSError, RuntimeError) as exc:
        raise StaleProbeArtifactError(
            f"probe artifact freshness cannot fingerprint working tree: "
            f"{exc}") from exc
    if current_dirty_sha != artifact.dirty_sha256:
        raise StaleProbeArtifactError(
            "probe artifact is stale: working tree changed since probe")
    # 文件路径先做相对路径/越界校验,再用 realpath 确认仍在仓库内并比对
    # sha256,防止篡改路径或符号链接指向仓库外文件泄露哈希。
    root_real = resolve_path(verify_root)
    for rel, expected in artifact.file_sha256.items():
        norm = os.path.normpath(str(rel).replace("\\", "/")).replace(
            os.sep, "/")
        if (not rel or os.path.isabs(norm) or norm == ".."
                or norm.startswith("../")):
            raise ValueError(f"invalid artifact file path: {rel!r}")
        target = os.path.join(verify_root, *norm.split("/"))
        target_real = resolve_path(target)
        if not is_within(target_real, root_real):
            raise ValueError(f"invalid artifact file path: {rel!r}")
        actual = sha256_file(target)
        if actual != expected:
            raise StaleProbeArtifactError(
                f"probe artifact is stale: {rel} changed")


# 依次校验 checksum、schema 版本、模型结构及文件/HEAD 新鲜度；任何一步失败都
# 抛错拒绝复用，防止使用被篡改或已过期的 probe artifact。
def verify_probe_freshness(
    data: dict | ProbeArtifact,
    verify_root: str,
    *,
    check_head: bool = True,
) -> None:
    raw = (
        data.model_dump(mode="json")
        if isinstance(data, ProbeArtifact)
        else data
    )
    if not isinstance(raw, dict):
        raise ValueError("probe artifact must be a JSON object")
    provenance.validate_checksum(raw, label="probe artifact")
    if raw.get("schema_version") != PROBE_SCHEMA_VERSION:
        raise ValueError(
            f"unsupported probe artifact schema_version: "
            f"{raw.get('schema_version')!r}")
    artifact = (
        data if isinstance(data, ProbeArtifact)
        else ProbeArtifact.model_validate(raw)
    )
    verify_freshness_of_model(
        artifact, verify_root, check_head=check_head)


def sha256_file(path: str) -> str | None:
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def hash_files(root: str, relpaths: Iterable[str]) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for rel in sorted(set(relpaths)):
        digest = sha256_file(os.path.join(root, *rel.split("/")))
        if digest is not None:
            hashes[rel] = digest
    return hashes


# 写入前校验 Pydantic schema;已有合法 sha256 checksum 时保留,
# 否则补上 provenance.with_checksum 供后续 load 校验完整性。
def save_probe_artifact(
    path: str,
    artifact: dict | ProbeArtifact,
) -> str:
    if isinstance(artifact, ProbeArtifact):
        data = artifact.model_dump(mode="json")
    else:
        ProbeArtifact.model_validate(artifact)
        data = dict(artifact)
    checksum = data.get("checksum")
    if not (isinstance(checksum, str)
            and checksum.startswith("sha256:")):
        data = provenance.with_checksum(data)
    return write_json_file(path, data, indent=None)


# 读取后强制校验 JSON 对象、checksum、schema_version 与字段 schema;
# 提供 verify_root 时同时验证 freshness,任一失败直接抛错。
def load_probe_artifact(
    path: str,
    verify_root: str | None = None,
) -> dict:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(
            "probe artifact must be a JSON object")
    provenance.validate_checksum(data, label="probe artifact")
    version = data.get("schema_version")
    if version != PROBE_SCHEMA_VERSION:
        raise ValueError(
            f"unsupported probe artifact schema_version: {version!r}")
    model = ProbeArtifact.model_validate(data)
    if verify_root is not None:
        verify_freshness_of_model(model, verify_root, check_head=True)
    return model.model_dump(mode="json")
