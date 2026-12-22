"""How the generator uses the duplicate check of -e. Spike is not needed here."""

import os
import random
from types import SimpleNamespace

import numpy as np
import pytest

from generator.asm_template_manager.ext_list import allowed_ext
from generator.asm_template_manager.riscv_asm_syntex import ArchConfig
from generator.config.config_manager import MAX_MUTATE_TIME
from generator.core.generator import generate_instrs
from generator.instr_generator import get_instruction_format

INSTRUCTIONS = 200


@pytest.fixture
def run(monkeypatch, tmp_path):
    """
    Generate one seed with a validator that takes everything for a duplicate, as
    after many seeds, and return its calls and the paths of the ELF templates.
    """
    calls, elf_paths = [], []

    def validate_instruction(self, instruction, allow_duplicate=False):
        calls.append((instruction, allow_duplicate))
        return (True, 4) if allow_duplicate else (False, 0)

    def generate_nop_elf(template, instr_number, elf_path):
        elf_paths.append(elf_path)
        return elf_path

    session = SimpleNamespace(initialize=lambda: True, cleanup=lambda: None)
    replacements = {
        "SPIKE_ENGINE_AVAILABLE": True,
        "generate_nop_elf": generate_nop_elf,
        "SpikeSession": lambda *args: session,
        "XORCache": SimpleNamespace(from_worker_state=lambda state: None),
        "HybridEncoder": lambda **kwargs: object(),
    }
    for name, replacement in replacements.items():
        monkeypatch.setattr(generate_instrs, name, replacement)
    monkeypatch.setattr(generate_instrs.InstructionValidator, "validate_instruction", validate_instruction)
    monkeypatch.setattr(allowed_ext, "allowed_ext", [])  # restored after the test
    monkeypatch.setattr(allowed_ext, "special_probabilities", {})
    allowed_ext.setup_ext("rocket")
    random.seed(0)
    np.random.seed(0)

    generate_instrs.generate_instructions(
        instr_number=INSTRUCTIONS,
        seed_times=7,
        eliminate_enable=True,
        is_rv32=False,
        arch=ArchConfig(),
        template_type="rocket",
        out_dir=str(tmp_path),
        xor_cache_state={},
        architecture="xs",
        jump_enable=False,
    )
    return SimpleNamespace(calls=calls, elf_paths=elf_paths)


def test_duplicates_do_not_change_the_instruction_mix(run):
    # Which instructions a seed contains is up to the extension weights. An
    # instruction with few possible inputs (frrm, lr.w) or none (fence, ecall)
    # must not vanish once all of them were used.
    accepted = [instruction for instruction, allow_duplicate in run.calls if allow_duplicate]
    assert len(accepted) == INSTRUCTIONS

    without_operands = 0
    attempts = []
    for instruction, allow_duplicate in run.calls:
        attempts.append((instruction.split()[0], allow_duplicate))
        if not allow_duplicate:
            continue
        name = attempts[0][0]
        has_operands = bool(get_instruction_format(name)["variables"]) and name != "fence"
        # Other operands are tried first, the last attempt may repeat old ones.
        tries = MAX_MUTATE_TIME if has_operands else 1
        assert attempts == [(name, False)] * (tries - 1) + [(name, True)]
        without_operands += not has_operands
        attempts = []
    assert without_operands > 0


def test_generators_running_at_the_same_time_use_different_files(run):
    # Every run counts its seeds from 0, and /dev/shm belongs to the whole machine.
    assert len(run.elf_paths) == 1
    assert str(os.getpid()) in os.path.basename(run.elf_paths[0])
