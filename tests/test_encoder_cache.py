"""The compiler fallback of HybridEncoder runs once per distinct instruction text."""

import pytest

from generator.reg_analyzer.hybrid_encoder import HybridEncoder


class RejectingEncoder:
    def encode(self, instruction):
        raise ValueError("not handled by the fast encoder")


class CountingCompiler:
    as_cmd, objcopy_cmd, default_march = "as", "objcopy", "rv64gc"

    def __init__(self):
        self.calls = []

    def compile_instruction(self, instruction):
        self.calls.append(("single", instruction))
        if instruction == "bad":
            raise RuntimeError("assembler error")
        return 0x0000100F

    def compile_instruction_sequence(self, instruction):
        self.calls.append(("sequence", instruction))
        if instruction == "bad":
            raise RuntimeError("assembler error")
        return [(0x0000100F, 4)]


@pytest.fixture
def encoder(monkeypatch):
    monkeypatch.setattr(HybridEncoder, "_compile_cache", {})
    enc = HybridEncoder.__new__(HybridEncoder)  # skip loading instr_dict.json
    enc.encoder = RejectingEncoder()
    enc.compiler = CountingCompiler()
    enc.quiet = True
    enc.stats = {"encoder_success": 0, "fallback_used": 0, "total_calls": 0}
    return enc


def test_repeated_instruction_is_compiled_once(encoder):
    first = encoder.encode_sequence("fence.i")
    first.append("caller may modify its copy")
    assert encoder.encode_sequence("fence.i") == [(0x0000100F, 4)]
    assert encoder.encode("fence.i") == 0x0000100F
    assert encoder.encode("fence.i") == 0x0000100F
    assert encoder.compiler.calls == [("sequence", "fence.i"), ("single", "fence.i")]


def test_failures_are_cached(encoder):
    for _ in range(3):
        with pytest.raises(RuntimeError, match="assembler error"):
            encoder.encode_sequence("bad")
    assert encoder.compiler.calls == [("sequence", "bad")]


def test_compiler_settings_are_part_of_the_key(encoder):
    encoder.encode("fence.i")
    encoder.compiler.default_march = "rv32gc"
    encoder.encode("fence.i")
    assert len(encoder.compiler.calls) == 2
