from dataclasses import dataclass

from rippletest.core import provenance, selection_api
from rippletest.probe import artifact_builder, execution
from rippletest.probe.budget import ProbeBudget
from rippletest.remote import map_store
from rippletest.runtime import sandbox


@dataclass(frozen=True)
class ProbeRequest:
    path: str | None
    since: str | None
    source: str | None
    remote: str | None
    out: str
    budget: ProbeBudget
    allow_stale: bool = False
    decoded_map_cache: dict[tuple[str, int, int], dict] | None = None


@dataclass(frozen=True)
class ProbeOutcome:
    exit_code: int
    artifact: dict | None = None
    artifact_path: str | None = None
    error: str | None = None
    notes: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


def execute_probe(
    root: str,
    request: ProbeRequest,
    *,
    sandbox_wt: sandbox.SandboxWorktree | None = None,
    ripple_map: dict | None = None,
) -> ProbeOutcome:
    notes: list[str] = []
    warnings: list[str] = []
    if ripple_map is None:
        try:
            resolved = map_store.resolve_map(
                root,
                since=request.since,
                remote=request.remote,
                allow_stale=request.allow_stale,
                warn_behind=True,
                decoded_map_cache=request.decoded_map_cache,
            )
        except FileNotFoundError as exc:
            return ProbeOutcome(exit_code=2, error=str(exc))
        except Exception as exc:  # noqa: BLE001
            prefix = "remote map: " if request.remote else "probe: "
            return ProbeOutcome(exit_code=2, error=f"{prefix}{exc}")
        ripple_map = resolved.ripple_map
        notes.extend(resolved.notes)
        warnings.extend(resolved.warnings)
    ref = provenance.resolve_diff_ref(ripple_map, request.since)
    # 允许外部传入已构建的 worktree/ripple_map 以复用;
    # 未传入时自行解析 local/remote map 并创建含 dirty 改动的 head sandbox,
    # 结束时只关闭自己创建的 worktree。
    owns_sandbox = sandbox_wt is None
    worktree = sandbox_wt
    try:
        source_rel = selection_api.resolve_source_rel(
            root, ripple_map, request.source)
        if worktree is None:
            worktree = sandbox.SandboxWorktree.for_head(
                root, source_rel=source_rel, include_dirty=True)
        selection = execution.select_probe_tests(
            worktree, ripple_map, ref, path=request.path, source=request.source)
        for path in sorted(selection.broken):
            warnings.append(
                f"pytest could not collect {path}; running it so the error "
                "is reported.")
        source_rel = selection.plan.source_rel
        warnings.extend(selection.plan.warnings)
        notes.extend(selection.plan.notes)
        result = execution.execute_probe_snapshot(
            worktree, ref, ripple_map, selection=selection,
            source_rel=source_rel, budget=request.budget)
        if result.artifact is None:
            return ProbeOutcome(
                exit_code=result.exit_code, error=result.error,
                notes=tuple(notes), warnings=tuple(warnings))
        artifact = result.artifact
    except sandbox.SandboxImportLeakError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        return ProbeOutcome(
            exit_code=2, error=f"probe: {exc}",
            notes=tuple(notes), warnings=tuple(warnings))
    finally:
        if owns_sandbox and worktree is not None:
            worktree.close()
    # artifact 写盘失败时不能返回成功结果,错误信息附带路径异常。
    try:
        artifact_builder.save_probe_artifact(request.out, artifact)
    except OSError as exc:
        return ProbeOutcome(
            exit_code=2, error=f"probe: could not write artifact: {exc}",
            notes=tuple(notes), warnings=tuple(warnings))
    return ProbeOutcome(
        exit_code=0, artifact=artifact, artifact_path=request.out,
        notes=tuple(notes), warnings=tuple(warnings))
