"""
HybridEncoder's fast path must agree with the assembler it replaces.

For every CSR name the generator can emit (plus names no assembler knows),
every Zicsr instruction, the FP CSR pseudo-instructions, nop and fence.i:
whenever the fast path returns a code, the assembler must accept the
instruction and produce the same code; whenever the assembler accepts one of
these forms, the fast path must handle it too (otherwise nothing is gained).
"""

import inspect
import shutil
from pathlib import Path

import pytest

from generator.instr_generator.variables import csr_range
from generator.reg_analyzer.hybrid_encoder import HybridEncoder
from generator.reg_analyzer.riscv_compiler import RiscvCompiler

DEFAULT_MARCH = inspect.signature(HybridEncoder.__init__).parameters["march"].default
REGS = ["zero", "ra", "sp", "fp", "s0", "a0", "t6", "x0", "x5", "x31"]
BOGUS_CSRS = ["notacsr", "x5", "csr_does_not_exist"]


@pytest.fixture(scope="module")
def tools(assembler):
    if not assembler:
        pytest.skip("needs riscv64-unknown-elf-as")
    objcopy = Path(assembler).with_name(Path(assembler).name.replace("-as", "-objcopy"))
    objcopy = str(objcopy) if objcopy.exists() else shutil.which("riscv64-unknown-elf-objcopy")
    if not objcopy:
        pytest.skip("needs riscv64-unknown-elf-objcopy")
    return assembler, objcopy


@pytest.fixture
def encoder(tools, monkeypatch):
    monkeypatch.setattr(HybridEncoder, "_compile_cache", {})
    monkeypatch.setattr(HybridEncoder, "_csr_address_cache", {})
    enc = HybridEncoder.__new__(HybridEncoder)  # no instr_dict.json needed
    enc.compiler = RiscvCompiler(as_cmd=tools[0], objcopy_cmd=tools[1], default_march=DEFAULT_MARCH)
    return enc


def _assemble(tools, instruction):
    compiler = RiscvCompiler(as_cmd=tools[0], objcopy_cmd=tools[1], default_march=DEFAULT_MARCH)
    try:
        return compiler.compile_instruction(instruction)
    except RuntimeError:
        return None


def _cases():
    for name in list(csr_range) + BOGUS_CSRS:
        for op in ("csrrw", "csrrs", "csrrc"):
            yield f"{op} a0, {name}, t1"
        for op in ("csrrwi", "csrrsi", "csrrci"):
            yield f"{op} a0, {name}, 17"
    for rd in REGS:
        for rs in REGS:
            yield f"csrrw {rd}, mscratch, {rs}"
        yield f"frrm {rd}"
        yield f"frflags {rd}"
        yield f"fsrm {rd}, t2"
        yield f"fsflags {rd}, t2"
        yield f"fsrm {rd}"
        yield f"fsflags {rd}"
    for imm in ("0", "31", "32", "-1"):
        yield f"csrrwi a0, mscratch, {imm}"
    yield from LEFT_TO_ASSEMBLER
    yield from ("nop", "fence.i", "csrrw fa0, mscratch, t1", "csrrw A0, mscratch, t1")


# Valid forms the generator does not emit; the fast path leaves them to the
# assembler on purpose (numeric CSR addresses, non-decimal immediates).
LEFT_TO_ASSEMBLER = ["csrrw a0, 0x340, t1", "csrrwi a0, mscratch, 0x1f", "csrrwi a0, mscratch, 07"]


def test_fast_path_matches_assembler(encoder, tools):
    wrong, missed = [], []
    for instruction in _cases():
        fast = encoder._encode_fast(instruction)
        expected = _assemble(tools, instruction)
        if fast is not None and fast != expected:
            wrong.append(f"{instruction!r}: fast {fast:#010x}, assembler {expected and hex(expected)}")
        if fast is None and expected is not None and instruction not in LEFT_TO_ASSEMBLER:
            missed.append(instruction)
    assert not wrong, "\n".join(wrong[:20])
    assert not missed, f"{len(missed)} accepted by the assembler but not handled: {missed[:20]}"
