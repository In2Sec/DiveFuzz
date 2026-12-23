"""The sequences of -e that change the machine state in the middle of a program."""

import random
import re

import pytest

from conftest import TEMPLATES, assemble
from generator.asm_template_manager import create_template_instance
from generator.asm_template_manager.page_tables import DATA_PAGES, PageTables
from generator.asm_template_manager.riscv_asm_syntex import ArchConfig
from generator.dive import trials
from generator.dive.behavior import MEMORY
from generator.dive.cores import core_of, spike_isa
from generator.dive.machine_state import StateChanges
from generator.dive.memory_protection import MemoryProtection
from generator.dive.state_change import (
    MACHINE,
    SUPERVISOR,
    USER,
    StateChange,
    is_state_change,
    load_constant,
    mark_state_change,
)
from generator.reg_analyzer.instruction_parser import InstructionParser
from test_dive_choice import view

OPEN_CONFIG = 0x1F << 56  # entry 7 allows everything, as MemoryProtection.open() sets it up
OPEN_ADDRESS = (0,) * 7 + ((1 << 54) - 1,)
MODES = [(MACHINE, False), (SUPERVISOR, False), (USER, False), (SUPERVISOR, True), (USER, True)]


def proposals(core_name, count=150):
    """State changes for every mode of a core, as (view, change)."""
    core, tables = core_of(core_name), PageTables()
    changes = StateChanges(core, MemoryProtection(tables, core, misaligned=True))
    for prv, virtual in MODES[: 5 if core.hypervisor else 3]:
        for _ in range(count):
            state = view(
                prv=prv, virtual=virtual, mstatus=0x6600 | random.choice((0, 7 << 20)),
                medeleg=random.choice((0, 0x200)), pmpcfg=random.choice((0, OPEN_CONFIG)),
                pmpaddr=OPEN_ADDRESS,
            )  # fmt: skip
            for change in changes.propose(state, 4):
                yield state, change


def run(code):
    """The value of t5 after the instructions that load_constant() returns."""
    t5 = 0
    for line in code:
        op, operands = line.split(None, 1)
        numbers = [int(n, 0) for n in re.findall(r"(?<![\w.])-?(?:0x[0-9a-f]+|\d+)", operands)]
        if op == "lui":
            t5 = numbers[0] << 12
            t5 -= (t5 >> 31 & 1) << 32
        elif op == "slli":
            t5 <<= numbers[0]
        else:
            t5 = (0 if "zero" in operands else t5) + numbers[0]
            if op == "addiw":
                t5 = (t5 + (1 << 31)) % (1 << 32) - (1 << 31)
        t5 = (t5 + (1 << 63)) % (1 << 64) - (1 << 63)
    return t5 % (1 << 64)


def test_load_constant_loads_every_value():
    random.seed(0)
    values = [0, 1, 2047, 2048, 0x7FFFFFFF, 0x80000000, 0xFFFFFFFF, 1 << 63, (1 << 63) - 1, -1]
    for _ in range(2000):
        values.append(random.getrandbits(64) >> random.randrange(64) << random.randrange(24))
    for value in values:
        value %= 1 << 64
        code = load_constant(value)
        assert run(code) == value, f"{value:#x}: {code}"
        assert len(code) <= 8  # as many as the assembler needs for li at most


@pytest.mark.parametrize("name", TEMPLATES)
def test_sequences_assemble_and_leave_t5_to_themselves(name, assembler, tmp_path):
    random.seed(0)
    lines = set()
    for _, change in proposals(name):
        assert 0 < len(change.instructions) < 80
        assert change.behaviors
        for line in change.instructions:
            lines.add(line)
            # Nothing to jump to: it goes on at the next line
            assert ":" not in line and " . " not in line
    # The program may change every register but t5, and t6 with the address of its data
    writes = re.compile(r"csrr|l[bhwd]|addi|lui|slli|auipc|jalr")
    written = {re.split(r"[\s,]+", line)[1] for line in lines if writes.match(line)}
    assert "t5" in written and "t6" not in written
    assert all(line.split()[0] not in ("ret", "j", "jal", "beq", "bne") for line in lines)
    if assembler:
        template = create_template_instance(ArchConfig(), name, dive=True)
        source = tmp_path / "changes.S"
        source.write_text("\n".join([template.header, *sorted(lines), template.footer]))
        # Other extensions are only in the -march if the instructions of a seed need them
        assert not assemble(assembler, source, march="rv64g_zicsr_zifencei")


@pytest.mark.parametrize("name", TEMPLATES)
def test_a_core_only_gets_what_it_has(name):
    random.seed(0)
    core = core_of(name)
    text = "\n".join(line for _, change in proposals(name) for line in change.instructions)
    names = "status|gatp|atp|edeleg|ideleg|vip|ie|epc|cause|tvec|envcfg"
    assert bool(re.search(rf"\b(h|vs)({names})\b", text)) == core.hypervisor
    assert ("pmpcfg0" in text) == core.protection
    # satp: "lui t5, mode and identifier"
    values = re.findall(r"lui t5, (0x[0-9a-f]{5})\nslli t5, t5, 23", text)
    assert {int(value, 16) >> 16 for value in values} == ({8, 9} if core.sv48 else {8})


def test_nutshell_keeps_mprv():
    random.seed(0)
    for state, change in proposals("nutshell"):
        for behavior in change.behaviors:
            assert "MPRV" not in behavior


def test_only_machine_mode_writes_the_context_registers():
    random.seed(0)
    modes = {}
    for state, change in proposals("xiangshan", 600):
        for csr in re.findall(r"\b[hs]context\b", "\n".join(change.instructions)):
            modes.setdefault(csr, set()).add(state.prv)
    assert modes == {"scontext": {MACHINE}, "hcontext": {MACHINE}}


def test_the_program_returns_to_machine_mode_at_the_end():
    closing = StateChanges.closing()
    assert closing[1] == "ecall"
    assert closing[-1].startswith("csrrc zero, mstatus")


@pytest.mark.parametrize("name, sizes", [("xiangshan", {4096}), ("cva6", {8, 16, 64, 256, 4096})])
def test_regions_are_as_large_as_the_core_makes_them(name, sizes):
    random.seed(0)
    protection = MemoryProtection(PageTables(), core_of(name), misaligned=True)
    seen = set()
    for _ in range(3000):
        change = protection.region(view(pmpcfg=OPEN_CONFIG, pmpaddr=OPEN_ADDRESS))
        assert change.behaviors[-1][1] == "pmp"
        if change.behaviors[-1][2] != "open":
            seen.add(change.behaviors[-1][4])
        # A rollback cannot take back a locked entry
        locked = change.behaviors[0][-1] is True
        assert change.undoable == (not locked)
    assert sizes <= seen and min(seen) == min(sizes)


# ------------------------------------------------------------------
# PMP as MachineView decodes it
# ------------------------------------------------------------------

START = DATA_PAGES[0] << 12


def test_a_new_region_does_not_move_the_start_of_another_one():
    protection = MemoryProtection(PageTables(), core_of("xiangshan"), misaligned=True)
    state = view(pmpcfg=OPEN_CONFIG | 0x08 << 8 * 5, pmpaddr=OPEN_ADDRESS)
    code = [line for _ in range(300) for line in protection.region(state).instructions]
    written = {entry for entry in range(8) if f"csrrw zero, pmpaddr{entry}, t5" in code}
    assert written == {0, 1, 2, 3, 6, 7}


@pytest.mark.parametrize(
    "config, address, region",
    [
        (0x10 | 1, START >> 2, (START, START + 4, 0x11)),  # NA4
        (0x18 | 3, START >> 2 | 0, (START, START + 8, 0x1B)),  # NAPOT, 8 bytes
        (0x18 | 0, START >> 2 | 0x1FF, (START, START + 4096, 0x18)),
        (0x08 | 5, (START + 100) >> 2, (0, START + 100, 0x0D)),  # TOR from address 0
    ],
)
def test_pmp_entries(config, address, region):
    state = view(pmpcfg=config | OPEN_CONFIG, pmpaddr=(address,) + OPEN_ADDRESS[1:])
    assert state.pmp_regions == (region,)
    assert state.pmp_open
    assert not view(pmpcfg=config, pmpaddr=(address,) + OPEN_ADDRESS[1:]).pmp_open


def test_a_region_starts_at_the_address_of_the_entry_before():
    addresses = (START >> 2, (START + 64) >> 2) + OPEN_ADDRESS[2:]
    state = view(pmpcfg=0x09 << 8 | OPEN_CONFIG, pmpaddr=addresses)
    assert state.pmp_regions == ((START, START + 64, 0x09),)


@pytest.mark.parametrize(
    "config, address, spike, core",  # what entry 0 covers on Spike and with a grain of a page
    [
        (0x1F, (1 << 54) - 1, "all", "all"),
        (0x1F, (1 << 54) - 2, None, "all"),  # the core reads the low bits as ones
        (0x1F, START >> 2 | 0x1FF, (0, 4096), (0, 4096)),
        (0x1F, START >> 2, (0, 8), (0, 4096)),
        (0x17, START >> 2, (0, 4), (0, 4096)),
        (0x1F, 1 << 50 | START >> 2 | 0x1FF, None, (0, 4096)),  # more bits than the core has
    ],
)
def test_the_memory_that_an_entry_covers(config, address, spike, core):
    def expected(region):
        if region == "all":
            return [(MEMORY.start, MEMORY.stop, config)]
        return [(START + region[0], START + region[1], config)] if region else []

    state = view(pmpcfg=config, pmpaddr=(address,) + (0,) * 7)
    assert state.protected_memory() == expected(spike)
    assert state.protected_memory(grain=4096, address_bits=48) == expected(core)


def test_a_core_ignores_the_low_bits_of_both_ends():
    ends = (START + 100 >> 2, START + 8000 >> 2) + (0,) * 6
    state = view(pmpcfg=0x09 << 8, pmpaddr=ends)
    assert state.protected_memory() == [(START + 100, START + 8000, 0x09)]
    assert state.protected_memory(grain=4096) == [(START, START + 4096, 0x09)]


def test_entries_behind_one_for_all_memory_do_not_count():
    state = view(pmpcfg=0x1F1F, pmpaddr=((1 << 54) - 1, START >> 2) + (0,) * 6)
    assert len(state.protected_memory()) == 1


# ------------------------------------------------------------------
# Trials
# ------------------------------------------------------------------


@pytest.mark.parametrize(
    "instruction, value, forbidden",
    [
        ("csrrw a0, mtinst, a1", 5, True),
        ("csrrs a0, mtinst, a1", 0, False),
        ("csrrs a0, mtinst, a3", 0, True),  # an interrupt may change a3
        ("csrrwi a0, vsscratch, 3", None, True),
        ("csrrs a0, menvcfg, a1", 1, True),
        ("csrrw a0, henvcfg, a1", 0, True),  # would clear PBMTE
        ("csrrs a0, henvcfg, a1", 0, False),
        ("csrrw a0, pmpcfg0, a1", 0x80, True),
        ("csrrw a0, pmpcfg0, a1", 0x1F, False),
        ("csrrw a0, mscratch, a3", 0x80, False),
    ],
)
def test_writes_that_a_rollback_would_not_undo_are_not_tried(instruction, value, forbidden):
    opcode, sources, _, _ = InstructionParser.parse_instruction_full(instruction)
    literals = InstructionParser.literal_operands(instruction)
    values = () if value is None else (value,)
    assert trials._is_forbidden(opcode, literals, sources, values) == forbidden


def test_guarded_csrs():
    assert trials.has_guarded_csr(["addi a0, a0, 1", "csrrs a0, stimecmp, zero"])
    assert not trials.has_guarded_csr(["addi a0, a0, 1", "csrrs a0, mstatus, zero", "nop"])


# ------------------------------------------------------------------
# The rest of the generator
# ------------------------------------------------------------------


def test_marks():
    code = ("lui t5, 32", "csrrc zero, mstatus, t5")
    lines = mark_state_change(StateChange(code, (("x",),)).instructions)
    assert tuple(line.split("#")[0].strip() for line in lines) == code
    assert all(is_state_change(line) for line in lines)
    assert not is_state_change("lui t5, 32")


def test_spike_gets_the_extensions_that_the_core_has_besides():
    isa = spike_isa("rv64gcv_zicntr_zfh", "xiangshan")
    assert isa.startswith("rv64gcvh_zicntr_zfh_zihpm_zfa_zvfh_")  # h before the first underscore
    assert isa.count("zicntr") == 1
    assert spike_isa("rv64gc_zba", "rocket") == "rv64gc_zba_zicntr_zihpm"
    assert spike_isa("rv64gc_zba", "nutshell") == "rv64gc_zba"
    # The -march only names what the instructions of the seeds need
    assert spike_isa("rv64g_zba", "xiangshan").startswith("rv64gcvh_zba_zicntr_zihpm_zfh_")
    assert spike_isa("rv64gv_zba", "nutshell") == "rv64gcv_zba"
