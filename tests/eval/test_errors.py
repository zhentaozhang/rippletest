import os

import pytest

from tests.helpers import (
    commit,
    git,
    write,
)


# probe 执行失败必须向上抛出,ablation/poison 不得吞掉错误继续产出。
def test_ablation_and_poison_do_not_mask_probe_failures(
        tmp_path, monkeypatch):
    from types import SimpleNamespace

    from rippletest.eval import ablation, poison, shared
    from rippletest.probe.budget import ProbeBudget
    from rippletest.probe.execution import ProbeRunResult
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "calc.py": "def f(x):\n    return x\n",
        "test_calc.py": (
            "from calc import f\n\ndef test_f():\n    assert f(1) == 1\n"),
    })
    git(root, "init", "-q")
    base = commit(root, "base")
    write(root, {"calc.py": "def f(x):\n    return x + 0\n"})
    head = commit(root, "head")
    failed = ProbeRunResult(
        exit_code=1, error="bridge failed", error_kind="head_run_failed")
    monkeypatch.setattr(
        shared.execution, "execute_probe_snapshot",
        lambda *args, **kwargs: failed)
    with pytest.raises(RuntimeError, match="bridge failed"):
        ablation._build_artifact(
            {"repo": root, "base": base, "head": head, "source_rel": "."},
            ProbeBudget(),
        )
    selection = SimpleNamespace(
        plan=SimpleNamespace(source_rel="."), selected=set(),
        collected_test_files=set())
    monkeypatch.setattr(
        shared.execution, "select_probe_tests",
        lambda *args, **kwargs: selection)
    monkeypatch.setattr(
        shared.execution, "execute_probe_snapshot",
        lambda *args, **kwargs: failed)
    monkeypatch.setattr(
        poison, "run_naive_b1_arm",
        lambda *args, **kwargs: (None, 0))
    with pytest.raises(RuntimeError, match="bridge failed"):
        poison.run_poison_case(
            {"repo": root, "base": base, "head": head,
             "source_rel": ".", "site": {"path": "calc.py", "lineno": 1}},
            client=object(), patches_dir=str(tmp_path / "p"),
            base_map={},
        )


# discover 在 base record 失败时抛错,不返回看似空的候选列表。
def test_poison_discover_raises_on_base_record_failure(monkeypatch):
    from rippletest.eval import poison_discover, shared
    from rippletest.probe.budget import ProbeBudget

    class FakeSandbox:
        worktree_root = "/tmp/unused"

        def close(self):
            pass

    monkeypatch.setattr(
        poison_discover.SandboxWorktree, "for_ref",
        classmethod(lambda cls, *args, **kwargs: FakeSandbox()),
    )
    monkeypatch.setattr(
        shared, "record_base_map",
        lambda *args, **kwargs: (2, "base broken"),
    )
    with pytest.raises(RuntimeError, match="base broken"):
        poison_discover.discover_survived_mutations(
            "repo", "base", "clean", ".", ProbeBudget(), 1)
