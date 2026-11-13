#!/usr/bin/env python3
"""Reproduce the deterministic benchmark artifacts in bench/results/."""

import argparse
import json
import os
import subprocess
import sys
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CASES = os.path.join(HERE, "corpus", "cases")
RESULTS = os.path.join(HERE, "results")


def _run(cmd: list[str]) -> None:
    print("+", " ".join(cmd), flush=True)
    proc = subprocess.run(cmd, cwd=ROOT, check=False)
    if proc.returncode != 0:
        raise SystemExit(proc.returncode)


def _load_cases(name: str) -> list[dict[str, Any]]:
    path = os.path.join(CASES, name)
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


# 对 selection/probe/replay manifest 中缺失的 base/head,依次尝试
# fetch --depth 1 和完整 fetch origin;失败则保持缺失交由后续步骤报错。
def _ensure_manifest_commits() -> None:
    for name in (
        "selection_function_only.jsonl",
        "selection_rule_coverage.jsonl",
        "probe_manifest.jsonl",
        "replay_manifest.jsonl",
    ):
        for case in _load_cases(name):
            repo = case.get("repo")
            if not isinstance(repo, str):
                continue
            repo_path = os.path.abspath(os.path.join(CASES, repo))
            if not os.path.isdir(os.path.join(repo_path, ".git")):
                continue
            for ref in (case.get("base"), case.get("head")):
                if not isinstance(ref, str) or not ref:
                    continue
                ok = subprocess.run(
                    ["git", "-C", repo_path, "cat-file", "-e",
                     f"{ref}^{{commit}}"],
                    capture_output=True, check=False)
                if ok.returncode == 0:
                    continue
                for args in (
                    ["fetch", "--depth", "1", "origin", ref],
                    ["fetch", "origin", ref],
                ):
                    subprocess.run(
                        ["git", "-C", repo_path, *args],
                        capture_output=True, check=False)
                    if subprocess.run(
                        ["git", "-C", repo_path, "cat-file", "-e",
                         f"{ref}^{{commit}}"],
                        capture_output=True, check=False).returncode == 0:
                        break


# safety 与 rule manifest 合并为 selection_rule_coverage.jsonl 供选择基准使用。
def _combine_rule_coverage() -> None:
    rows = _load_cases("safety_manifest.jsonl") + _load_cases(
        "rule_manifest.jsonl")
    path = os.path.join(CASES, "selection_rule_coverage.jsonl")
    with open(path, "w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"[combine] wrote {len(rows)} cases -> {path}")


# 按固定顺序重生成语料 manifest、运行 selection/probe/replay 基准并写入
# bench/results/,可用 --skip-bootstrap 跳过仓库初始化。
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-bootstrap", action="store_true")
    parser.add_argument("--jobs", type=int, default=4)
    args = parser.parse_args(argv)
    py = sys.executable
    if not args.skip_bootstrap:
        _run([py, "bench/corpus/bootstrap.py"])
    _run([py, "bench/corpus/make_rule_cases.py"])
    _run([
        py, "bench/corpus/make_safety_cases.py", "--verify",
        "--out", os.path.join(CASES, "safety_manifest.jsonl"),
        "--patch-dir", os.path.join(CASES, "patches"),
    ])
    _combine_rule_coverage()
    _ensure_manifest_commits()
    os.makedirs(RESULTS, exist_ok=True)
    selection = os.path.join(HERE, "selection", "run_selection_eval.py")
    for manifest, stem in (
        ("selection_function_only.jsonl", "selection_function_only"),
        ("selection_rule_coverage.jsonl", "selection_rule_coverage"),
    ):
        _run([
            py, selection,
            "--manifest", os.path.join(CASES, manifest),
            "--out", os.path.join(RESULTS, f"{stem}.jsonl"),
            "--report", os.path.join(RESULTS, f"{stem}.md"),
            "--summary-json", os.path.join(RESULTS, f"{stem}.json"),
            "--jobs", str(args.jobs),
        ])
    _run([
        py, "bench/probe/run_probe_eval.py",
        "--manifest", os.path.join(CASES, "probe_manifest.jsonl"),
        "--out", os.path.join(RESULTS, "probe.jsonl"),
        "--report", os.path.join(RESULTS, "probe.md"),
        "--summary-json", os.path.join(RESULTS, "probe.json"),
        "--artifacts-dir", os.path.join(
            HERE, "corpus", "generated", "probe_artifacts"),
        "--jobs", str(args.jobs),
        "--oracle-sample", "8",
    ])
    _run([
        py, "-m", "rippletest", "eval", "replay",
        "--manifest", os.path.join(CASES, "replay_manifest.jsonl"),
        "--out", os.path.join(RESULTS, "replay.jsonl"),
        "--report", os.path.join(RESULTS, "replay.md"),
        "--sample-survivors", os.path.join(
            RESULTS, "replay_survivors.jsonl"),
        "--verify-full-suite-sample", "20",
        "--verify-survivor-fn-sample", "5",
        "--workers", str(args.jobs),
    ])
    print("reproduced deterministic benchmark reports in bench/results/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
