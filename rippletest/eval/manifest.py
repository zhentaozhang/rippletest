import os
from itertools import pairwise

from rippletest.eval.jsonl import read_jsonl
from rippletest.paths import normalize_relpath


def clean_source_rel(source: str | None) -> str:
    return normalize_relpath(source, default=".")


# strict 读取 JSONL,文件/JSON/行格式错误转 ValueError 并附带 manifest
# 路径;空 manifest 也直接报错。
def load_manifest(path: str) -> list[dict]:
    try:
        rows = read_jsonl(path, strict=True)
    except OSError as exc:
        raise ValueError(f"cannot read manifest {path}: {exc}") from exc
    if not rows:
        raise ValueError("manifest is empty")
    return rows


# 把 manifest 行展开为 case:repo 相对路径按 manifest 所在目录解析并校验
# 存在;公共配置/labels 继承;有 commits 时按相邻提交逐一展开 case_id#n,
# 否则用 base/head 生成单 case,重复 case_id 直接拒绝。
def expand_manifest(rows: list[dict],
                    manifest_dir: str | None = None) -> list[dict]:
    cases: list[dict] = []
    for idx, row in enumerate(rows):
        repo = row.get("repo")
        if not repo:
            raise ValueError(f"manifest row {idx + 1} missing repo")
        if not os.path.isabs(repo):
            repo = os.path.join(manifest_dir or os.getcwd(), repo)
        repo = os.path.abspath(repo)
        if not os.path.isdir(repo):
            raise ValueError(f"repo does not exist: {repo}")
        common = {
            "repo": repo,
            "source_rel": clean_source_rel(row.get("source_rel")),
            "labels": row.get("labels"),
            "label": row.get("label"),
        }
        for key in (
            "operator_tier", "max_mutants", "max_tests_per_mutant",
            "per_mutant_timeout", "time_budget", "workers", "confirm_kills",
            "clean", "site", "mutation", "operator",
        ):
            if key in row:
                common[key] = row[key]
        base_id = str(row.get("id") or f"case-{idx + 1}")
        commits = row.get("commits")
        base = row.get("base")
        head = row.get("head")
        if commits:
            if not isinstance(commits, list):
                raise ValueError(
                    f"manifest row {idx + 1}: commits must be a list")
            seq = [base, *commits] if base else commits
            if len(seq) < 2:
                raise ValueError(
                    f"manifest row {idx + 1}: commits must describe "
                    f"at least one transition")
            for pos, (prev, nxt) in enumerate(pairwise(seq), 1):
                cases.append({
                    **common,
                    "case_id": f"{base_id}#{pos}",
                    "base": prev,
                    "head": nxt,
                })
            continue
        if not head:
            raise ValueError(
                f"manifest row {idx + 1} missing commit/head")
        cases.append({
            **common,
            "case_id": base_id,
            "base": base or f"{head}^",
            "head": head,
        })
    seen: set[str] = set()
    for case in cases:
        case_id = case["case_id"]
        if case_id in seen:
            raise ValueError(f"duplicate case_id in manifest: {case_id!r}")
        seen.add(case_id)
    return cases
