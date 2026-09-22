
import builtins

import pytest

from rippletest.probe import operators
from rippletest.probe.operators import (
    apply_mutant,
    generate_mutants,
    generate_mutants_detailed,
)


def _ops(source, tier="core"):
    return [c.operator for c in generate_mutants(source, tier=tier)]


def test_core_and_all_tiers_include_expected_operators():
    src = (
        "def f(a, b, xs):\n"
        "    if a >= b and a is not None:\n"
        "        raise ValueError('x')\n"
        "    if not a:\n"
        "        return False\n"
        "    if a in xs:\n"
        "        return a + b\n"
        "    return 10\n"
    )
    core = _ops(src, "core")
    assert "cmp_boundary" in core
    assert "cmp_negate" in core
    assert "is_in_flip" in core
    assert "boolop_swap" in core
    assert "unary_not_drop" in core
    assert "bool_const_flip" in core
    assert "raise_to_pass" in core
    assert "return_none" in core
    assert "eq_flip" not in core
    assert "arith_add_sub" not in core
    assert "int_const_inc" not in core
    all_ops = _ops(src, "all")
    assert "arith_add_sub" in all_ops
    assert "int_const_inc" in all_ops
    with pytest.raises(ValueError):
        generate_mutants(src, tier="bogus")


def test_string_literal_add_sub_skipped_and_raise_to_pass():
    string_src = "def f(s):\n    return 'prefix_' + s\n"
    assert "arith_add_sub" not in _ops(string_src, "all")
    seq_src = "def f(xs):\n    return xs + [1]\n"
    assert "arith_add_sub" not in _ops(seq_src, "all")

    raise_src = "def f():\n    raise ValueError('x')\n"
    cands = [c for c in generate_mutants(raise_src)
             if c.operator == "raise_to_pass"]
    assert len(cands) == 1
    c = cands[0]
    assert raise_src.encode()[c.byte_start:c.byte_end] == b"raise ValueError('x')"
    assert c.mut_bytes == b"pass"
    assert apply_mutant(raise_src.encode(), c) == (
        b"def f():\n    pass\n")


# 嵌套二元表达式外层运算符位于子节点 span 之间,需靠 gap token 精确命中外层 '+',
# 不能误改内层括号中的 '+'。
def test_nested_binop_gap_tokenization():
    src = "def f(a, b, c):\n    return (a + b) + c\n"
    cands = [c for c in generate_mutants(src, tier="all")
             if c.operator == "arith_add_sub"]
    raw = src.encode()
    outer_plus = raw.rindex(b"+")
    outer = [c for c in cands if c.byte_start == outer_plus]
    assert len(outer) == 1
    assert outer[0].orig_bytes == b"+"
    assert outer[0].mut_bytes == b"-"
    assert apply_mutant(raw, outer[0]) == (
        b"def f(a, b, c):\n    return (a + b) - c\n")
    assert len(cands) == 2


# 链式比较每个比较符都生成候选;源码含多字节 UTF-8 时 byte_start 必须按原始
# 字节计数,替换后仍需保留中文并可编译。
def test_chained_compare_skipped_and_utf8_offsets(tmp_path):
    chain = "def f(x):\n    return 0 <= x < 10\n"
    chain_muts = [c for c in generate_mutants(chain)
                  if c.operator == "cmp_boundary"]
    assert len(chain_muts) == 2
    assert {c.orig_bytes for c in chain_muts} == {b"<=", b"<"}

    src = 'def f(x):\n    return "中文" if x >= 1 else ""\n'
    raw = src.encode("utf-8")
    cands = [c for c in generate_mutants(raw)
             if c.operator == "cmp_boundary"]
    assert len(cands) == 1
    c = cands[0]
    expected = raw.index(b">=")
    assert c.byte_start == expected
    assert c.orig_bytes == b">="
    mutated = apply_mutant(raw, c)
    assert "中文".encode() in mutated
    compile(mutated, str(tmp_path / "x.py"), "exec")


def test_all_operator_edits_compile(tmp_path):
    src = (
        "def f(a, b, xs, timeout=10):\n"
        "    x = (a + b) - 1\n"
        "    y = not a\n"
        "    if x > 2 and a <= b:\n"
        "        return False\n"
        "    if a != b or a not in xs:\n"
        "        raise RuntimeError('bad')\n"
        "    return x\n"
    )
    raw = src.encode()
    cands = generate_mutants(raw, tier="all")
    assert cands
    for cand in cands:
        mutated = apply_mutant(raw, cand)
        compile(mutated, str(tmp_path / "mut.py"), "exec")


# time.sleep(10) 与 timeout=5 属于非逻辑整型配置,不做 ±1 变异;True 是 bool
# 也不应被当成整数产生 int_const_inc。
def test_int_constant_skips_timeout_keyword_and_true_is_not_int():
    src = (
        "import time\n"
        "def f(cb):\n"
        "    time.sleep(10)\n"
        "    return cb(timeout=5), True, 7\n"
    )
    cands = [c for c in generate_mutants(src, tier="all")
             if c.operator == "int_const_inc"]
    values = [apply_mutant(src.encode(), c) for c in cands]
    assert any(b"(8)" in v for v in values)
    assert not any(b"(11)" in v or b"(6)" in v for v in values)
    assert all(c.orig_bytes != b"True" for c in cands)


# 强制 compile 抛 SyntaxError 模拟候选变异后语法非法,验证 detailed 生成会丢弃
# 该候选并累计 invalid_syntax_dropped,同文件其他合法变异仍保留。
def test_detailed_generation_counts_compile_precheck_drops(monkeypatch):
    real_compile = builtins.compile

    def fake_compile(source, filename, mode, *args, **kwargs):
        if isinstance(source, (bytes, bytearray)) and b"False" in source:
            raise SyntaxError("forced precheck drop")
        return real_compile(source, filename, mode, *args, **kwargs)

    monkeypatch.setattr(operators, "compile", fake_compile, raising=False)
    monkeypatch.setattr(builtins, "compile", fake_compile)
    gen = generate_mutants_detailed(
        "def f():\n    return True\n", filename="x.py")
    assert gen.invalid_syntax_dropped >= 1
    assert all(c.operator != "bool_const_flip" for c in gen.candidates)
    assert any(c.operator == "return_none" for c in gen.candidates)
