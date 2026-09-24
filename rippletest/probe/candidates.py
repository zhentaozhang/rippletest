import os
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Protocol

from rippletest.probe.operators import (
    MutantCandidate,
    generate_mutants_detailed,
)


class StatementSpan(Protocol):
    @property
    def path(self) -> str: ...

    @property
    def span_start(self) -> int: ...

    @property
    def span_end(self) -> int: ...


def line_spans_by_path(
    statements: Iterable[StatementSpan],
) -> dict[str, list[tuple[int, int]]]:
    spans: dict[str, list[tuple[int, int]]] = {}
    for stmt in statements:
        spans.setdefault(stmt.path, []).append(
            (stmt.span_start, stmt.span_end))
    return spans


@dataclass(frozen=True)
class CandidateBatch:
    candidates: tuple[MutantCandidate, ...]
    invalid_syntax_dropped: int = 0


# 按 worktree root 缓存原始源码 bytes 与按 (tier, spans) 生成的候选批次;
# 相同文件相同约束只生成/编译一次,避免每个语句 span 重复生成 mutant。
class SourceCandidateCache:

    def __init__(self, root: str) -> None:
        self.root = root
        self._raw: dict[str, bytes] = {}
        self._batches: dict[tuple, CandidateBatch] = {}

    def raw(self, rel_path: str) -> bytes:
        if rel_path not in self._raw:
            try:
                with open(
                        os.path.join(self.root, rel_path), "rb") as fh:
                    self._raw[rel_path] = fh.read()
            except OSError:
                self._raw[rel_path] = b""
        return self._raw[rel_path]

    def batch(
        self,
        rel_path: str,
        *,
        tier: str,
        line_spans: Sequence[tuple[int, int]] | None = None,
    ) -> CandidateBatch:
        spans_key = tuple(
            sorted((int(start), int(end)) for start, end in line_spans or ()))
        key = (rel_path, tier, spans_key)
        batch = self._batches.get(key)
        if batch is None:
            raw = self.raw(rel_path)
            if not raw:
                batch = CandidateBatch(())
            else:
                generation = generate_mutants_detailed(
                    raw, tier=tier, filename=rel_path,
                    line_spans=list(spans_key))
                batch = CandidateBatch(
                    candidates=tuple(generation.candidates),
                    invalid_syntax_dropped=generation.invalid_syntax_dropped,
                )
            self._batches[key] = batch
        return batch

    # 从已生成批次中筛出行号落在给定 span 内的候选;line_spans 会影响生成
    # 结果,所以同一文件不同 span 集合会使用不同的批次缓存键。
    def candidates_for_span(
        self,
        rel_path: str,
        *,
        tier: str,
        span: tuple[int, int],
        line_spans: Sequence[tuple[int, int]] | None = None,
    ) -> list[MutantCandidate]:
        batch = self.batch(
            rel_path, tier=tier, line_spans=line_spans)
        return [
            cand for cand in batch.candidates
            if span[0] <= cand.lineno <= span[1]
        ]

    @property
    def invalid_syntax_dropped(self) -> int:
        return sum(
            batch.invalid_syntax_dropped for batch in self._batches.values())
