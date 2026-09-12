import ast
import codecs
import hashlib
import io
import tokenize
import types
from bisect import bisect_left
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from rippletest.runtime.cache import BoundedLRU

OPERATORS: Mapping[str, Mapping[str, Any]] = MappingProxyType({
    name: MappingProxyType(meta)
    for name, meta in {
        "cmp_boundary": {"tier": "core", "priority": 1, "symmetric": True},
        "cmp_negate": {"tier": "core", "priority": 2, "symmetric": True},
        "eq_flip": {"tier": "core", "priority": 2, "symmetric": True},
        "is_in_flip": {"tier": "core", "priority": 2, "symmetric": True},
        "boolop_swap": {"tier": "core", "priority": 2, "symmetric": True},
        "unary_not_drop": {"tier": "core", "priority": 2, "symmetric": False},
        "bool_const_flip": {"tier": "core", "priority": 2, "symmetric": True},
        "return_none": {"tier": "core", "priority": 2, "symmetric": False},
        "raise_to_pass": {"tier": "core", "priority": 2, "symmetric": False},
        "arith_add_sub": {"tier": "all", "priority": 3, "symmetric": True},
        "int_const_inc": {"tier": "all", "priority": 3, "symmetric": False},
    }.items()
})
TIER_CORE = frozenset(
    name for name, meta in OPERATORS.items() if meta["tier"] == "core")
TIER_ALL_EXTRA = frozenset(
    name for name, meta in OPERATORS.items() if meta["tier"] == "all")
SYMMETRIC_OPERATORS = frozenset(
    name for name, meta in OPERATORS.items() if meta["symmetric"])
VALID_TIERS = frozenset({"core", "all"})


def _norm_const(value: Any) -> Any:
    if isinstance(value, types.CodeType):
        return ("code", _normalized_code_key(value))
    if isinstance(value, tuple):
        return ("tuple", tuple(_norm_const(item) for item in value))
    if isinstance(value, frozenset):
        return ("frozenset", frozenset(_norm_const(item) for item in value))
    return (type(value).__qualname__, value)


def _normalized_code_key(code: types.CodeType) -> tuple[Any, ...]:
    """Compare CPython bytecode ignoring line tables and filenames."""
    return (
        code.co_code,
        code.co_names,
        code.co_varnames,
        code.co_freevars,
        code.co_cellvars,
        code.co_flags,
        code.co_argcount,
        code.co_posonlyargcount,
        code.co_kwonlyargcount,
        code.co_stacksize,
        getattr(code, "co_exceptiontable", b""),
        tuple(_norm_const(c) for c in code.co_consts),
    )

# 这些整型参数是资源/格式/协议配置(超时、端口、编码、尺寸等),
# 对其 ±1 没有可观测业务语义,跳过 int_const_inc 变异。
_NON_LOGIC_INT_KWARGS = frozenset({
    "timeout", "indent", "port", "sleep", "retries", "delay",
    "width", "height", "encoding", "errors",
})
_NON_LOGIC_INT_CALLS = frozenset({"sleep"})


@dataclass(frozen=True)
class MutantCandidate:
    operator: str
    priority: int
    byte_start: int
    byte_end: int
    orig_bytes: bytes
    mut_bytes: bytes
    lineno: int


@dataclass(frozen=True)
class MutationGeneration:
    candidates: tuple[MutantCandidate, ...]
    invalid_syntax_dropped: int


# 保留每行原始换行符(CRLF/LF/CR);AST 行号与 tokenize 行列依赖源码字节布局,
# 不能用 str.splitlines() 归一化,否则字节偏移会漂移。
def _split_python_lines(text: str) -> list[str]:
    if not text:
        return []
    out: list[str] = []
    start = 0
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch == "\r":
            if i + 1 < n and text[i + 1] == "\n":
                out.append(text[start: i + 2])
                i += 2
            else:
                out.append(text[start: i + 1])
                i += 1
            start = i
        elif ch == "\n":
            out.append(text[start: i + 1])
            i += 1
            start = i
        else:
            i += 1
    if start < n:
        out.append(text[start:])
    return out


# 源码字节索引:维护 AST/token 位置到原始字节偏移的映射,兼容 PEP 263 编码
# 声明与 UTF-8 BOM,供变异字节区间精确替换。
class _SourceIndex:
    def __init__(self, source: bytes, filename: str):
        self.source = source
        encoding, _ = tokenize.detect_encoding(
            io.BytesIO(source).readline)
        self.encoding = encoding
        self.bom_len = 0
        body = source
        enc_for_lines = encoding
        if enc_for_lines.lower().replace("_", "-") == "utf-8-sig":
            if body.startswith(codecs.BOM_UTF8):
                self.bom_len = len(codecs.BOM_UTF8)
                body = body[self.bom_len:]
            enc_for_lines = "utf-8"
        self.enc_for_lines = enc_for_lines
        self.text = body.decode(enc_for_lines)
        self.tree = ast.parse(self.text, filename=filename)
        self.lines = _split_python_lines(self.text)
        self.line_starts: list[int] = []
        pos = self.bom_len
        for line in self.lines:
            self.line_starts.append(pos)
            pos += len(line.encode(enc_for_lines))
        self.tokens = list(self._iter_tokens())
        self._token_starts = [tok[2] for tok in self.tokens]

    # ast 的 col_offset 以 UTF-8 字节计;这里换算为解码后的字符位置,再按源码
    # 实际编码换算回原始字节偏移(含 BOM 头部)。
    def raw_offset(self, lineno: int, utf8_col: int) -> int:
        idx = lineno - 1
        if idx < 0:
            return self.bom_len
        if idx >= len(self.lines):
            return len(self.source)
        line = self.lines[idx]
        acc = 0
        for ci, ch in enumerate(line):
            if acc >= utf8_col:
                return (self.line_starts[idx]
                        + len(line[:ci].encode(self.enc_for_lines)))
            acc += len(ch.encode("utf-8"))
        return (self.line_starts[idx]
                + len(line.encode(self.enc_for_lines)))

    def char_offset(self, lineno: int, char_col: int) -> int:
        idx = lineno - 1
        if idx < 0:
            return self.bom_len
        if idx >= len(self.lines):
            return len(self.source)
        line = self.lines[idx]
        return (self.line_starts[idx]
                + len(line[:char_col].encode(self.enc_for_lines)))

    def node_span(self, node: ast.AST) -> tuple[int, int]:
        lineno: int = getattr(node, "lineno", 1)
        col_offset: int = getattr(node, "col_offset", 0)
        start = self.raw_offset(lineno, col_offset)
        end_line = getattr(node, "end_lineno", None) or lineno
        end_col = getattr(node, "end_col_offset", None)
        if end_col is None:
            end = start
        else:
            end = self.raw_offset(end_line, end_col)
        return start, end

    def _iter_tokens(self):
        reader = io.StringIO(self.text).readline
        for tok in tokenize.generate_tokens(reader):
            if tok.type in (tokenize.ENCODING, tokenize.ENDMARKER,
                            tokenize.NL, tokenize.NEWLINE,
                            tokenize.INDENT, tokenize.DEDENT,
                            tokenize.COMMENT):
                continue
            start = self.char_offset(*tok.start)
            end = self.char_offset(*tok.end)
            yield (tok.type, tok.string, start, end, tok.start[0])

    # 取 [left_end, right_start) 间隙内完整落入的 token，供在左右操作数之间
    # 定位运算符，避免在操作数自身字节区间内误匹配。
    def gap_tokens(self, left_end: int, right_start: int):
        if right_start <= left_end:
            return []
        out = []
        idx = bisect_left(self._token_starts, left_end)
        tokens = self.tokens
        while idx < len(tokens) and tokens[idx][2] < right_start:
            tok = tokens[idx]
            if tok[3] <= right_start and tok[3] > tok[2]:
                out.append(tok)
            idx += 1
        return out

    def find_op(self, left_end: int, right_start: int,
                phrase: tuple[str, ...]):
        tokens = self.gap_tokens(left_end, right_start)
        for idx in range(len(tokens) - len(phrase) + 1):
            window = tokens[idx:idx + len(phrase)]
            if tuple(tok[1] for tok in window) == phrase:
                return window[0][2], window[-1][3], window[0][4]
        return None


def apply_mutant(source: bytes, candidate: MutantCandidate) -> bytes:
    return (source[:candidate.byte_start] + candidate.mut_bytes
            + source[candidate.byte_end:])


def _collect_annotation_ids(tree: ast.AST) -> set[int]:
    # 类型注解节点整体跳过:注释/类型表达式不是业务逻辑分支,变异注解
    # 只会产生与测试断言无关的噪音候选。
    ids: set[int] = set()

    def add(node):
        if node is None:
            return
        for child in ast.walk(node):
            ids.add(id(child))

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            add(node.returns)
            all_args = [*node.args.posonlyargs, *node.args.args,
                        *node.args.kwonlyargs]
            if node.args.vararg:
                all_args.append(node.args.vararg)
            if node.args.kwarg:
                all_args.append(node.args.kwarg)
            for arg in all_args:
                add(arg.annotation)
        elif isinstance(node, ast.AnnAssign):
            add(node.annotation)
    return ids


def _literal_add_sub_operand(node: ast.AST) -> bool:
    if isinstance(node, (ast.List, ast.Tuple)):
        return True
    return (isinstance(node, ast.Constant)
            and isinstance(node.value, (str, bytes)))


_CMP_BOUNDARY = MappingProxyType({
    ast.GtE: ((">=",), b">", b"<"),
    ast.LtE: (("<=",), b"<", b">"),
    ast.Gt: ((">",), b">=", b"<="),
    ast.Lt: (("<",), b"<=", b">="),
})
_CMP_EQ = MappingProxyType({
    ast.Eq: (("==",), b"!="),
    ast.NotEq: (("!=",), b"=="),
})
_CMP_IS_IN = MappingProxyType({
    ast.Is: (("is",), b"is not"),
    ast.IsNot: (("is", "not"), b"is"),
    ast.In: (("in",), b"not in"),
    ast.NotIn: (("not", "in"), b"in"),
})


_GENERATION_CACHE: BoundedLRU[tuple, MutationGeneration] = BoundedLRU(128)


class _MutantCollector:
    def __init__(
        self,
        raw: bytes,
        filename: str,
        allowed: set[str],
        spans: tuple[tuple[int, int], ...] | None,
        idx: _SourceIndex | None = None,
    ) -> None:
        self.raw = raw
        self.filename = filename
        self.allowed = allowed
        self.spans = spans
        self.candidates: list[MutantCandidate] = []
        self.seen_keys: set[tuple] = set()
        self.invalid_syntax_dropped = 0
        self._orig_code_key: tuple[Any, ...] | None = None
        self._orig_code_computed = False
        self._future_prefix: bytes = b""
        self._top_slices: list[tuple[int, int]] = []
        self._top_starts: list[int] = []
        self._slice_orig_keys: dict[int, tuple[Any, ...] | None] = {}
        if idx is not None and isinstance(idx.tree, ast.Module):
            self._init_top_slices(idx)

    def _init_top_slices(self, idx: _SourceIndex) -> None:
        # 预先保存每个顶层语句的原始字节切片,并合成编码声明与 __future__ 前缀,
        # 供后续单独 compile 语句切片做等价性检查。
        raw = self.raw
        line_starts = idx.line_starts
        n_lines = len(line_starts)
        if not n_lines:
            return
        future_parts: list[bytes] = []
        if idx.encoding.lower().replace("_", "-") not in ("utf-8", "utf-8-sig"):
            future_parts.append(
                f"# -*- coding: {idx.encoding} -*-\n".encode("ascii", "ignore"))
        for stmt in idx.tree.body:
            start_ln = getattr(stmt, "lineno", None)
            end_ln = getattr(stmt, "end_lineno", start_ln)
            if not isinstance(start_ln, int) or not isinstance(end_ln, int):
                continue
            decs = getattr(stmt, "decorator_list", ()) or ()
            for dec in decs:
                dln = getattr(dec, "lineno", None)
                if isinstance(dln, int) and dln < start_ln:
                    start_ln = dln
            if not (1 <= start_ln <= end_ln <= n_lines):
                continue
            b_start = line_starts[start_ln - 1]
            b_end = (
                line_starts[end_ln] if end_ln < n_lines else len(raw)
            )
            if isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__":
                future_parts.append(raw[b_start:b_end])
                if not future_parts[-1].endswith(b"\n"):
                    future_parts.append(b"\n")
            self._top_slices.append((b_start, b_end))
            self._top_starts.append(b_start)
        self._future_prefix = b"".join(future_parts)

    def _whole_orig_key(self) -> tuple[Any, ...] | None:
        if not self._orig_code_computed:
            self._orig_code_computed = True
            try:
                self._orig_code_key = _normalized_code_key(
                    compile(self.raw, self.filename, "exec"))
            except (SyntaxError, ValueError, TypeError, OverflowError):
                self._orig_code_key = None
        return self._orig_code_key

    # 顶层语句按起始字节有序；用 bisect 定位后只需检查相邻两个 slice，
    # 即可判断候选字节区间是否完整落在某条顶层语句内。
    def _enclosing_slice(
        self, byte_start: int, byte_end: int,
    ) -> tuple[int, int, int] | None:
        if not self._top_starts:
            return None
        pos = bisect_left(self._top_starts, byte_start)
        for idx in (pos, pos - 1):
            if 0 <= idx < len(self._top_slices):
                s_start, s_end = self._top_slices[idx]
                if s_start <= byte_start and byte_end <= s_end:
                    return idx, s_start, s_end
        return None

    def _compile_and_check_equiv(self, candidate: MutantCandidate) -> bool:
        """Return True if candidate is syntactically valid and non-equivalent."""
        # 优先只编译候选所在的顶层语句切片;归一化 bytecode 相同说明是
        # 等价变异(不改变可执行行为),直接丢弃以节省验证预算。
        found = self._enclosing_slice(candidate.byte_start, candidate.byte_end)
        if found is not None:
            slice_idx, s_start, s_end = found
            orig_slice = self.raw[s_start:s_end]
            rel_start = candidate.byte_start - s_start
            rel_end = candidate.byte_end - s_start
            mut_slice = (
                self._future_prefix
                + orig_slice[:rel_start]
                + candidate.mut_bytes
                + orig_slice[rel_end:]
            )
            if slice_idx not in self._slice_orig_keys:
                try:
                    self._slice_orig_keys[slice_idx] = _normalized_code_key(
                        compile(
                            self._future_prefix + orig_slice,
                            self.filename, "exec"))
                except (SyntaxError, ValueError, TypeError, OverflowError):
                    self._slice_orig_keys[slice_idx] = None
            orig_key = self._slice_orig_keys[slice_idx]
            if orig_key is not None:
                try:
                    mut_code = compile(mut_slice, self.filename, "exec")
                except (SyntaxError, ValueError, TypeError, OverflowError):
                    self.invalid_syntax_dropped += 1
                    return False
                return _normalized_code_key(mut_code) != orig_key
        # 找不到顶层切片(例如跨语句边界)时退回整文件编译比较。
        try:
            mut_code = compile(
                apply_mutant(self.raw, candidate), self.filename, "exec")
        except (SyntaxError, ValueError, TypeError, OverflowError):
            self.invalid_syntax_dropped += 1
            return False
        whole_key = self._whole_orig_key()
        return not (
            whole_key is not None
            and _normalized_code_key(mut_code) == whole_key
        )

    # 只接受允许的 operator 与命中目标行范围的候选;先去重再做编译等价性检查,
    # 等价或语法非法的变异不会进入结果。
    def add(self, operator: str, start: int, end: int,
            mut_bytes: bytes, lineno: int) -> None:
        if operator not in self.allowed or end <= start:
            return
        priority = OPERATORS[operator]["priority"]
        if self.spans is not None and not any(
                s <= lineno <= e for s, e in self.spans):
            return
        orig = self.raw[start:end]
        if orig == mut_bytes:
            return
        key = (start, end, operator, mut_bytes)
        if key in self.seen_keys:
            return
        candidate = MutantCandidate(
            operator=operator, priority=priority,
            byte_start=start, byte_end=end,
            orig_bytes=orig, mut_bytes=mut_bytes, lineno=lineno,
        )
        if not self._compile_and_check_equiv(candidate):
            return
        self.seen_keys.add(key)
        self.candidates.append(candidate)


# 对链式比较按相邻操作数 span 之间的 token 窗口定位比较符,避免误匹配字符串/
# 注释或嵌套表达式中的同类符号;命中后在原字节位置生成边界/取反变异。
def _emit_compare(node: ast.Compare, idx: _SourceIndex,
                  out: _MutantCollector) -> None:
    operands = [node.left, *node.comparators]
    for op, left, right in zip(node.ops, operands, operands[1:], strict=False):
        left_end = idx.node_span(left)[1]
        right_start = idx.node_span(right)[0]
        op_type = type(op)
        phrase: tuple[str, ...]
        if op_type in _CMP_BOUNDARY:
            phrase, boundary, negate = _CMP_BOUNDARY[op_type]
            found = idx.find_op(left_end, right_start, phrase)
            if found:
                s, e, line = found
                out.add("cmp_boundary", s, e, boundary, line)
                out.add("cmp_negate", s, e, negate, line)
        elif op_type in _CMP_EQ:
            phrase, replacement = _CMP_EQ[op_type]
            found = idx.find_op(left_end, right_start, phrase)
            if found:
                s, e, line = found
                out.add("eq_flip", s, e, replacement, line)
        elif op_type in _CMP_IS_IN:
            phrase, replacement = _CMP_IS_IN[op_type]
            found = idx.find_op(left_end, right_start, phrase)
            if found:
                s, e, line = found
                out.add("is_in_flip", s, e, replacement, line)


def _emit_node_mutants(
    node: ast.AST,
    idx: _SourceIndex,
    raw: bytes,
    out: _MutantCollector,
    exclude_int: bool,
) -> None:
    if isinstance(node, ast.Compare):
        _emit_compare(node, idx, out)
    elif isinstance(node, ast.BoolOp):
        word = "and" if isinstance(node.op, ast.And) else "or"
        replacement = b"or" if word == "and" else b"and"
        for left, right in zip(node.values, node.values[1:], strict=False):
            found = idx.find_op(
                idx.node_span(left)[1], idx.node_span(right)[0], (word,))
            if found:
                s, e, line = found
                out.add("boolop_swap", s, e, replacement, line)
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        start, end = idx.node_span(node)
        op_start, op_end = idx.node_span(node.operand)
        out.add("unary_not_drop", start, end,
                b"(" + raw[op_start:op_end] + b")", node.lineno)
    elif isinstance(node, ast.Constant) and type(node.value) is bool:
        start, end = idx.node_span(node)
        out.add("bool_const_flip", start, end,
                b"False" if node.value else b"True", node.lineno)
    elif isinstance(node, ast.Return) and node.value is not None:
        if not (isinstance(node.value, ast.Constant)
                and node.value.value is None):
            start, end = idx.node_span(node)
            out.add("return_none", start, end, b"return None", node.lineno)
    elif isinstance(node, ast.Raise) and node.exc is not None:
        start, end = idx.node_span(node)
        out.add("raise_to_pass", start, end, b"pass", node.lineno)
    elif isinstance(node, ast.BinOp) and isinstance(
            node.op, (ast.Add, ast.Sub)):
        if (not _literal_add_sub_operand(node.left)
                and not _literal_add_sub_operand(node.right)):
            token = "+" if isinstance(node.op, ast.Add) else "-"
            replacement = b"-" if token == "+" else b"+"
            found = idx.find_op(
                idx.node_span(node.left)[1], idx.node_span(node.right)[0],
                (token,))
            if found:
                s, e, line = found
                out.add("arith_add_sub", s, e, replacement, line)
    elif (isinstance(node, ast.Constant)
          and type(node.value) is int and not exclude_int):
        start, end = idx.node_span(node)
        out.add("int_const_inc", start, end,
                f"({node.value + 1})".encode(), node.lineno)


# 跳过类型注解子树;调用参数中的 timeout/sleep 等非逻辑整型会向外传播
# exclude_int,避免生成无业务意义的 ±1 变异。
def _walk_mutants(
    node: ast.AST,
    idx: _SourceIndex,
    raw: bytes,
    out: _MutantCollector,
    annotation_ids: set[int],
    exclude_int: bool = False,
) -> None:
    if id(node) in annotation_ids:
        return
    _emit_node_mutants(node, idx, raw, out, exclude_int)
    if isinstance(node, ast.Call):
        _walk_mutants(node.func, idx, raw, out, annotation_ids, exclude_int)
        callee = node.func
        callee_name = (
            callee.id if isinstance(callee, ast.Name)
            else callee.attr if isinstance(callee, ast.Attribute)
            else None
        )
        call_exclude = exclude_int or callee_name in _NON_LOGIC_INT_CALLS
        for arg in node.args:
            _walk_mutants(arg, idx, raw, out, annotation_ids, call_exclude)
        for kw in node.keywords:
            _walk_mutants(
                kw.value, idx, raw, out, annotation_ids,
                call_exclude or kw.arg in _NON_LOGIC_INT_KWARGS)
        return
    for child in ast.iter_child_nodes(node):
        _walk_mutants(child, idx, raw, out, annotation_ids, exclude_int)


def generate_mutants(
    source: bytes | str,
    *,
    tier: str = "core",
    filename: str = "<ripple-mutant>",
    line_spans: tuple[tuple[int, int], ...] | list[tuple[int, int]]
    | None = None,
) -> list[MutantCandidate]:
    return list(generate_mutants_detailed(
        source, tier=tier, filename=filename,
        line_spans=line_spans).candidates)


def generate_mutants_detailed(
    source: bytes | str,
    *,
    tier: str = "core",
    filename: str = "<ripple-mutant>",
    line_spans: tuple[tuple[int, int], ...] | list[tuple[int, int]]
    | None = None,
) -> MutationGeneration:
    if tier not in VALID_TIERS:
        raise ValueError(f"unknown operator tier: {tier!r}")
    raw = source.encode("utf-8") if isinstance(source, str) else source
    spans = None
    if line_spans is not None:
        spans = tuple(sorted({
            (int(start), int(end))
            for start, end in line_spans
            if int(end) >= int(start)
        }))
    # 结果只依赖源码哈希、tier 和行范围;缓存避免同一文件在多个 span/调用
    # 反复生成并编译变异体。
    cache_key = (hashlib.sha256(raw).hexdigest(), tier, spans)
    cached = _GENERATION_CACHE.get(cache_key)
    if cached is not None:
        return cached
    idx = _SourceIndex(raw, filename)
    allowed = set(TIER_CORE) | (TIER_ALL_EXTRA if tier == "all" else set())
    collector = _MutantCollector(raw, filename, allowed, spans, idx=idx)
    _walk_mutants(idx.tree, idx, raw, collector, _collect_annotation_ids(idx.tree))
    collector.candidates.sort(key=lambda c: (
        c.byte_start, c.byte_end, c.priority, c.operator))
    generation = MutationGeneration(
        candidates=tuple(collector.candidates),
        invalid_syntax_dropped=collector.invalid_syntax_dropped,
    )
    _GENERATION_CACHE.put(cache_key, generation)
    return generation
