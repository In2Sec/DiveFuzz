"""Trials of -e on the real Spike: whatever they try, the program and Spike stay in step."""

import pytest

from conftest import needs_spike
from generator.asm_template_manager import create_template_instance
from generator.asm_template_manager.riscv_asm_syntex import CSR, ArchConfig
from generator.config.config_manager import ISA_PROFILES
from generator.dive import DiveSession, spike_isa
from generator.dive.cores import core_of
from generator.dive.state_change import SUPERVISOR, load_constant
from generator.dive.trials import BACK_TO_MACHINE_MODE, Trials
from generator.instr_generator import csr_range
from generator.reg_analyzer.instruction_validator import InstructionValidator
from generator.reg_analyzer.nop_template_gen import NOP_REDUNDANCY, generate_nop_elf
from generator.reg_analyzer.spike_session import SpikeSession

pytestmark = needs_spike

CORE = "xiangshan"
INSTRUCTIONS = 200
UNITS_ON, TW, MPV = 0x6600, 1 << 21, 1 << 39  # in mstatus


@pytest.fixture
def spike(tmp_path):
    isa = ISA_PROFILES[CORE][0].format(bits=64)
    template = create_template_instance(ArchConfig(64, isa), CORE, dive=True)
    elf = generate_nop_elf(template, INSTRUCTIONS, str(tmp_path / "nops.elf"))
    session = SpikeSession(elf, spike_isa(isa, CORE), INSTRUCTIONS + NOP_REDUNDANCY)
    assert session.initialize()
    yield session
    session.cleanup()


@pytest.fixture
def trials(spike):
    trials = Trials(InstructionValidator(spike_session=spike), core_of(CORE))
    # The template starts the program in a random mode
    trials.execute(trials.encode(BACK_TO_MACHINE_MODE + ("csrrw zero, mie, zero",)))
    return trials


def state_of(spike):
    mode = spike.get_privilege_state()
    registers = spike.get_all_xpr(), spike.get_all_fpr(), spike.get_all_csrs()
    return registers + (mode.prv, mode.v, spike.get_current_pc())


def write(csr, value):
    return load_constant(value) + [f"csrrw zero, {csr}, t5"]


def enter(mstatus):
    """Go on behind this code in the mode that MPP and MPV of mstatus tell."""
    behind = ["auipc t5, 0", "addi t5, t5, 16", "csrrw zero, mepc, t5", "mret"]
    return write("mstatus", mstatus) + behind


def test_checks_fit_behind_the_last_instruction(trials):
    # They run where the closing instructions will be, there is nothing behind these
    assert sum(size for _, size in trials._way_back) <= DiveSession.CLOSING_BYTES


def test_a_rollback_undoes_whatever_a_csr_instruction_did(spike, trials):
    values = load_constant(0x5555555555555555) + ["addi a0, zero, -1", "addi a1, t5, 0"]
    trials.execute(trials.encode(values))
    before = state_of(spike)
    for csr in csr_range:
        for opcode in ("csrrw", "csrrs", "csrrc"):
            for source in ("a0", "a1"):
                trials.run(f"{opcode} zero, {csr}, {source}", trials.view())
        assert state_of(spike) == before, csr


def test_a_wfi_that_would_wait_is_not_tried(trials):
    # Spike would go on waiting after the rollback, and nothing could run any more
    assert not trials.survives(["wfi"])
    assert trials.survives(["nop"])
    pending = ["csrrci zero, mstatus, 8", "csrrsi zero, mie, 2", "csrrsi zero, mip, 2"]
    assert trials.survives(pending + ["wfi", "csrrci zero, mip, 2"])
    assert trials.survives(["nop"])


@pytest.mark.parametrize("can_fetch", [True, False])
def test_a_wfi_that_raises_an_exception(trials, can_fetch):
    closed = [] if can_fetch else ["csrrw zero, pmpcfg0, zero"]
    trials.execute(trials.encode(closed + enter(UNITS_ON | TW)))
    view = trials.view()
    assert view.mode == "U"
    # Without a PMP entry the program goes on in machine mode, where wfi waits
    assert trials.run("nop", view).after_trap != can_fetch
    assert trials.survives(["wfi"]) == can_fetch
    assert trials.survives(["nop"])


def test_an_instruction_runs_after_the_trap_if_it_could_not_be_fetched(spike, trials):
    values = ["addi a1, zero, 77", "csrrw zero, mscratch, zero", "csrrw zero, pmpcfg0, zero"]
    trials.execute(trials.encode(values + enter(UNITS_ON)))
    execution = trials.run("csrrs a0, mscratch, a1", trials.view())
    assert execution.after_trap
    trials.execute(trials.encode([execution.instruction]))
    assert spike.get_csr(CSR.MSCRATCH) == 77


@pytest.mark.parametrize("pending", [False, True])
def test_the_state_after_an_interrupt_counts(trials, pending):
    # The first interrupt goes to HS mode, whose handler clears sie. The second
    # one stays pending in VS mode, so that the two copies of sie differ.
    code = write("mideleg", 0x2) + write("hideleg", 0x4) + write("vsstatus", UNITS_ON)
    if pending:
        code += write("mip", 0x2) + write("hvip", 0x4) + write("hie", 0x4) + write("mie", 0x6)
    trials.execute(trials.encode(code))
    assert trials.survives(enter(UNITS_ON | SUPERVISOR << 11 | MPV)) != pending


def test_trap_vectors_keep_leading_to_their_handlers(trials):
    # In machine mode nothing depends on stvec yet, but other modes need it later
    assert not trials.survives(["csrrw zero, stvec, zero"])
    assert not trials.survives(["csrrw zero, mtvec, zero"])
    assert trials.survives(["csrrsi zero, stvec, 1"])
    assert trials.survives(["csrrw t5, stvec, zero", "csrrw zero, stvec, t5"])
