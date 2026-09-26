"""Resume state and manifest execution helpers for eval harnesses."""

import os
import tempfile
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from rippletest.core import provenance
from rippletest.eval.jsonl import append_jsonl, read_jsonl, reset_jsonl
from rippletest.eval.manifest import expand_manifest
from rippletest.triage.agent.prompts import PROMPT_VERSION

RESUME_FINGERPRINT_KEY = "resume_fingerprint"
EVAL_SCHEMA_VERSION = 1


def resume_fingerprint(
    kind: str,
    cases: list[dict],
    *,
    config: dict,
    client: Any = None,
) -> str:
    # 指纹绑定 kind、schema、展开后的 cases 和配置;有 client 时再绑定模型与
    # prompt 版本。任一变化都会让旧 JSONL 行失效,避免跨模型/参数误复用。
    payload: dict[str, Any] = {
        "kind": kind,
        "schema_version": EVAL_SCHEMA_VERSION,
        "cases": cases,
        "config": config,
    }
    if client is not None:
        payload["model"] = getattr(client, "model", "fake")
        payload["prompt_version"] = PROMPT_VERSION
    return provenance.canonical_sha256(payload)


def expand_manifest_cases(rows: list[dict], manifest_path: str) -> list[dict]:
    return expand_manifest(
        rows, manifest_dir=os.path.dirname(os.path.abspath(manifest_path)))


def load_resume_rows(
    out_path: str,
    *,
    resume: bool,
    fingerprint: str,
    key_fn: Callable[[dict], Any],
) -> dict[str, dict[Any, dict]]:
    existing: dict[str, dict[Any, dict]] = {}
    # 非 resume 直接清空输出;resume 只保留 case_id 可复用且指纹匹配的行,
    # 同一 case 多行按 key_fn 去重保留最后一条。
    if not resume:
        reset_jsonl(out_path)
        return existing
    for row in read_jsonl(out_path):
        case_id = row.get("case_id")
        if (case_id is not None and row_reusable(row)
                and row_matches_fingerprint(row, fingerprint)):
            existing.setdefault(str(case_id), {})[key_fn(row)] = row
    return existing


def stamp_resume_fingerprint(row: dict, fingerprint: str) -> dict:
    stamped = dict(row)
    stamped[RESUME_FINGERPRINT_KEY] = fingerprint
    return stamped


def row_matches_fingerprint(row: dict, fingerprint: str) -> bool:
    return row.get(RESUME_FINGERPRINT_KEY) == fingerprint


def row_reusable(row: dict) -> bool:
    # 执行未完成/受污染的行不能复用:error、commit_error 或 sandbox_leak
    # 都需要重跑,而不是当作已完成结果。
    return not (
        row.get("commit_error")
        or row.get("sandbox_leak")
        or row.get("error")
    )


def prepare_resume_state(
    cases: list[dict],
    *,
    out_path: str | None,
    kind: str,
    config: dict,
    client: Any = None,
    resume: bool = False,
    key_fn: Callable[[dict], Any],
) -> tuple[str, dict[str, dict[Any, dict]]]:
    fingerprint = resume_fingerprint(
        kind, cases, config=config, client=client)
    if out_path is None:
        return fingerprint, {}
    return fingerprint, load_resume_rows(
        out_path, resume=resume, fingerprint=fingerprint, key_fn=key_fn)


def prepare_manifest_run(
    rows: list[dict],
    manifest_path: str,
    out_path: str,
    *,
    kind: str,
    config: dict,
    client: Any = None,
    resume: bool = False,
    key_fn: Callable[[dict], Any],
) -> tuple[list[dict], str, dict[str, dict[Any, dict]]]:
    cases = expand_manifest_cases(rows, manifest_path)
    fingerprint, existing = prepare_resume_state(
        cases, out_path=out_path, kind=kind, config=config,
        client=client, resume=resume, key_fn=key_fn)
    return cases, fingerprint, existing


# jobs<=1 或只有单 case 时顺序执行；并发时按输入顺序提交并逐个等待 future，
# 任一 worker 抛异常都会在此向上传播。
def run_manifest_cases(
    cases: Sequence[dict],
    worker_fn: Callable[[int, dict], None],
    *,
    jobs: int = 1,
) -> None:
    max_workers = max(1, int(jobs))
    if max_workers == 1 or len(cases) <= 1:
        for idx, case in enumerate(cases):
            worker_fn(idx, case)
        return
    with ThreadPoolExecutor(
            max_workers=min(max_workers, len(cases))) as exc:
        futs = [
            exc.submit(worker_fn, idx, case)
            for idx, case in enumerate(cases)
        ]
        for fut in futs:
            fut.result()


# 并发执行 manifest cases:命中已有结果时直接复用,否则执行后在锁内追加
# progress JSONL,并按原 case 顺序返回每个 case 的结果行。
def run_manifest_resumable(
    cases: Sequence[dict],
    *,
    progress_path: str | None,
    fingerprint: str,
    existing_by_case: dict[str, dict[Any, dict]],
    jobs: int,
    cached_rows: Callable[[dict, dict[Any, dict] | None], list[dict] | None],
    execute_case: Callable[[int, dict, str], list[dict]],
    tmp_prefix: str | None = None,
) -> list[list[dict]]:
    results_by_idx: list[list[dict] | None] = [None] * len(cases)
    lock = threading.Lock()

    def _run_one(idx: int, case: dict, tmp: str) -> None:
        case_id = str(case.get("case_id", ""))
        cached = cached_rows(case, existing_by_case.get(case_id))
        if cached is not None:
            results_by_idx[idx] = list(cached)
            return
        rows = [
            stamp_resume_fingerprint(row, fingerprint)
            for row in execute_case(idx, case, tmp)
        ]
        results_by_idx[idx] = rows
        if progress_path:
            with lock:
                append_jsonl(progress_path, rows)

    if tmp_prefix:
        with tempfile.TemporaryDirectory(prefix=tmp_prefix) as tmp:
            run_manifest_cases(
                cases, lambda idx, case: _run_one(idx, case, tmp),
                jobs=jobs)
    else:
        run_manifest_cases(
            cases, lambda idx, case: _run_one(idx, case, ""),
            jobs=jobs)
    return [rows for rows in results_by_idx if rows is not None]
