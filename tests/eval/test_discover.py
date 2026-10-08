import json
import os

from tests.helpers import (
    commit,
    git,
    run_cli,
    write,
)


# 发现候选时跳过 merge、仅注释或仅测试提交,只为含真实函数变化的
# 单父提交生成可回放 manifest。
def test_discover_skips_merges_cosmetic_and_test_only_commits(tmp_path):
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "calc.py": "def check(x):\n    return x\n",
        "test_calc.py": (
            "from calc import check\n\ndef test_check():\n"
            "    assert check(1) == 1\n"),
        "README.txt": "base\n",
    })
    git(root, "init", "-q", "-b", "main")
    commit(root, "base")
    write(root, {"calc.py": "# comment only\ndef check(x):\n    return x\n"})
    commit(root, "comment")
    write(root, {"test_calc.py": (
        "# test comment\nfrom calc import check\n\ndef test_check():\n"
        "    assert check(1) == 1\n")})
    commit(root, "test only")
    write(root, {"calc.py": (
        "# comment only\ndef check(x):\n    return x\n\nFLAG = 1\n")})
    c4 = commit(root, "module constant")
    git(root, "branch", "feature")
    git(root, "checkout", "-q", "feature")
    write(root, {"calc.py": (
        "# comment only\ndef check(x):\n"
        "    if x > 0:\n        return x\n    return -x\n\nFLAG = 1\n")})
    c5 = commit(root, "real function logic")
    git(root, "checkout", "-q", "main")
    write(root, {"README.txt": "main change\n"})
    commit(root, "main readme")
    git(root, "merge", "--no-ff", "feature", "-m", "merge feature")
    manifest = tmp_path / "reports" / "discovered.jsonl"
    proc = run_cli(
        root, "eval", "discover", "--repo", root, "--out", str(manifest))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    rows = [json.loads(x) for x in manifest.read_text(encoding="utf-8").splitlines()
            if x.strip()]
    assert len(rows) == 1
    assert rows[0]["base"] == c4 and rows[0]["head"] == c5
    assert rows[0]["static_candidates"] >= 1
    replay_out = tmp_path / "replay.jsonl"
    rep = run_cli(
        root, "eval", "replay", "--manifest", str(manifest),
        "--out", str(replay_out))
    assert rep.returncode == 0, rep.stdout + rep.stderr
    assert replay_out.exists()
