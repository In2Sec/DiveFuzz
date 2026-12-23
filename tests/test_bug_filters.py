"""
M-1 rejects misaligned loads and stores, and no other instruction. A sequence
that only works as a whole is checked instruction by instruction.
"""

import re
from types import SimpleNamespace

import pytest

from generator.bug_filter import FilterResult, create_registry_for_architecture, pre_execution_filter
from generator.bug_filter.arch.xs_filters import m1_misaligned_filter
from generator.bug_filter.context import FilterContext
from generator.instr_generator.formats import INSTRUCTION_FORMATS
from generator.instr_generator.memory_manager import MemoryAccessManager
from generator.reg_analyzer.instruction_validator import InstructionValidator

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


class CountingSpike:
    """Every register holds the number of instructions that ran since the last rollback."""

    ran = 0

    def execute_sequence(self, codes, sizes, max_steps):
        self.ran += len(codes)

    def restore_checkpoint_and_reset(self):
        self.ran = 0

    def get_xpr(self, register):
        return self.ran


@pytest.mark.parametrize("rejected, passes", [(None, True), ("csrrs", False), ("mret", False)])
def test_a_sequence_is_checked_instruction_by_instruction(rejected, passes):
    seen = []

    @pre_execution_filter(name="recorder")
    def recorder(ctx):
        seen.append((ctx.opcode, ctx.s_pre.get_xpr(5)))
        return FilterResult.reject("test") if ctx.opcode == rejected else FilterResult.accept()

    registry = create_registry_for_architecture("xs")
    registry.register(recorder)
    spike = CountingSpike()
    validator = InstructionValidator(
        spike_session=spike,
        encoder=SimpleNamespace(encode_sequence=lambda instruction: [(0x13, 4)]),
        precision_registry=registry,
        bug_filter_enable=False,
    )
    sequence = ("lui t5, 2", "wfi", "csrrs zero, mstatus, t5", "mret")
    assert validator.passes_filters(sequence) == passes
    # Every filter sees the state that the instructions before lead to. Spike
    # would keep waiting after a rollback of wfi, so that one is not run.
    expected = [("lui", 0), ("wfi", 1), ("csrrs", 1), ("mret", 2)]
    names = [name for name, _ in expected]
    assert seen == (expected if passes else expected[: names.index(rejected) + 1])
    assert spike.ran == 0  # taken back
