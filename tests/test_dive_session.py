"""How -e puts a program together. Spike is replaced here, so it need not be built."""

import os
import random
from types import SimpleNamespace

import numpy as np
import pytest

from generator.asm_template_manager import create_template_instance
from generator.asm_template_manager.ext_list import allowed_ext
from generator.asm_template_manager.riscv_asm_syntex import ArchConfig
from generator.core.generator import generate_instrs
from generator.core.generator.register_history import RegisterHistory
from generator.dive import BehaviorCounts, is_state_change
from generator.dive import session as dive_session
from generator.dive.behavior import Execution
from generator.dive.machine_state import StateChanges
from generator.reg_analyzer.hybrid_encoder import CompiledSequence
from generator.reg_analyzer.instruction_parser import InstructionParser
from test_dive_choice import T6, view

INSTRUCTIONS = 200


class FakeTrials:
    """Every instruction leaves the machine state as it is, and runs without a trap by default."""

    survive = True
    cause = None

    def __init__(self, validator, core):
        self.executed = 0

    def view(self):
        return view()

    def encode(self, instructions):
        return [(0x13, 4)] * len(instructions)

    def run(self, instruction, before):
        opcode, sources, dests, _ = InstructionParser.parse_instruction_full(instruction)
        return Execution(
            instruction=instruction, opcode=opcode,
            literals=tuple(InstructionParser.literal_operands(instruction)), sources=tuple(sources),
            source_values=tuple(r * 0x9E3779B97F4A7C15 % (1 << 64) for r in sources),
            dests=tuple(dests), dest_values=tuple(random.getrandbits(64) for _ in dests),
            before=before, raised=0, cause=self.cause,
        )  # fmt: skip

    def survives(self, instructions):
        return self.survive

    def survives_code(self, code, max_steps=0):
        return self.survive

    def execute(self, code, max_steps=0):
        self.executed += len(code)

    def touches_program(self, instruction):
        return "(sp)" in instruction


@pytest.fixture(autouse=True)
def fake_spike(monkeypatch):
    monkeypatch.setattr(dive_session, "Trials", FakeTrials)
    monkeypatch.setattr(FakeTrials, "survive", True)
    random.seed(0)
    np.random.seed(0)


@pytest.fixture
def counts():
    table = BehaviorCounts.create()
    yield table
    table.close()


@pytest.fixture
def make_session(counts):
    """A session for the given validate_instruction(), which takes everything by default."""

    def make(
        validate=lambda instruction, allow_duplicate=False: (True, 4), extensions=("RV_I", "RV_M")
    ):
        spike = SimpleNamespace(
            get_xpr=lambda register: T6, was_last_execution_trapped=lambda: False
        )
        validator = SimpleNamespace(
            spike_session=spike,
            precision_registry=None,
            validate_instruction=validate,
            passes_filters=lambda instructions: True,
        )
        return dive_session.DiveSession(
            validator, counts, histories=tuple(RegisterHistory() for _ in range(4)),
            weights={extension: 1 / len(extensions) for extension in extensions},
            template=create_template_instance(ArchConfig(), "xiangshan", dive=True),
        )  # fmt: skip

    return make


# ------------------------------------------------------------------
# Instructions
# ------------------------------------------------------------------


def test_rare_behavior_is_preferred(make_session, counts, monkeypatch):
    def different_behaviors(candidates):
        monkeypatch.setattr(dive_session.DiveSession, "CANDIDATES", candidates)
        counts._counts[:] = 0
        dive = make_session()
        for _ in range(INSTRUCTIONS):
            assert dive.next_instruction("add", "RV_I")
        return np.count_nonzero(counts._counts)

    assert different_behaviors(16) > 1.2 * different_behaviors(1)


def test_known_inputs_are_only_used_if_nothing_else_is_left(make_session, counts):
    # An instruction with few possible inputs (frrm, lr.w) must not vanish from
    # all seeds once every input was used, and the program must not end early
    calls = []

    def only_duplicates(instruction, allow_duplicate=False):
        calls.append(allow_duplicate)
        return (True, 4) if allow_duplicate else (False, 0)

    dive = make_session(only_duplicates)
    counts._counts[:] = 1  # no behavior is new, or known inputs would do
    refused = 0
    for _ in range(INSTRUCTIONS):
        calls.clear()
        assert dive.next_instruction("add", "RV_I")
        assert calls.count(True) == 1 and calls[-1]  # the first repetition was taken
        refused += calls.count(False)
    assert refused > 5 * INSTRUCTIONS


def test_nothing_is_forced_through_the_bug_filters(make_session):
    dive = make_session(lambda instruction, allow_duplicate=False: (False, 0))
    before = [history.get_history() for history in dive._histories]
    assert dive.next_instruction("add", "RV_I") is None
    assert [history.get_history() for history in dive._histories] == before
    assert dive.history.length == 0


@pytest.mark.parametrize("cause, runs", [(None, True), (2, False), (12, True), (64 + 5, True)])
def test_a_csr_instruction_that_runs_is_checked(make_session, monkeypatch, cause, runs):
    # The handlers go back to it after an interrupt, or if it could not be fetched
    monkeypatch.setattr(FakeTrials, "cause", cause)
    monkeypatch.setattr(FakeTrials, "survive", False)
    monkeypatch.setattr(dive_session.DiveSession, "KEEP_INSTRUCTION", 1.0)
    dive = make_session(extensions=("RV_ZICSR",))
    monkeypatch.setattr(dive, "_loads", [])
    assert (dive.next_instruction("csrrs", "RV_ZICSR") is None) == runs


def test_checks_see_the_state_that_an_instruction_runs_in(make_session, monkeypatch):
    def reads_an_overwritten_register(cause):
        monkeypatch.setattr(FakeTrials, "cause", cause)
        dive, chosen = make_session(), []
        for _ in range(100):
            chosen.append(dive.next_instruction("add", "RV_I")[0])
        sources = [InstructionParser.parse_instruction_full(line)[1] for line in chosen]
        return any(register in (13, 17, 30) for registers in sources for register in registers)

    assert reads_an_overwritten_register(None)
    assert not reads_an_overwritten_register(64 + 5)

    dive, checked = make_session(), []
    monkeypatch.setattr(dive._validator, "passes_filters", checked.append)
    assert dive.next_instruction("add", "RV_I") is None
    assert checked and all(first == "nop" for first, _ in checked)


def test_a_jump_sequence_has_no_csr_that_a_rollback_leaves_alone(make_session):
    dive = make_session()
    for body, accepted in (("csrrw a0, mscratch, a1", True), ("csrrw a0, pmpcfg0, a1", False)):
        sequence = CompiledSequence([0x13] * 2, [4] * 2, ["beq a0, a1, . + 8", body], 8)
        assert dive.follow_jump(sequence, room=8) == accepted
        assert not dive.follow_jump(sequence, room=4)


def test_an_instruction_that_could_overwrite_the_program_is_not_used(make_session):
    dive = make_session()
    assert dive.follow("vse8.v v8, (t6)") == 4
    assert dive.follow("vse8.v v8, (sp)") == 0


# ------------------------------------------------------------------
# Machine state
# ------------------------------------------------------------------


def test_state_changes_are_kept_only_if_the_program_can_go_on(make_session, counts, monkeypatch):
    monkeypatch.setattr(dive_session.DiveSession, "STATE_CHANGES", 1.0)
    dive = make_session()
    executed = dive._trials.executed
    change = dive.change_state(room=1000)
    assert change
    assert dive._trials.executed - executed == len(change)
    assert np.count_nonzero(counts._counts)

    monkeypatch.setattr(FakeTrials, "survive", False)
    counts._counts[:] = 0
    dive = make_session()
    changes = []
    monkeypatch.setattr(dive, "_change", lambda change: changes.append(change) or ())
    for _ in range(200):
        dive.change_state(room=1000)
        dive.history.length += 1
    # What cannot be taken back, such as a locked PMP entry, is not tried before
    assert changes and not any(change.undoable for change in changes)


def test_a_state_change_fits_into_the_program(make_session, monkeypatch):
    monkeypatch.setattr(dive_session.DiveSession, "STATE_CHANGES", 1.0)
    dive = make_session()
    sizes = set()
    for _ in range(300):
        sizes.add(len(dive.change_state(room=20)))
        dive.history.length += 1
    assert max(sizes) <= 5 and len(sizes) > 2


def test_there_is_one_chance_for_a_state_change_between_two_instructions(make_session, monkeypatch):
    # The generator asks again after an instruction that it could not use
    monkeypatch.setattr(dive_session.DiveSession, "STATE_CHANGES", 0.5)
    dive = make_session()
    while dive.change_state(room=1000):
        pass
    assert not any(dive.change_state(room=1000) for _ in range(50))


def test_fences_follow_a_random_instruction_that_changes_pmp(make_session, monkeypatch):
    # Without them it is up to the core which accesses the change affects
    monkeypatch.setattr(dive_session.DiveSession, "STATE_CHANGES", 0.0)
    dive = make_session()
    assert not dive.change_state(room=1000)
    unused = view(pmpaddr=(T6 >> 2,) + (0,) * 7)  # the entry is off
    monkeypatch.setattr(FakeTrials, "view", lambda self: unused)
    assert not dive.change_state(room=1000)
    changed = view(pmpcfg=0x11, pmpaddr=(T6 >> 2,) + (0,) * 7)
    monkeypatch.setattr(FakeTrials, "view", lambda self: changed)
    assert not dive.change_state(room=4)
    assert dive.change_state(room=1000) == ("sfence.vma zero, zero", ".4byte 0x62000073")
    assert not dive.change_state(room=1000)


# ------------------------------------------------------------------
# A whole seed
# ------------------------------------------------------------------


@pytest.fixture
def generate(monkeypatch, tmp_path, counts):
    """Generate one seed; returns its lines and the paths of the ELF templates."""
    elf_paths = []

    def generate_nop_elf(template, instr_number, elf_path):
        elf_paths.append(elf_path)
        return elf_path

    spike = SimpleNamespace(
        initialize=lambda: True, cleanup=lambda: None, get_xpr=lambda register: T6,
        was_last_execution_trapped=lambda: False,
    )  # fmt: skip
    replacements = {
        "SPIKE_ENGINE_AVAILABLE": True,
        "generate_nop_elf": generate_nop_elf,
        "SpikeSession": lambda *args: spike,
        "XORCache": SimpleNamespace(from_worker_state=lambda state: None),
        "HybridEncoder": lambda **kwargs: object(),
    }
    for name, replacement in replacements.items():
        monkeypatch.setattr(generate_instrs, name, replacement)
    for name, replacement in {
        "validate_instruction": lambda self, instruction, allow_duplicate=False: (True, 4),
        "passes_filters": lambda self, instructions: True,
    }.items():
        monkeypatch.setattr(generate_instrs.InstructionValidator, name, replacement)
    monkeypatch.setattr(allowed_ext, "allowed_ext", [])  # restored after the test
    monkeypatch.setattr(allowed_ext, "special_probabilities", {})
    allowed_ext.setup_ext("rocket")

    def run(dive):
        generate_instrs.generate_instructions(
            instr_number=INSTRUCTIONS,
            seed_times=7,
            eliminate_enable=dive,
            is_rv32=False,
            arch=ArchConfig(),
            template_type="rocket",
            out_dir=str(tmp_path),
            xor_cache_state={},
            architecture="xs",
            jump_enable=False,
            behavior_counts_state=counts.get_state_for_worker(),
        )
        return (tmp_path / "seeds_7_.S").read_text().splitlines()

    return SimpleNamespace(run=run, elf_paths=elf_paths)


def _main(lines):
    """The generated instructions and the padding: from main to the end of the simulation."""
    start = lines.index("main:") + 1
    end = next(i for i, line in enumerate(lines) if i > start and "0x0000006b" in line)
    return [line.strip() for line in lines[start:end] if line.strip()]


def test_a_seed_with_state_changes(generate):
    program = _main(generate.run(dive=True))
    # Every line is one instruction, and the padding fills the rest
    assert len(program) == INSTRUCTIONS + 16
    changes = [line.split("#")[0].strip() for line in program if is_state_change(line)]
    assert len(changes) > 10
    # The program ends in machine mode, whatever it did before
    assert tuple(changes[-4:]) == StateChanges.closing()


def test_without_e_a_seed_has_none_of_it(generate, monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("only -e may use this")

    monkeypatch.setattr(generate_instrs, "DiveSession", fail)
    lines = generate.run(dive=False)
    assert not any(is_state_change(line) for line in lines)
    text = "\n".join(lines)
    assert "m_trap" not in text and "Page tables" not in text
    assert not generate.elf_paths


def test_generators_running_at_the_same_time_use_different_files(generate):
    # Every run counts its seeds from 0, and /dev/shm belongs to the whole machine
    generate.run(dive=True)
    assert len(generate.elf_paths) == 1
    assert str(os.getpid()) in os.path.basename(generate.elf_paths[0])
