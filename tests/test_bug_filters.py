"""M-1 rejects misaligned loads and stores, and no other instruction."""

import re
from types import SimpleNamespace

import pytest

from generator.bug_filter.arch.xs_filters import m1_misaligned_filter
from generator.bug_filter.context import FilterContext
from generator.instr_generator.formats import INSTRUCTION_FORMATS
from generator.instr_generator.memory_manager import MemoryAccessManager

BASE = 0x80002000


def _rejects(instruction, register_value):
    """Run M-1 on the instruction with the same value in every register."""
    opcode, *operands = instruction.split()
    ctx = FilterContext(
        opcode=opcode,
        operands=[operand.rstrip(",") for operand in operands],
        s_pre=SimpleNamespace(get_xpr=lambda index: register_value),
    )
    return m1_misaligned_filter.should_apply(ctx) and m1_misaligned_filter.check(ctx).should_filter


def test_only_loads_and_stores_are_rejected():
    # sub, sll, slt, sra, ... start with "s" like the stores: their second
    # source register was taken for an address, so every shift by an amount
    # that is no multiple of 4 was lost.
    rejected = [
        name
        for ext, instrs in INSTRUCTION_FORMATS.items()
        if ext not in ("RV_V", "ILL")
        for name, fmt in instrs.items()
        if "(" not in fmt["format"]
        and _rejects(re.sub(r"\{\w*(RD|RS\d)\w*\}", "a1", fmt["format"]), register_value=1)
    ]
    assert not rejected


@pytest.mark.parametrize("op", [op for op in MemoryAccessManager.ACCESS_WIDTH if not op.startswith("c.")])
def test_loads_and_stores_must_be_aligned(op):
    width = MemoryAccessManager.ACCESS_WIDTH[op]
    data = "fa0" if op.startswith("f") else "a0"
    for offset in range(-16, 16):
        misaligned = offset % width != 0
        assert _rejects(f"{op} {data}, {offset}(t6)", BASE) == misaligned
        assert _rejects(f"{op} {data}, 0(t6)", BASE + offset) == misaligned


@pytest.mark.parametrize("ordering", ["", ".aq", ".rl", ".aqrl"])
def test_lr_sc_must_be_aligned(ordering):
    for operation in ("lr.{} a0, (t6)", "sc.{} a0, a1, (t6)"):
        for size, width in (("w", 4), ("d", 8)):
            instruction = operation.format(size + ordering)
            assert not _rejects(instruction, BASE)
            assert _rejects(instruction, BASE + width // 2)
