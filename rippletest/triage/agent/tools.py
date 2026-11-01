import base64
import hashlib
import json
import os
import secrets
import subprocess
import tempfile
import threading
from contextlib import nullcontext

from rippletest.core import astmap, resolve
from rippletest.defaults import (
    TRIAGE_DEFAULT_PROBE_TIMEOUT_SEC as PROBE_TIMEOUT_SEC,
)
from rippletest.probe.operators import MutantCandidate, apply_mutant
from rippletest.probe.schema import cluster_span
from rippletest.runtime.cache import BoundedLRU
from rippletest.runtime.file_edit import replaced_file
from rippletest.runtime.sandbox import (
    SandboxWorktree,
    raise_for_import_leak,
    run_sandbox_pytest,
)
from rippletest.runtime.sandbox_zygote import SandboxZygote
from rippletest.triage.agent._observe_runtime import OBSERVE_HEADER
from rippletest.triage.agent._tool_navigation import (
    NavigationToolsMixin,
    coerce_int,
    known_test_files,
)
from rippletest.triage.agent.seed_context import (
    ProbeBudgetExceededError,
    SeedContext,
    ToolError,
    build_seed_context,
    fastest_test_file,
    redact_sensitive,
    safe_path,
)
from rippletest.triage.agent.source_cache import (
    SourceSnapshotCache,
    read_source_snapshot,
)
from rippletest.triage.config import DEFAULT_TRIAGE_CONFIG
from rippletest.triage.decision.observation_checks import (
    has_unique_valid_observation_labels,
    is_conclusive_end,
)

__all__ = [
    "ProbeBudgetExceededError", "SandboxToolset", "SeedContext", "ToolError",
    "build_seed_context", "known_test_files", "redact_sensitive",
]

_REAL_RUN_SANDBOX_PYTEST = run_sandbox_pytest
_BASE_LOCATION_CACHE: BoundedLRU[
    tuple[str, str, str], tuple[bool, tuple[int, int]]
] = BoundedLRU(1024)


class SandboxZygotePool:
    """Worker-scoped cache of reusable pytest zygotes keyed by sandbox."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._zygotes: dict[SandboxWorktree, SandboxZygote] = {}

    # 仅当平台支持且 run_sandbox_pytest 未被测试/调用方替换时才启用 zygote,
    # 否则回退普通 sandbox 启动以保持调用可注入性。
    @staticmethod
    def _supported() -> bool:
        return (
            SandboxZygote.is_supported()
            and run_sandbox_pytest is _REAL_RUN_SANDBOX_PYTEST
        )

    def get(self, sandbox_wt: SandboxWorktree) -> SandboxZygote | None:
        if not self._supported():
            return None
        with self._lock:
            zygote = self._zygotes.get(sandbox_wt)
            if zygote is None:
                zygote = SandboxZygote(sandbox_wt)
                self._zygotes[sandbox_wt] = zygote
            return zygote

    def close(self) -> None:
        with self._lock:
            zygotes = list(self._zygotes.values())
            self._zygotes.clear()
        for zygote in zygotes:
            zygote.close()


def _candidate_from_payload(payload: dict) -> tuple[int, int, bytes, bytes]:
    start = int(payload["byte_start"])
    end = int(payload["byte_end"])
    orig = base64.b64decode(payload["orig_b64"])
    mut = base64.b64decode(payload["mut_b64"])
    return start, end, orig, mut


class SandboxToolset(NavigationToolsMixin):

    def __init__(
        self,
        sandbox_wt: SandboxWorktree,
        artifact: dict,
        cluster: dict,
        *,
        anchor_test_file: str | None = None,
        max_probes: int = DEFAULT_TRIAGE_CONFIG.max_probes,
        probe_timeout: float = PROBE_TIMEOUT_SEC,
        max_observations: int = 200,
        max_output_chars: int = 4000,
        base_sandbox_factory=None,
        source_cache: SourceSnapshotCache | None = None,
        zygotes: SandboxZygotePool | None = None,
    ):
        self.sandbox = sandbox_wt
        self.artifact = artifact
        self.cluster = cluster
        self.anchor_test_file = anchor_test_file
        if self.anchor_test_file is None:
            self.anchor_test_file = fastest_test_file(artifact, cluster)
        self.max_probes = max_probes
        self.probe_timeout = probe_timeout
        self.max_observations = max_observations
        self.max_output_chars = max_output_chars
        self.probes_used = 0
        self.has_non_divergent_line_hitting_probe = False
        self.has_divergent_probe = False
        self.probe_history: list[dict] = []
        self.probe_codes: list[str] = []
        self._probe_cache_keys: list[str] = []
        self._probe_cache: dict[str, dict] = {}
        self._source_cache = (
            source_cache if source_cache is not None
            else SourceSnapshotCache())
        # read_history 保存每次 read_source 的原始片段供 submit 校验契约引用;
        # probe_history 记录 head/mutant/base 结果供回归不变量判定。
        self.read_history: list[tuple[str, str]] = []
        self.last_probe_code: str | None = None
        self._base_sandbox: SandboxWorktree | None = None
        self._base_sandbox_factory = base_sandbox_factory
        self._owns_base_sandbox = base_sandbox_factory is None
        self._zygotes = zygotes if zygotes is not None else SandboxZygotePool()
        self._owns_zygotes = zygotes is None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()

    def close(self) -> None:
        if self._owns_zygotes:
            self._zygotes.close()
        if self._base_sandbox is not None and self._owns_base_sandbox:
            self._base_sandbox.close()
            self._base_sandbox = None

    def zygote_for(self, sandbox_wt: SandboxWorktree) -> SandboxZygote | None:
        if sandbox_wt is not self.sandbox and sandbox_wt is not self._base_sandbox:
            return None
        return self._zygotes.get(sandbox_wt)

    # 优先复用已缓存的 zygote 跑 pytest;zygote 运行失败(RuntimeError)时
    # 回退到普通 sandbox 启动。
    def _run_sandbox_pytest(
        self,
        sandbox_wt: SandboxWorktree,
        args: list[str],
        *,
        timeout: float,
        selected_nodeids: list[str] | None = None,
        hit_file: str | None = None,
        hit_span: tuple[int, int] | None = None,
        hit_out: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess:
        zygote = self.zygote_for(sandbox_wt)
        if zygote is not None:
            try:
                return zygote.run_pytest(
                    args,
                    timeout=timeout,
                    selected_nodeids=selected_nodeids,
                    hit_file=hit_file,
                    hit_span=hit_span,
                    hit_out=hit_out,
                    extra_env=extra_env,
                )
            except RuntimeError:
                pass
        return run_sandbox_pytest(
            sandbox_wt,
            args,
            timeout=timeout,
            selected_nodeids=selected_nodeids,
            hit_file=hit_file,
            hit_span=hit_span,
            hit_out=hit_out,
            extra_env=extra_env,
        )

    def propose_semantic_mutant(
        self,
        span_start: int,
        span_end: int,
        replacement_code: str,
        rationale: str = "",
    ) -> dict:
        # 语义 mutant 必须落在当前函数 span 内、可编译且确实改变源码;
        # 若 cluster 有覆盖测试,先跑一次确认现有测试不会直接杀死它。
        if not isinstance(replacement_code, str) or not replacement_code.strip():
            raise ToolError("replacement_code must be non-empty")
        start_ln = coerce_int(span_start, 0)
        end_ln = coerce_int(span_end, 0)
        if start_ln < 1 or end_ln < start_ln:
            raise ToolError("invalid line span for semantic mutant")
        target_abs, path = safe_path(
            self.sandbox.worktree_root, self.cluster["path"])
        try:
            with open(target_abs, "rb") as fh:
                raw = fh.read()
        except OSError as exc:
            raise ToolError(f"cannot read {path}: {exc}") from exc
        lines = raw.splitlines(keepends=True)
        if end_ln > len(lines):
            raise ToolError(f"span [{start_ln}, {end_ln}] exceeds file length")
        qualname = (self.cluster.get("qualname") or "").strip()
        if qualname:
            snapshot = self._source_cache.snapshot(target_abs, parse=True)
            if snapshot is None or snapshot.tree is None:
                try:
                    line_map = astmap.qualnames_by_line(
                        raw.decode("utf-8", errors="replace"))
                except SyntaxError as exc:
                    raise ToolError(f"cannot parse {path}: {exc}") from exc
            else:
                try:
                    line_map = astmap.qualnames_by_line(
                        snapshot.source, tree=snapshot.tree)
                except SyntaxError as exc:
                    raise ToolError(f"cannot parse {path}: {exc}") from exc
            fn_lines = [
                ln for ln, mapped_qualname in line_map.items()
                if mapped_qualname == qualname
            ]
            if fn_lines and (start_ln < min(fn_lines) or end_ln > max(fn_lines)):
                raise ToolError(
                    f"semantic mutant span [{start_ln}, {end_ln}] must stay "
                    f"within {qualname} ({min(fn_lines)}..{max(fn_lines)})")
        byte_start = sum(len(lines[i]) for i in range(start_ln - 1))
        byte_end = sum(len(lines[i]) for i in range(end_ln))
        repl_text = replacement_code
        if not repl_text.endswith("\n"):
            repl_text += "\n"
        mut_bytes = repl_text.encode("utf-8")
        mutated = raw[:byte_start] + mut_bytes + raw[byte_end:]
        try:
            compile(mutated, path, "exec")
        except SyntaxError as exc:
            return {
                "accepted": False,
                "reason": "syntax_error",
                "error": str(exc),
            }
        if mutated == raw:
            return {"accepted": False, "reason": "no_op_mutation"}
        # 仅在存在覆盖测试时做预验证:rc=1 表示被现有测试杀死,
        # 超时或其他非零 rc 视为不确定并拒绝登记。
        covering = list(self.cluster.get("covering_tests") or ())
        if covering:
            if self.probes_used >= self.max_probes:
                raise ProbeBudgetExceededError(
                    f"probe quota exhausted ({self.max_probes})")
            self.probes_used += 1
            with replaced_file(target_abs, mutated):
                try:
                    proc = self._run_sandbox_pytest(
                        self.sandbox,
                        ["-x", "-q", "--tb=no"],
                        timeout=self.probe_timeout,
                        selected_nodeids=covering[:40],
                    )
                except subprocess.TimeoutExpired:
                    return {
                        "accepted": False,
                        "reason": "timeout_under_covering_tests",
                    }
            raise_for_import_leak(proc)
            if proc.returncode == 1:
                return {
                    "accepted": False,
                    "reason": "killed_by_existing_tests",
                }
            if proc.returncode != 0:
                return {
                    "accepted": False,
                    "reason": f"inconclusive_rc_{proc.returncode}",
                }
        evals = self.cluster.setdefault("evaluations", [])
        mutant_id = f"sem_{len(evals) + 1:03d}"
        entry = {
            "mutant_id": mutant_id,
            "operator": "semantic_hypothesis",
            "priority": 1,
            "byte_start": byte_start,
            "byte_end": byte_end,
            "orig_b64": base64.b64encode(raw[byte_start:byte_end]).decode("ascii"),
            "mut_b64": base64.b64encode(mut_bytes).decode("ascii"),
            "orig_preview": (
                raw[byte_start:byte_end]
                .decode("utf-8", errors="replace").strip()[:200]
            ),
            "mut_preview": repl_text.strip()[:200],
            "status": "survived",
            "rationale": redact_sensitive(rationale, 300),
        }
        evals.append(entry)
        is_primary = not self.cluster.get("primary_mutant_id")
        if is_primary:
            self.cluster["primary_mutant_id"] = mutant_id
        return {
            "accepted": True,
            "mutant_id": mutant_id,
            "operator": "semantic_hypothesis",
            "span": [start_ln, end_ln],
            "registered_as": "primary" if is_primary else "sibling",
        }

    # 探测文件放锚定测试文件同目录并带随机名,避免与真实测试收集冲突;
    # 锚点为空时落在仓库根目录。
    def _probe_relpath(self) -> str:
        anchor = self.anchor_test_file or ""
        directory = os.path.dirname(anchor) if anchor else ""
        name = f"test__ripple_probe_{secrets.token_hex(4)}.py"
        return os.path.join(directory, name).replace(os.sep, "/")

    # base ref 对应 worktree 惰性创建并在 toolset 持有期间复用;
    # 可注入 factory 供测试替换,缺失 base_ref 时抛 ToolError。
    def _get_base_sandbox(self) -> SandboxWorktree:
        if self._base_sandbox is None:
            base_ref = self.artifact.get("base_ref")
            if not base_ref:
                raise ToolError("artifact has no base_ref for include_base")
            if self._base_sandbox_factory is not None:
                sandbox = self._base_sandbox_factory()
                if sandbox is None:
                    raise ToolError(
                        "artifact has no base_ref for include_base")
                self._base_sandbox = sandbox
            else:
                self._base_sandbox = SandboxWorktree.for_ref(
                    self.sandbox.orig_root, str(base_ref),
                    source_rel=self.sandbox.source_rel)
        return self._base_sandbox

    def _base_location(
        self, base: SandboxWorktree,
    ) -> tuple[bool, tuple[int, int]]:
        fallback = cluster_span(self.cluster)
        cache_key = (
            str(getattr(base, "snapshot_id", "") or base.worktree_root),
            str(self.cluster.get("path", "")),
            str(self.cluster.get("qualname", "")),
        )
        cached = _BASE_LOCATION_CACHE.get(cache_key)
        if cached is not None:
            return cached
        path, _ = safe_path(base.worktree_root, self.cluster["path"])
        # 在 base 版本中定位 qualname 的行范围;文件缺失、无法解析或不含该符号
        # 时返回 missing=True 以便 probe 报 missing_on_base,避免在错误行号探测。
        if not os.path.isfile(path):
            result = (True, fallback)
            _BASE_LOCATION_CACHE.put(cache_key, result)
            return result
        qualname = self.cluster.get("qualname")
        if not qualname:
            return False, fallback
        snapshot = read_source_snapshot(path, parse=True)
        if snapshot is None or snapshot.tree is None:
            result = (True, fallback)
            _BASE_LOCATION_CACHE.put(cache_key, result)
            return result
        try:
            line_map = astmap.qualnames_by_line(
                snapshot.source, tree=snapshot.tree)
        except (SyntaxError, ValueError):
            result = (True, fallback)
            _BASE_LOCATION_CACHE.put(cache_key, result)
            return result
        lines = [
            line for line, name in line_map.items() if name == qualname
        ]
        if not lines:
            result = (True, fallback)
        else:
            result = (False, (min(lines), max(lines)))
        _BASE_LOCATION_CACHE.put(cache_key, result)
        return result

    # 与 _base_location 相同语义(missing=True 表示 base 缺失/无法解析)，
    # 但直接用 git show 读取 base_ref 源文件预检查，避免为缺失符号创建 worktree。
    def _base_location_from_git(
        self, base_ref: str,
    ) -> tuple[bool, tuple[int, int]] | None:
        fallback = cluster_span(self.cluster)
        rel_path = str(self.cluster.get("path", ""))
        qualname = str(self.cluster.get("qualname", ""))
        cache_key = (
            f"git:{self.sandbox.orig_root}:{base_ref}",
            rel_path,
            qualname,
        )
        cached = _BASE_LOCATION_CACHE.get(cache_key)
        if cached is not None:
            return cached
        source = resolve.git_show(base_ref, rel_path, self.sandbox.orig_root)
        if source is None:
            result = (True, fallback)
            _BASE_LOCATION_CACHE.put(cache_key, result)
            return result
        if not qualname:
            return False, fallback
        try:
            line_map = astmap.qualnames_by_line(source)
        except (SyntaxError, ValueError):
            result = (True, fallback)
            _BASE_LOCATION_CACHE.put(cache_key, result)
            return result
        lines = [line for line, name in line_map.items() if name == qualname]
        result = (True, fallback) if not lines else (
            False, (min(lines), max(lines)))
        _BASE_LOCATION_CACHE.put(cache_key, result)
        return result

    def _base_probe_result(
        self,
        probe_code: str,
        *,
        timeout: float | None = None,
    ) -> dict:
        base_ref = self.artifact.get("base_ref")
        can_git_precheck = (
            self._base_sandbox is None
            and bool(base_ref)
            and "_get_base_sandbox" not in self.__dict__
            and "_base_location" not in self.__dict__
            and os.path.exists(os.path.join(self.sandbox.orig_root, ".git"))
        )
        # 若尚未创建 base sandbox 且本地有 .git,先用 git show 预检查 base
        # 中是否存在该函数,缺失可直接返回 missing_on_base 而不建 worktree。
        if can_git_precheck:
            precheck = self._base_location_from_git(str(base_ref))
            if precheck is not None:
                missing, hit_span = precheck
                if missing:
                    return {
                        "status": "missing_on_base", "returncode": None,
                        "hit_target_line": False, "observations": [],
                        "output_tail": "",
                    }
                base_worktree = self._get_base_sandbox()
                return self._run_probe_case(
                    base_worktree, self._probe_relpath(), probe_code,
                    hit_span=hit_span, timeout=timeout)
        base_worktree = self._get_base_sandbox()
        missing, hit_span = self._base_location(base_worktree)
        if missing:
            return {
                "status": "missing_on_base", "returncode": None,
                "hit_target_line": False, "observations": [],
                "output_tail": "",
            }
        return self._run_probe_case(
            base_worktree, self._probe_relpath(), probe_code,
            hit_span=hit_span, timeout=timeout)

    def _run_probe_case(
        self,
        sandbox_wt: SandboxWorktree,
        probe_rel: str,
        probe_code: str,
        *,
        mutated_source: bytes | None = None,
        mutate_path: str | None = None,
        hit_span: tuple[int, int] | None = None,
        timeout: float | None = None,
    ) -> dict:
        # 探测脚本写入 worktree 后在 finally 删除;输出/观测路径指向临时目录,
        # 并限制观测条数、截断并脱敏原因。
        probe_path, probe_rel = safe_path(sandbox_wt.worktree_root, probe_rel)
        os.makedirs(os.path.dirname(probe_path), exist_ok=True)
        with open(probe_path, "w", encoding="utf-8") as fh:
            fh.write(OBSERVE_HEADER + "\n" + probe_code)
        with tempfile.TemporaryDirectory(prefix="ripple-tool-") as tmp:
            hit_out = os.path.join(tmp, "hit.json")
            obs_path = os.path.join(tmp, "obs.jsonl")
            if hit_span is None:
                hit_span = cluster_span(self.cluster)
            mutation = (
                replaced_file(
                    os.path.join(sandbox_wt.worktree_root, mutate_path), mutated_source)
                if mutate_path and mutated_source is not None
                else nullcontext()
            )
            try:
                with mutation:
                    try:
                        proc = self._run_sandbox_pytest(
                            sandbox_wt, [probe_rel, "-q", "--tb=no"],
                            timeout=(self.probe_timeout
                                     if timeout is None else timeout),
                            hit_file=self.cluster["path"],
                            hit_span=hit_span,
                            hit_out=hit_out,
                            extra_env={
                                "RIPPLE_PROBE_OBS_PATH": obs_path,
                                "RIPPLE_PROBE_ROOT": sandbox_wt.worktree_root,
                                "PYTHONHASHSEED": "0",
                            },
                        )
                    except subprocess.TimeoutExpired:
                        return {
                            "status": "timeout", "returncode": None,
                            "hit_target_line": False, "observations": [],
                            "output_tail": "probe timed out",
                        }
            finally:
                try:
                    os.remove(probe_path)
                except OSError:
                    pass
            raise_for_import_leak(proc)
            if proc.returncode == 0:
                status = "passed"
            elif proc.returncode == 1:
                status = "failed"
            else:
                status = "error"
            hit = {}
            if os.path.exists(hit_out):
                with open(hit_out, encoding="utf-8") as fh:
                    hit = json.load(fh)
            observations = []
            if os.path.exists(obs_path):
                with open(obs_path, encoding="utf-8") as fh:
                    for line in fh:
                        if line.strip():
                            obs = json.loads(line)
                            if isinstance(obs.get("canonical_value"), str):
                                obs["canonical_value"] = redact_sensitive(
                                    obs["canonical_value"], 500)
                            observations.append(obs)
            if len(observations) > self.max_observations:
                observations = observations[: self.max_observations]
            tail = (proc.stdout + proc.stderr)[-self.max_output_chars:]
            return {
                "status": status,
                "returncode": int(proc.returncode),
                "hit_target_line": bool(hit.get("hit_target_line", False)),
                "observations": observations,
                "output_tail": redact_sensitive(tail, self.max_output_chars),
            }

    def run_sandbox_probe(
        self,
        pytest_code: str,
        include_base: bool = False,
        mutant_id: str | None = None,
    ) -> dict:
        if not isinstance(pytest_code, str) or not pytest_code.strip():
            raise ToolError("pytest_code must be non-empty")
        evaluations = self.cluster.get("evaluations", [])
        wanted_id = (
            mutant_id.strip()
            if isinstance(mutant_id, str) and mutant_id.strip()
            else self.cluster.get("primary_mutant_id")
        )
        if mutant_id is not None and wanted_id:
            eval_payload = next(
                (e for e in evaluations if e.get("mutant_id") == wanted_id),
                None,
            )
            if eval_payload is None:
                raise ToolError(f"unknown mutant_id: {mutant_id!r}")
        else:
            eval_payload = next(
                (e for e in evaluations if e.get("mutant_id") == wanted_id),
                None,
            )
            if eval_payload is None:
                if not evaluations:
                    raise ToolError("cluster has no mutant evaluation")
                eval_payload = evaluations[0]
        # 同一 (mutant_id, pytest_code) 的结果缓存复用,避免重复消耗 probe
        # 额度;命中时若请求 include_base 而缓存尚无 base 则补跑 base。
        resolved_id = str(eval_payload.get("mutant_id") or "")
        cache_key = hashlib.sha256(
            f"{resolved_id}\x00{pytest_code}".encode()
        ).hexdigest()
        cached = self._probe_cache.get(cache_key)
        if cached is not None:
            if include_base and "base" not in cached:
                cached["base"] = self._base_probe_result(pytest_code)
            result = {
                "head": cached["head"],
                "mutant": cached["mutant"],
            }
            if include_base:
                result["base"] = cached.get("base")
            self.last_probe_code = pytest_code
            self.probe_history.append(result)
            self.probe_codes.append(pytest_code)
            self._probe_cache_keys.append(cache_key)
            return result
        if self.probes_used >= self.max_probes:
            raise ProbeBudgetExceededError(
                f"probe quota exhausted ({self.max_probes})")
        self.probes_used += 1
        self.last_probe_code = pytest_code
        path = self.cluster["path"]
        target_abs, path = safe_path(self.sandbox.worktree_root, path)
        with open(target_abs, "rb") as fh:
            original = fh.read()
        start, end, orig_bytes, mut_bytes = _candidate_from_payload(
            eval_payload)
        if orig_bytes and original[start:end] != orig_bytes:
            raise ToolError(
                "mutant byte span does not match current file content")
        candidate = MutantCandidate(
            operator=eval_payload.get("operator", "unknown"),
            priority=int(eval_payload.get("priority", 0)),
            byte_start=start, byte_end=end,
            orig_bytes=original[start:end],
            mut_bytes=mut_bytes,
            lineno=int(self.cluster.get("lineno", 1)),
        )
        probe_rel = self._probe_relpath()
        head = self._run_probe_case(
            self.sandbox, probe_rel, pytest_code)
        hit_span = cluster_span(self.cluster)
        cand_start_line = original[:start].count(b"\n") + 1
        # head 未命中目标行且已损坏/超时,或变异起始行不早于目标行起点时,
        # 不再跑 mutant 运行,直接复用 head 结果节省一次沙箱启动。
        head_broken = (
            head.get("status") == "timeout"
            or (head.get("status") == "error"
                and head.get("returncode") in (2, 4))
        )
        can_skip_mutant = (
            not head.get("hit_target_line", False)
            and (head_broken or cand_start_line >= hit_span[0])
        )
        if can_skip_mutant:
            mutant = dict(head)
        else:
            mutated = apply_mutant(original, candidate)
            mutant = self._run_probe_case(
                self.sandbox, probe_rel, pytest_code,
                mutated_source=mutated, mutate_path=path)
        base: dict | None = None
        if include_base:
            if head_broken:
                base = dict(head)
            else:
                base = self._base_probe_result(pytest_code)
        # 记录两类证据供 submit 校验:head/mutant 可判定且状态或观测不同
        # (divergent);两者都 passed 且唯一标签观测一致(non-divergent 命中)。
        head_obs = head["observations"]
        mut_obs = mutant["observations"]
        valid_labels = has_unique_valid_observation_labels(head_obs)
        if (is_conclusive_end(head) and is_conclusive_end(mutant)
                and (head["status"] != mutant["status"]
                     or head_obs != mut_obs)):
            self.has_divergent_probe = True
        if (is_conclusive_end(head) and is_conclusive_end(mutant)
                and head["status"] == "passed" and mutant["status"] == "passed"
                and valid_labels and head_obs == mut_obs):
            self.has_non_divergent_line_hitting_probe = True
        result = {"head": head, "mutant": mutant}
        if include_base:
            result["base"] = base
        self.probe_history.append(result)
        self.probe_codes.append(pytest_code)
        self._probe_cache_keys.append(cache_key)
        self._probe_cache[cache_key] = result
        return result

    # 为指定历史 probe 条目补跑 base(或复用已有 base),并把结果回填到
    # 该条目与 probe 缓存;timeout 可覆盖默认 probe_timeout。
    def run_base_for_probe(self, index: int,
                           *, timeout: float | None = None) -> dict:
        if index < 0 or index >= len(self.probe_history):
            raise ToolError("no prior sandbox probe available for base check")
        entry = self.probe_history[index]
        if entry.get("base") is not None:
            return entry
        code = (
            self.probe_codes[index]
            if index < len(self.probe_codes)
            else self.last_probe_code
        )
        if not code:
            raise ToolError("no prior sandbox probe available for base check")
        base = self._base_probe_result(code, timeout=timeout)
        entry["base"] = base
        if index < len(self._probe_cache_keys):
            cache_key = self._probe_cache_keys[index]
            if cache_key in self._probe_cache:
                self._probe_cache[cache_key]["base"] = base
        return entry

    def run_base_for_last_probe(self, *, timeout: float | None = None) -> dict:
        if not self.probe_history or not self.last_probe_code:
            raise ToolError("no prior sandbox probe available for base check")
        return self.run_base_for_probe(
            len(self.probe_history) - 1, timeout=timeout)
