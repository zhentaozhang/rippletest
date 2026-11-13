#!/usr/bin/env python3
"""Deterministic probe benchmark for rippletest (Track B).

For each manifest row (repo, base, head):
  1. record a base map in an isolated worktree
  2. copy that map into a head worktree
  3. run deterministic `ripple probe` with fixed budget settings
  4. write one JSONL row with probe summary, wall time and artifact hash

No LLM, human labeling or network access is required.
"""

import argparse
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from bench.common import (  # noqa: E402
    add_worktree,
    append_row,
    base_env,
    load_done,
    load_manifest,
    percentile,
    record_base,
    remove_worktree,
    resolve_commit,
)
from rippletest.defaults import (  # noqa: E402
    PROBE_DEFAULT_CONFIRM_KILLS,
    PROBE_DEFAULT_MAX_MUTANTS,
    PROBE_DEFAULT_MAX_TESTS_PER_MUTANT,
    PROBE_DEFAULT_OPERATOR_TIER,
    PROBE_DEFAULT_PER_MUTANT_TIMEOUT,
    PROBE_DEFAULT_TIME_BUDGET,
    PROBE_DEFAULT_WORKERS,
)
from rippletest.runtime.file_edit import (  # noqa: E402
    replace_span,
    replaced_file,
)
from rippletest.runtime.sandbox_process import failed_nodeids  # noqa: E402

# 复制到基准结果行的稳定 summary 字段白名单。
_PROBE_SUMMARY_KEYS = (
    "total_candidates",
    "invalid_syntax_dropped",
    "evaluated_mutants",
    "killed",
    "survived",
    "inconclusive_test_cap",
    "inconclusive_timeout",
    "inconclusive_error",
    "skipped_budget",
    "evaluated_fraction",
    "conditional_kill_rate",
    "strict_kill_rate",
    "inconclusive_rate",
    "head_run_sec",
    "probe_only_sec",
)


# 由 case 覆盖默认预算参数生成 probe 命令;workers_override 优先于 case,
# 可选 source/path 仅在配置时传递。
def _probe_command(
    *,
    out_path: str,
    case: dict[str, Any],
    workers_override: int | None,
    python_executable: str,
) -> list[str]:
    cmd = [
        python_executable,
        "-m",
        "rippletest",
        "probe",
        "--out",
        out_path,
        "--operator-tier",
        str(case.get("operator_tier", PROBE_DEFAULT_OPERATOR_TIER)),
        "--max-mutants",
        str(case.get("max_mutants", PROBE_DEFAULT_MAX_MUTANTS)),
        "--max-tests-per-mutant",
        str(case.get("max_tests_per_mutant",
                     PROBE_DEFAULT_MAX_TESTS_PER_MUTANT)),
        "--per-mutant-timeout",
        str(case.get("per_mutant_timeout",
                     PROBE_DEFAULT_PER_MUTANT_TIMEOUT)),
        "--time-budget",
        str(case.get("time_budget", PROBE_DEFAULT_TIME_BUDGET)),
        "--workers",
        str(workers_override if workers_override is not None
            else case.get("workers", PROBE_DEFAULT_WORKERS)),
    ]
    if case.get("confirm_kills", PROBE_DEFAULT_CONFIRM_KILLS):
        cmd.append("--confirm-kills")
    if case.get("source_rel"):
        cmd.extend(["--source", str(case["source_rel"])])
    if case.get("path"):
        cmd.extend(["--path", str(case["path"])])
    return cmd


def _oracle_check(
    head_wt: str,
    artifact: dict[str, Any],
    *,
    python_executable: str,
    pythonpath: list[str],
    env_extra: dict[str, str],
    sample_count: int,
) -> tuple[int, int]:
    # 从 survived 且带 mut_b64 的 evaluation 中确定性等距抽样;先跑未变异
    # 完整套件作为基线,再用 replaced_file 临时替换单文件逐个应用变异,
    # 若完整套件新增失败即判定 probe 漏杀(oracle miss)。
    """Cross-check survived mutants against the full test suite.

    Returns ``(checked, missed)`` where a missed survivor is a mutant the
    probe called survived but the full suite kills.
    """
    if sample_count <= 0:
        return 0, 0
    pool: list[tuple[str, str, dict[str, Any]]] = []
    for cluster in artifact.get("clusters", []) or []:
        if not isinstance(cluster, dict):
            continue
        cluster_id = str(cluster.get("cluster_id") or "")
        for evaluation in cluster.get("evaluations", []) or []:
            if (isinstance(evaluation, dict)
                    and evaluation.get("status") == "survived"
                    and "mut_b64" in evaluation):
                pool.append((
                    f"{cluster_id}:{evaluation.get('mutant_id', '')}",
                    str(cluster.get("path") or ""),
                    evaluation,
                ))
    if not pool:
        return 0, 0
    pool.sort(key=lambda item: item[0])
    if sample_count >= len(pool):
        chosen = pool
    else:
        chosen = [
            pool[round(i * (len(pool) - 1) / max(1, sample_count - 1))]
            for i in range(sample_count)
        ]
        chosen = sorted({item[0]: item for item in chosen}.values(),
                        key=lambda item: item[0])
    env = base_env(extra_pythonpath=list(pythonpath), env_extra=env_extra)
    timeout = 300.0
    try:
        baseline = subprocess.run(
            [python_executable, "-m", "pytest", "-q", "--tb=no"],
            cwd=head_wt, env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return 0, 0
    if baseline.returncode not in (0, 1):
        return 0, 0
    baseline_failures = failed_nodeids(
        (baseline.stdout or "") + "\n" + (baseline.stderr or ""))
    checked = 0
    missed = 0
    for _, rel_path, evaluation in chosen:
        target = os.path.join(head_wt, *rel_path.split("/"))
        try:
            with open(target, "rb") as handle:
                raw = handle.read()
            mutated = replace_span(
                raw, int(evaluation["byte_start"]),
                int(evaluation["byte_end"]),
                base64.b64decode(evaluation["mut_b64"]))
            with replaced_file(target, mutated):
                proc = subprocess.run(
                    [python_executable, "-m", "pytest", "-q", "--tb=no"],
                    cwd=head_wt, env=env, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=timeout,
                    check=False)
        except (OSError, ValueError, KeyError,
                subprocess.SubprocessError):
            continue
        if proc.returncode not in (0, 1):
            continue
        checked += 1
        failures = failed_nodeids(
            (proc.stdout or "") + "\n" + (proc.stderr or ""))
        if failures - baseline_failures:
            missed += 1
    return checked, missed


# 单个 probe 基准用例:在 base worktree 记录 map,复制到 head worktree
# 后运行 probe,校验产物并可选保存原始 artifact、执行 oracle 抽查;
# finally 清理所有临时 worktree。
def _case_row(
    case: dict[str, Any],
    *,
    base_sha: str,
    head_sha: str,
    repo: str,
    timeout: float,
    artifacts_dir: str | None,
    workers_override: int | None,
    oracle_sample: int = 0,
) -> dict[str, Any]:
    work_root = tempfile.mkdtemp(prefix="ripple-probe-bench-")
    base_wt = os.path.join(work_root, "base")
    head_wt = os.path.join(work_root, "head")
    added: list[str] = []
    row: dict[str, Any] = {
        "case_id": case["case_id"],
        "repo": repo,
        "base": base_sha,
        "head": head_sha,
        "category": case.get("category", "unknown"),
        "origin": case.get("origin", "real"),
        "status": "error",
        "error": None,
    }
    case_timeout = float(case.get("timeout", timeout))
    try:
        pythonpath = case.get("pythonpath") or []
        if not isinstance(pythonpath, list):
            pythonpath = [str(pythonpath)]
        python_executable = str(case.get("python") or sys.executable)
        env_extra = case.get("env") or {}
        if not isinstance(env_extra, dict):
            env_extra = {}
        env_extra = {
            str(key): str(value) for key, value in env_extra.items()
        }
        add_worktree(repo, base_wt, base_sha)
        added.append(base_wt)
        record_rc, record_sec, record_out = record_base(
            base_wt, source_rel=case.get("source_rel"), timeout=case_timeout,
            pythonpath=pythonpath,
            python_executable=python_executable,
            env_extra=env_extra)
        row["record_returncode"] = record_rc
        row["record_sec"] = round(record_sec, 4)
        map_path = os.path.join(base_wt, ".ripple", "map.json")
        if record_rc != 0 or not os.path.isfile(map_path):
            row["status"] = "base_record_failed"
            row["error"] = record_out[-500:] or None
            return row
        row["map_bytes"] = os.path.getsize(map_path)

        add_worktree(repo, head_wt, head_sha)
        added.append(head_wt)
        # 把 base 记录出的 map 注入 head worktree 的 .ripple 目录供 probe 使用。
        target_map_dir = os.path.join(head_wt, ".ripple")
        os.makedirs(target_map_dir, exist_ok=True)
        shutil.copyfile(map_path, os.path.join(target_map_dir, "map.json"))

        out_path = os.path.join(work_root, "probe.json")
        cmd = _probe_command(
            out_path=out_path,
            case=case,
            workers_override=workers_override,
            python_executable=python_executable,
        )
        env = base_env(
            extra_pythonpath=[*pythonpath, REPO_ROOT],
            env_extra=env_extra,
        )
        start = time.perf_counter()
        try:
            proc = subprocess.run(
                cmd,
                cwd=head_wt,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=case_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            row["probe_wall_sec"] = round(time.perf_counter() - start, 4)
            row["status"] = "timeout"
            row["error"] = "probe timed out"
            return row
        row["probe_wall_sec"] = round(time.perf_counter() - start, 4)
        row["probe_returncode"] = proc.returncode
        if proc.returncode != 0 or not os.path.isfile(out_path):
            row["status"] = "probe_failed"
            output = proc.stdout + proc.stderr
            row["error"] = (output[:1500] + "\n...\n" + output[-1500:]
                            if len(output) > 3000 else output)
            return row
        with open(out_path, "rb") as handle:
            raw = handle.read()
        artifact = json.loads(raw.decode("utf-8"))
        summary = artifact.get("summary")
        if not isinstance(summary, dict):
            row["status"] = "probe_failed"
            row["error"] = "probe artifact has no summary"
            return row
        stats = {
            key: summary[key] for key in _PROBE_SUMMARY_KEYS
            if key in summary
        }
        row["summary"] = stats
        # 记录原始 artifact 字节数、sha256 以及各类 cluster 数量,便于对比。
        row["artifact_bytes"] = len(raw)
        row["artifact_sha256"] = hashlib.sha256(raw).hexdigest()
        row["clusters"] = len(artifact.get("clusters", []) or [])
        row["unexecuted_branches"] = len(
            artifact.get("unexecuted_branch_in_tested_func", []) or [])
        row["unexecuted_functions"] = len(
            artifact.get("unexecuted_function", []) or [])
        if artifacts_dir:
            os.makedirs(artifacts_dir, exist_ok=True)
            artifact_path = os.path.join(
                artifacts_dir, f"{case['case_id']}.probe.json")
            with open(artifact_path, "wb") as handle:
                handle.write(raw)
            row["artifact_path"] = artifact_path
        checked, missed = _oracle_check(
            head_wt, artifact,
            python_executable=python_executable,
            pythonpath=pythonpath,
            env_extra=env_extra,
            sample_count=oracle_sample,
        )
        row["oracle_checked"] = checked
        row["oracle_missed"] = missed
        row["status"] = "ok"
        return row
    except subprocess.TimeoutExpired:
        row["status"] = "timeout"
        row["error"] = "git worktree operation timed out"
        return row
    except Exception as exc:  # noqa: BLE001
        row["error"] = f"{type(exc).__name__}: {exc}"
        return row
    finally:
        for path in reversed(added):
            remove_worktree(repo, path)
        shutil.rmtree(work_root, ignore_errors=True)


# 仅 status=="ok" 的行进入汇总统计;conditional kill rate 以 killed+survived
# 为分母,strict kill rate 以 evaluated 为分母,oracle 比率按抽查总数计算。
def _summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ok_rows = [row for row in rows if row.get("status") == "ok"]
    def _field(row: dict[str, Any], key: str) -> float:
        return float((row.get("summary") or {}).get(key, 0.0) or 0.0)
    probe_only = [_field(row, "probe_only_sec") for row in ok_rows]
    head_run = [_field(row, "head_run_sec") for row in ok_rows]
    wall = [
        float(row["probe_wall_sec"]) for row in ok_rows
        if row.get("probe_wall_sec") is not None]
    total_evaluated = int(sum(_field(row, "evaluated_mutants") for row in ok_rows))
    total_killed = int(sum(_field(row, "killed") for row in ok_rows))
    total_survived = int(sum(_field(row, "survived") for row in ok_rows))
    total_candidates = int(sum(_field(row, "total_candidates") for row in ok_rows))
    decided = total_killed + total_survived
    total_evaluated = max(0, total_evaluated)
    oracle_checked = sum(
        int(row.get("oracle_checked", 0) or 0) for row in rows)
    oracle_missed = sum(
        int(row.get("oracle_missed", 0) or 0) for row in rows)
    total_inconclusive = int(sum(
        _field(row, "inconclusive_test_cap")
        + _field(row, "inconclusive_timeout")
        + _field(row, "inconclusive_error") for row in ok_rows))
    total_skipped = int(sum(_field(row, "skipped_budget") for row in ok_rows))
    summary: dict[str, Any] = {
        "cases": len(rows),
        "ok_cases": len(ok_rows),
        "error_cases": len(rows) - len(ok_rows),
        "total_candidates": total_candidates,
        "total_evaluated": total_evaluated,
        "total_killed": total_killed,
        "total_survived": total_survived,
        "conditional_kill_rate": (
            round(total_killed / decided, 4) if decided else 0.0),
        "strict_kill_rate": (
            round(total_killed / total_evaluated, 4)
            if total_evaluated else 0.0),
        "evaluated_fraction": (
            round(total_evaluated / total_candidates, 4)
            if total_candidates else 0.0),
        "total_inconclusive": total_inconclusive,
        "total_skipped_budget": total_skipped,
        "oracle_checked": oracle_checked,
        "oracle_missed": oracle_missed,
        "oracle_mismatch_rate": (
            round(oracle_missed / oracle_checked, 4)
            if oracle_checked else 0.0),
        "probe_only_sec_p50": round(percentile(probe_only, 50), 4),
        "probe_only_sec_p95": round(percentile(probe_only, 95), 4),
        "head_run_sec_p50": round(percentile(head_run, 50), 4),
        "head_run_sec_p95": round(percentile(head_run, 95), 4),
        "probe_wall_sec_p50": round(percentile(wall, 50), 4),
        "probe_wall_sec_p95": round(percentile(wall, 95), 4),
        "by_category": {},
        "by_status": {},
    }
    for row in rows:
        status = str(row.get("status", "error"))
        summary["by_status"][status] = summary["by_status"].get(status, 0) + 1
        category = str(row.get("category", "unknown"))
        bucket = summary["by_category"].setdefault(category, {
            "cases": 0,
            "evaluated_mutants": 0,
            "killed": 0,
            "survived": 0,
            "probe_only_sec": [],
        })
        bucket["cases"] += 1
        if row.get("status") != "ok":
            continue
        bucket["evaluated_mutants"] += int(_field(row, "evaluated_mutants"))
        bucket["killed"] += int(_field(row, "killed"))
        bucket["survived"] += int(_field(row, "survived"))
        bucket["probe_only_sec"].append(_field(row, "probe_only_sec"))
    for bucket in summary["by_category"].values():
        times = bucket.pop("probe_only_sec")
        bucket["probe_only_sec_p50"] = round(percentile(times, 50), 4)
    return summary


def _render_report(summary: dict[str, Any]) -> str:
    lines = [
        "# Probe benchmark summary",
        "",
        f"- cases: {summary['cases']}",
        f"- ok cases: {summary['ok_cases']}",
        f"- error cases: {summary['error_cases']}",
        f"- candidates: {summary['total_candidates']}",
        f"- evaluated mutants: {summary['total_evaluated']}",
        f"- killed: {summary['total_killed']}",
        f"- survived: {summary['total_survived']}",
        f"- conditional kill rate: {summary['conditional_kill_rate']}",
        f"- strict kill rate: {summary['strict_kill_rate']}",
        f"- evaluated fraction: {summary['evaluated_fraction']}",
        f"- inconclusive: {summary['total_inconclusive']}",
        f"- skipped by budget: {summary['total_skipped_budget']}",
        f"- oracle checked/missed: {summary['oracle_checked']} / "
        f"{summary['oracle_missed']} "
        f"(mismatch rate {summary['oracle_mismatch_rate']})",
        f"- probe only sec p50/p95: {summary['probe_only_sec_p50']} / "
        f"{summary['probe_only_sec_p95']}",
        f"- head run sec p50/p95: {summary['head_run_sec_p50']} / "
        f"{summary['head_run_sec_p95']}",
        f"- probe wall sec p50/p95: {summary['probe_wall_sec_p50']} / "
        f"{summary['probe_wall_sec_p95']}",
        "",
        "## By category",
        "",
        "| category | cases | evaluated | killed | survived | probe p50 sec |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for category, bucket in sorted(summary["by_category"].items()):
        lines.append(
            f"| {category} | {bucket['cases']} | "
            f"{bucket['evaluated_mutants']} | {bucket['killed']} | "
            f"{bucket['survived']} | {bucket['probe_only_sec_p50']} |")
    lines.extend([
        "",
        "## By status",
        "",
        "| status | count |",
        "|---|---:|",
    ])
    for status, count in sorted(summary["by_status"].items()):
        lines.append(f"| {status} | {count} |")
    lines.append("")
    return "\n".join(lines)


# 并发执行 manifest 用例并持锁追加 JSONL 结果;resume 跳过已完成 case_id,
# 非 resume 模式先删除旧输出。
def run_manifest(
    manifest_path: str,
    out_path: str,
    *,
    jobs: int = 2,
    resume: bool = False,
    timeout: float = 900.0,
    artifacts_dir: str | None = None,
    workers: int | None = None,
    oracle_sample: int = 0,
) -> list[dict[str, Any]]:
    cases = load_manifest(manifest_path)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    done = load_done(out_path) if resume else set()
    if not resume and os.path.exists(out_path):
        os.remove(out_path)
    pending = [
        case for case in cases if str(case["case_id"]) not in done]
    write_lock = threading.Lock()

    # 单个 case 异常也落一条 status=error 行,保证并发评测不因个别仓库/ref 失败中断。
    def _execute(case: dict[str, Any]) -> dict[str, Any]:
        try:
            repo = str(case["repo"])
            if not os.path.isdir(repo):
                raise ValueError(f"repo does not exist: {repo}")
            base_sha = resolve_commit(repo, str(case["base"]))
            head_sha = resolve_commit(repo, str(case["head"]))
            row = _case_row(
                case,
                base_sha=base_sha,
                head_sha=head_sha,
                repo=repo,
                timeout=timeout,
                artifacts_dir=artifacts_dir,
                workers_override=workers,
                oracle_sample=oracle_sample,
            )
        except Exception as exc:  # noqa: BLE001
            row = {
                "case_id": case["case_id"],
                "repo": case.get("repo"),
                "base": case.get("base"),
                "head": case.get("head"),
                "category": case.get("category", "unknown"),
                "origin": case.get("origin", "real"),
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
            }
        append_row(out_path, row, write_lock)
        return row

    if pending:
        with ThreadPoolExecutor(max_workers=max(1, int(jobs))) as pool:
            futures = [pool.submit(_execute, case) for case in pending]
            for future in as_completed(futures):
                future.result()

    if resume and os.path.isfile(out_path):
        with open(out_path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]
    with open(out_path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--report", help="optional markdown summary path")
    parser.add_argument("--summary-json", help="optional JSON summary path")
    parser.add_argument("--artifacts-dir", help="optional probe artifact copy dir")
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--workers", type=int, default=None,
                        help="override probe --workers for every case")
    parser.add_argument("--timeout", type=float, default=900.0)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument(
        "--oracle-sample", type=int, default=0,
        help="cross-check up to N survived mutants against full pytest")
    args = parser.parse_args(argv)

    rows = run_manifest(
        args.manifest,
        args.out,
        jobs=args.jobs,
        resume=args.resume,
        timeout=args.timeout,
        artifacts_dir=args.artifacts_dir,
        workers=args.workers,
        oracle_sample=args.oracle_sample,
    )
    summary = _summarize(rows)
    if args.report:
        with open(args.report, "w", encoding="utf-8") as handle:
            handle.write(_render_report(summary))
    if args.summary_json:
        with open(args.summary_json, "w", encoding="utf-8") as handle:
            json.dump(summary, handle, indent=1, ensure_ascii=False)
            handle.write("\n")
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0 if summary["error_cases"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
