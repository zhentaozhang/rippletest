from dataclasses import dataclass

from rippletest.core import pipeline as core_pipeline
from rippletest.core import provenance
from rippletest.remote import map_store
from rippletest.remote.map_store import MapResolution


@dataclass(frozen=True)
class PreparedRun:
    resolved: MapResolution
    outcome: core_pipeline.RunPlanOutcome


# 在一次 provenance.request_cache() 内解析 map 并规划运行,复用该请求
# 期间的 git ref 解析结果;remote 仅在本地无 map 时作为来源。
def prepare_run(
    root: str,
    request: core_pipeline.RunRequest,
    *,
    remote: str | None = None,
    allow_stale: bool = False,
    decoded_map_cache: dict[tuple[str, int, int], dict] | None = None,
) -> PreparedRun:
    with provenance.request_cache():
        resolved = map_store.resolve_map(
            root,
            since=request.since,
            remote=remote,
            allow_stale=allow_stale,
            decoded_map_cache=decoded_map_cache,
        )
        outcome = core_pipeline.plan_run(root, resolved.ripple_map, request)
    return PreparedRun(resolved=resolved, outcome=outcome)
