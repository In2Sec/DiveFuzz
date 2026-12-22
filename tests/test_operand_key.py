"""
The duplicate check of -e: when do two instructions count as the same one?

They do if the opcode and every input are the same. An input that the check
does not know about makes different instructions look the same, and the
generator then loses them without any error message: all loads with the same
base register, all accesses to CSRs, and so on. So the parser's opcode table is
compared with formats.py, and every kind of input has a test here.

Spike is replaced by a register file, CSRs and a memory in Python.
"""

import re
import struct
from types import SimpleNamespace

import pytest

from generator.instr_generator.formats import INSTRUCTION_FORMATS
from generator.reg_analyzer.instruction_parser import InstructionParser
from generator.reg_analyzer.instruction_validator import InstructionValidator
from generator.reg_analyzer.riscv_compiler import RiscvCompiler
from generator.reg_analyzer.stateful_xor_cache import StatefulXORCache
from generator.reg_analyzer.xor_cache import XORCache, operand_key

A1, A2, T1, T6 = 11, 12, 6, 31  # register numbers
FRM, MSCRATCH = 0x002, 0x340  # CSR addresses


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------

# A register of its own for each placeholder, with the parser's index for it
# (f registers are 32-63).
REGISTERS = {
    "RD": ("a0", 10), "RS1": ("t1", 6), "RS2": ("t2", 7), "RS3": ("t3", 28), "T6": ("t6", 31),
    "FRD": ("fa0", 42), "FRS1": ("ft1", 33), "FRS2": ("ft2", 34), "FRS3": ("ft3", 35),
}  # fmt: skip


def _checked_instructions():
    """Mnemonic and format of every instruction that reaches the duplicate check."""
    for ext, instrs in INSTRUCTION_FORMATS.items():
        if ext in ("RV_V", "ILL"):  # not checked at all
            continue
        for name, fmt in instrs.items():
            # Jumps and branches are generated together with their target, and
            # the generator skips compressed instructions.
            if "LABEL" in fmt["variables"] or fmt["category"] == "JUMP" or name.startswith("c."):
                continue
            yield name, fmt["format"]


def test_parser_finds_every_operand():
    wrong, count = [], 0
    for name, fmt in _checked_instructions():
        count += 1
        text, sources, dests, literals = fmt, [], [], []
        for placeholder in re.findall(r"\{(\w+)\}", fmt):
            if placeholder in REGISTERS:
                value, index = REGISTERS[placeholder]
                (dests if placeholder in ("RD", "FRD") else sources).append(index)
            else:
                value = "mscratch" if placeholder == "CSR" else str(len(text))
                literals.append(value)
            text = text.replace("{" + placeholder + "}", value)
        literals += [op for op in ("dyn", "0x30500073") if op in fmt]

        _, found_sources, found_dests, _ = InstructionParser.parse_instruction_full(text)
        found = (found_sources, found_dests, list(InstructionParser.literal_operands(text)))
        if found != (sources, dests, literals):
            wrong.append(f"{text!r}: found {found}, expected {(sources, dests, literals)}")
    assert count > 200
    assert not wrong, f"{len(wrong)} instructions:\n" + "\n".join(wrong[:20])


@pytest.mark.parametrize(
    "instruction, literals",
    [
        ("ld a0, -16(t6)", ("-16",)),
        ("csrrw a0, mscratch, t1", ("mscratch",)),
        ("csrrwi a0, mscratch, 3", ("mscratch", "3")),
        ("fadd.d fa0, fa1, fa2, dyn", ("dyn",)),
        ("lui a0, 0x12345", ("0x12345",)),
        ("lr.w a0, (t6)", ()),
        ("add a0, a1, a2", ()),
        ("label_1: addi a0, a1, -5", ("-5",)),
        ("fence", ()),
    ],
)
def test_literal_operands(instruction, literals):
    assert InstructionParser.literal_operands(instruction) == literals


# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "one, other",
    [
        (((), (2, 0)), ((), (0, 1))),  # small values
        (((), (1, 2)), ((), (2, 1))),  # order
        (((), (5, 5)), ((), (9, 9))),  # equal values must not cancel out
        (((), (1 << 40,)), ((), (1 << 50,))),  # high half
        (((), (0,)), ((), (0, 0))),  # number of values
        ((("0",), (7,)), (("8",), (7,))),  # offset
        ((("mscratch",), (7, 0)), (("sscratch",), (7, 0))),  # CSR name
        ((("7",), ()), ((), (7,))),  # literal or value
    ],
)
def test_different_inputs_have_different_keys(one, other):
    assert operand_key(*one) != operand_key(*other)


def test_key_is_the_same_in_every_process():
    # The workers share the filter and xor_cache.bloom keeps it for later runs.
    # If this value has to change, change _FILE_MAGIC in xor_cache.py as well.
    assert operand_key(("-16",), (0x80002000, 2**64 - 1)) == 0xA5B21ECB1FCE0156


def test_combined_hash_uses_all_bits():
    combine = StatefulXORCache(size_mb=0.1).compute_combined_hash
    one_bit_set = [0] + [1 << bit for bit in range(64)]
    assert len({combine(key, 0) for key in one_bit_set}) == 65
    assert len({combine(0, context) for context in one_bit_set}) == 65


# ---------------------------------------------------------------------------
# Validator
# ---------------------------------------------------------------------------


class FakeSpike:
    """The state that SpikeSession shows to the validator, set by the test."""

    def __init__(self):
        self.xpr, self.fpr, self.csr, self.memory = [0] * 32, [0] * 32, {}, {}
        self.prv = 3
        self.checkpoint_set = False
        self.executed = 0

    def get_xpr(self, index):
        return self.xpr[index]

    def get_fpr(self, index):
        return self.fpr[index]

    def get_csr(self, address):
        return self.csr.get(address, 0)

    def read_memory(self, address, size):
        return bytes(self.memory.get(address + i, 0) for i in range(size))

    def get_privilege_state(self):
        return SimpleNamespace(prv=self.prv, v=False)

    def get_reservation_state(self):
        return SimpleNamespace(valid=False, address=0)

    def set_checkpoint(self):
        self.checkpoint_set = True

    def execute_sequence(self, codes, sizes):
        self.executed += 1

    def confirm_instruction(self):
        self.checkpoint_set = False

    def was_last_execution_trapped(self):
        return False

    def get_last_trap_handler_steps(self):
        return 0


@pytest.fixture(params=[XORCache, StatefulXORCache])
def cache(request):
    cache = request.param(size_mb=0.1)
    cache.create()
    yield cache
    cache.cleanup()


@pytest.fixture
def spike():
    spike = FakeSpike()
    spike.xpr[T6] = 0x80002000
    return spike


@pytest.fixture
def validator(spike, cache, tools):
    compiler = RiscvCompiler(as_cmd=tools[0], objcopy_cmd=tools[1], default_march="rv64gc")
    encoder = SimpleNamespace(encode_sequence=compiler.compile_instruction_sequence)
    return InstructionValidator(spike_session=spike, xor_cache=cache, encoder=encoder)


def _accepted(validator, instruction, **kwargs):
    return validator.validate_instruction(instruction, **kwargs)[0]


def test_same_inputs_are_a_duplicate(validator, spike):
    spike.xpr[A1], spike.xpr[A2] = 5, 9
    assert _accepted(validator, "add a0, a1, a2")
    assert not _accepted(validator, "add a0, a1, a2")
    spike.xpr[A2] = 10
    assert _accepted(validator, "add a0, a1, a2")
    assert spike.executed == 2


def test_register_names_are_no_input(validator, spike):
    # Diversity is about the values an instruction works on.
    spike.xpr[A1] = spike.xpr[T1] = 5
    assert _accepted(validator, "slli a0, a1, 3")
    assert not _accepted(validator, "slli a2, t1, 3")


@pytest.mark.parametrize(
    "one, other",
    [
        ("ld a0, 0(t6)", "ld a0, 8(t6)"),  # both load 0
        ("sd a1, 0(t6)", "sd a1, 8(t6)"),
        ("flw fa0, 0(t6)", "flw fa0, 4(t6)"),
        ("csrrw a0, mscratch, t1", "csrrw a0, sscratch, t1"),  # both CSRs are 0
        ("csrrsi a0, mscratch, 1", "csrrsi a0, mscratch, 2"),
        ("addiw a0, a1, 1", "addiw a0, a1, 2"),
        ("fadd.d fa0, fa1, fa2, rtz", "fadd.d fa0, fa1, fa2, rup"),
    ],
)
def test_literal_operands_are_inputs(validator, one, other):
    assert _accepted(validator, one)
    assert _accepted(validator, other)
    assert not _accepted(validator, one)
    assert not _accepted(validator, other)


def test_all_bits_of_a_register_are_inputs(validator, spike):
    for bit in range(64):
        spike.xpr[A1] = 1 << bit
        assert _accepted(validator, "xori a0, a1, 0"), f"bit {bit}"


def test_csr_content_is_an_input(validator, spike):
    for instruction in ("csrrs a0, mscratch, t1", "csrrci a0, mscratch, 4"):
        for value in (0, 1 << 63):
            spike.csr[MSCRATCH] = value
            assert _accepted(validator, instruction), (instruction, value)
            assert not _accepted(validator, instruction), (instruction, value)


@pytest.mark.parametrize(
    "instruction, address, size",
    [
        ("ld a0, -16(t6)", 0x80002000 - 16, 8),
        ("lw a0, 2044(t6)", 0x80002000 + 2044, 4),
        ("lbu a0, -2048(t6)", 0x80002000 - 2048, 1),
        ("fld fa0, 8(t6)", 0x80002000 + 8, 8),
        ("lr.w a0, (t6)", 0x80002000, 4),
        ("amoadd.d a0, a1, (t6)", 0x80002000, 8),
    ],
)
def test_loaded_data_is_an_input(validator, spike, instruction, address, size):
    assert _accepted(validator, instruction)
    spike.memory[address + size - 1] = 0x80  # last byte that is loaded
    assert _accepted(validator, instruction)
    spike.memory[address + size] = spike.memory[address - 1] = 0xFF  # its neighbours
    assert not _accepted(validator, instruction)


def test_context_is_an_input_of_the_stateful_cache(validator, spike, cache):
    different = isinstance(cache, StatefulXORCache)
    assert _accepted(validator, "fadd.d fa0, fa1, fa2, dyn")
    spike.csr[FRM] = 2
    assert _accepted(validator, "fadd.d fa0, fa1, fa2, dyn") == different
    assert _accepted(validator, "ld a0, 0(t6)")
    spike.prv = 1
    assert _accepted(validator, "ld a0, 0(t6)") == different


def test_allow_duplicate(validator, spike):
    assert _accepted(validator, "fence", allow_duplicate=True)
    assert _accepted(validator, "fence", allow_duplicate=True)
    assert not _accepted(validator, "fence")
    assert spike.executed == 2


def test_allow_duplicate_keeps_the_bug_filters(validator, spike):
    validator.precision_registry = SimpleNamespace(
        check_pre_execution=lambda ctx: "known bug" if ctx.opcode == "div" else None,
        check_post_execution=lambda ctx: None,
    )
    assert not _accepted(validator, "div a0, a1, a2", allow_duplicate=True)
    assert _accepted(validator, "mul a0, a1, a2", allow_duplicate=True)
    assert spike.executed == 1


# ---------------------------------------------------------------------------
# xor_cache.bloom
# ---------------------------------------------------------------------------


def test_saved_filter_is_restored(cache, tmp_path):
    file = str(tmp_path / "xor_cache.bloom")
    assert cache.check_and_add("add", 1)
    cache.save(file)
    cache._zero_memory()
    cache.load(file)
    assert not cache.check_and_add("add", 1)
    assert cache.check_and_add("add", 2)


def test_filter_of_an_older_version_is_ignored(cache, tmp_path, capsys):
    # Its keys were computed in another way: a full one would reject everything.
    file = tmp_path / "xor_cache.bloom"
    header = struct.pack("<QII", cache.size_bits, cache._size_bytes, cache.num_hashes)
    file.write_bytes(header + b"\xff" * cache._size_bytes)
    cache.load(str(file))
    assert cache.check_and_add("add", 1)
    assert "starting with an empty XOR cache" in capsys.readouterr().out
