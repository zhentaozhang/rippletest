from dataclasses import dataclass
from typing import Any

from rippletest.core import provenance, selection_api
from rippletest.io import write_json_file
from rippletest.probe import artifacts as probe_artifacts
from rippletest.probe import pipeline as probe_pipeline
from rippletest.remote import map_store
from rippletest.runtime.sandbox import (
    EXIT_SANDBOX_IMPORT_LEAK,
    SandboxImportLeakError,
    SandboxWorktree,
)
from rippletest.triage.agent.loop import run_triage_from_artifact
from rippletest.triage.config import DEFAULT_TRIAGE_CONFIG
from rippletest.triage.decision.models import TriageResult


@dataclass(frozen=True)
class AuditOutcome:
    exit_code: int
    probe_outcome: probe_pipeline.ProbeOutcome | None = None
    triage_result: dict | None = None
    setup_error: str | None = None
    triage_error: str | None = None
    skipped_agent_no_key: bool = False


# 先经 TriageResult Pydantic 校验并用 model_dump 规范化 JSON 类型,
# 同时移除旧 checksum;保存时再重新计算 provenance checksum。
def _validated_triage_payload(result: dict) -> dict:
    model = TriageResult.model_validate(result)
    data = model.model_dump(mode="json")
    data.pop("checksum", None)
    return data


def save_triage_result(path: str, result: dict) -> str:
    return write_json_file(
        path, provenance.with_checksum(_validated_triage_payload(result)))


def execute_triage(
    root: str,
    artifact: dict,
    client: Any,
    *,
    out_path: str,
    include_untested_branches: bool = False,
    include_untested_functions: bool = False,
    max_items: int = DEFAULT_TRIAGE_CONFIG.max_items,
    max_steps: int = DEFAULT_TRIAGE_CONFIG.max_steps,
    max_gate_repairs: int = DEFAULT_TRIAGE_CONFIG.max_gate_repairs,
    max_probes: int = DEFAULT_TRIAGE_CONFIG.max_probes,
    max_tokens: int = DEFAULT_TRIAGE_CONFIG.max_tokens,
    patches_dir: str = DEFAULT_TRIAGE_CONFIG.patches_dir,
    intent_file: str | None = None,
    intent_text: str | None = None,
    sandbox_wt: SandboxWorktree | None = None,
    resume: bool = False,
    trace_path: str | None = None,
    triage_workers: int = DEFAULT_TRIAGE_CONFIG.triage_workers,
    skip_freshness_check: bool = False,
) -> dict:
    kwargs: dict[str, Any] = {
        "include_untested_branches": include_untested_branches,
        "include_untested_functions": include_untested_functions,
        "max_items": max_items,
        "max_steps": max_steps,
        "max_gate_repairs": max_gate_repairs,
        "max_probes": max_probes,
        "max_tokens": max_tokens,
        "patches_dir": patches_dir,
        "intent_file": intent_file,
        "intent_text": intent_text,
        "checkpoint_path": out_path,
        "resume": resume,
        "trace_path": trace_path or f"{out_path}.trace.jsonl",
        "triage_workers": triage_workers,
        "write_final_checkpoint": False,
    }
    # 未传入共享 worktree 时自行创建含 dirty 改动的 head sandbox,并在首次
    # triage 前校验 artifact 与当前工作树/HEAD 是否 fresh(可 skip);传入时
    # 由调用方负责生命周期与 freshness。
    if sandbox_wt is None:
        source_rel = artifact.get("source_rel", ".")
        with SandboxWorktree.for_head(
                root, source_rel=source_rel, include_dirty=True) as worktree:
            if not skip_freshness_check:
                probe_artifacts.verify_probe_freshness(
                    artifact, worktree.worktree_root, check_head=True)
            result = run_triage_from_artifact(
                worktree, artifact, client, **kwargs)
    else:
        result = run_triage_from_artifact(
            sandbox_wt, artifact, client, **kwargs)
    data = _validated_triage_payload(result)
    write_json_file(
        out_path, provenance.with_checksum(data), indent=None)
    return data


def execute_audit(
    root: str,
    probe_request: probe_pipeline.ProbeRequest,
    *,
    client: Any,
    no_agent: bool,
    fail_on_survivor: bool,
    triage_out: str,
    triage_kwargs: dict,
) -> AuditOutcome:
    shared_worktree = None
    resolved = None
    ripple_map = None
    try:
        # 需要 agent 且已有 client 时先解析 map 并创建共享 head worktree,
        # 让 probe 与 triage 复用同一快照;setup 失败直接返回 exit 2。
        if not no_agent and client is not None:
            try:
                resolved = map_store.resolve_map(
                    root,
                    since=probe_request.since,
                    remote=probe_request.remote,
                    allow_stale=probe_request.allow_stale,
                    warn_behind=True,
                )
                ripple_map = resolved.ripple_map
                source_rel = selection_api.resolve_source_rel(
                    root, ripple_map, probe_request.source)
                shared_worktree = SandboxWorktree.for_head(
                    root, source_rel=source_rel, include_dirty=True)
            except Exception as exc:  # noqa: BLE001
                return AuditOutcome(exit_code=2, setup_error=str(exc))

        try:
            outcome = probe_pipeline.execute_probe(
                root, probe_request,
                sandbox_wt=shared_worktree, ripple_map=ripple_map)
        except SandboxImportLeakError as exc:
            return AuditOutcome(
                exit_code=EXIT_SANDBOX_IMPORT_LEAK,
                setup_error=f"probe: {exc}",
            )
        if resolved is not None and (resolved.notes or resolved.warnings):
            outcome = probe_pipeline.ProbeOutcome(
                exit_code=outcome.exit_code,
                artifact=outcome.artifact,
                artifact_path=outcome.artifact_path,
                error=outcome.error,
                notes=resolved.notes + outcome.notes,
                warnings=resolved.warnings + outcome.warnings,
            )
        if outcome.artifact is None:
            return AuditOutcome(
                exit_code=outcome.exit_code, probe_outcome=outcome)
        artifact = outcome.artifact
        survived = int(artifact["summary"]["survived"])
        fail_code = 3 if (fail_on_survivor and survived > 0) else 0
        # probe 成功后按 fail_on_survivor 决定退出码 3;no_agent 直接结束,
        # 无 client 时跳过 triage 并标记 skipped_agent_no_key,有 client 则在
        # 共享 worktree 上运行 triage 并写入 triage_out。
        if no_agent:
            return AuditOutcome(exit_code=fail_code, probe_outcome=outcome)
        if client is None:
            return AuditOutcome(
                exit_code=fail_code, probe_outcome=outcome,
                skipped_agent_no_key=True)
        try:
            result = execute_triage(
                root, artifact, client, out_path=triage_out,
                sandbox_wt=shared_worktree, **triage_kwargs)
        except SandboxImportLeakError as exc:
            return AuditOutcome(
                exit_code=EXIT_SANDBOX_IMPORT_LEAK,
                probe_outcome=outcome,
                triage_error=str(exc),
            )
        except (OSError, RuntimeError, ValueError) as exc:
            return AuditOutcome(
                exit_code=2, probe_outcome=outcome, triage_error=str(exc))
        return AuditOutcome(
            exit_code=fail_code, probe_outcome=outcome, triage_result=result)
    finally:
        if shared_worktree is not None:
            shared_worktree.close()
