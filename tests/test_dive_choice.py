"""What -e bases its choice of instructions on: behaviors, their counts, and accesses that meet."""

import random

import pytest

from generator.asm_template_manager.ext_list import allowed_ext
from generator.dive.behavior import (
    Execution,
    MachineView,
    ProgramHistory,
    accessed_address,
    behaviors_of,
    facts_of,
    float_class,
    integer_class,
)
from generator.dive.behavior_counts import BehaviorCounts
from generator.dive.memory_relations import aim, loads_of
from generator.dive.session import _plain_instructions
from generator.instr_generator import INSTRUCTION_FORMATS
from generator.instr_generator.memory_manager import MemoryAccessManager

T6 = 0x80100000 + MemoryAccessManager.MEM_REGION_CENTER
CATEGORY = {
    name: form.get("category", "")
    for table in INSTRUCTION_FORMATS.values()
    for name, form in table.items()
}


def view(**fields):
    """Machine mode after the start of a program; the arguments replace single fields."""
    values = dict(
        prv=3, virtual=False, mstatus=0x6600, vsstatus=0x6600, hstatus=0, vsatp=0, hgatp=0, satp=0,
        medeleg=0, frm=0, pmpcfg=0, pmpaddr=(0,) * 8,
    )  # fmt: skip
    return MachineView(**{**values, **fields})


def access(instruction, address, cause=None):
    opcode, operands = instruction.split(None, 1)
    offset = operands.split(",")[1].split("(")[0].strip()
    return Execution(
        instruction=instruction, opcode=opcode, literals=(offset,), sources=(31,),
        source_values=(address - int(offset),), dests=(), dest_values=(), before=view(),
        raised=0, cause=cause,
    )  # fmt: skip


class NoMemory:
    """A memory map without page tables and PMP entries."""

    def rules(self, address, width):
        return ()


# ------------------------------------------------------------------
# Counts
# ------------------------------------------------------------------


@pytest.fixture
def counts():
    table = BehaviorCounts.create()
    yield table
    table.close()


def test_workers_share_the_counts(counts):
    worker = BehaviorCounts.from_worker_state(counts.get_state_for_worker())
    worker.add([("runs in", "add", "M"), ("runs in", "add", "M"), ("runs in", "sub", "M")])
    worker.close()
    assert counts.count(("runs in", "add", "M")) == 2
    assert counts.count(("runs in", "sub", "M")) == 1
    assert counts.count(("runs in", "xor", "M")) == 0


def test_a_count_stops_at_its_maximum(counts):
    behavior = ("follows", "alu")
    counts._counts[counts._slot(behavior)] = 0xFFFF
    counts.add([behavior])
    assert counts.count(behavior) == 0xFFFF


def test_saved_counts_go_on_in_the_next_run(counts, tmp_path):
    counts.add([("csr", "mepc")] * 3)
    counts.save(tmp_path / "behaviors.counts")
    later = BehaviorCounts.create()
    try:
        later.load(tmp_path / "behaviors.counts")
        assert later.count(("csr", "mepc")) == 3
        (tmp_path / "other").write_bytes(b"from another version")
        later.load(tmp_path / "other")  # keeps what it has
        assert later.count(("csr", "mepc")) == 3
    finally:
        later.close()


# ------------------------------------------------------------------
# Behaviors
# ------------------------------------------------------------------


@pytest.mark.parametrize(
    "value, expected",
    [
        (0, "0"), (5, "small"), (-1, "-1"), (-5, "-small"),
        (1 << 63, "min64"), (0x12345678, "32"), (1 << 40, "64"),
    ],
)  # fmt: skip
def test_integer_classes(value, expected):
    assert integer_class(value) == expected


@pytest.mark.parametrize(
    "value, width, expected",
    [
        (0x7FF8000000000000, 64, "qnan"), (0x7FF0000000000001, 64, "snan"),
        (0xFFF0000000000000, 64, "-inf"), (1, 64, "subnormal"), (1 << 63, 64, "-0"),
        (0x3FF0000000000000, 64, "normal"),
        (0xFFFFFFFF3F800000, 32, "normal"), (0x3F800000, 32, "unboxed"),
    ],
)  # fmt: skip
def test_float_classes(value, width, expected):
    assert float_class(value, width) == expected


@pytest.mark.parametrize("profile", allowed_ext.EXT_NAMES)
def test_every_instruction_that_is_tried_can_be_classified(profile, monkeypatch):
    monkeypatch.setattr(allowed_ext, "allowed_ext", [])  # restored after the test
    monkeypatch.setattr(allowed_ext, "special_probabilities", {})
    allowed_ext.setup_ext(profile)
    names = [name for ext in allowed_ext.allowed_ext for name in _plain_instructions(ext)]
    assert len(names) > 50
    for name in names:
        accesses_memory = any(kind in CATEGORY[name] for kind in ("LOAD", "STORE", "AMO"))
        assert (facts_of(name).access_width > 0) == accesses_memory, name


def test_x0_is_told_apart_from_a_register_that_holds_zero():
    history = ProgramHistory()

    def behaviors(opcode, sources, dest):
        execution = Execution(
            instruction="", opcode=opcode, literals=(),
            sources=sources, source_values=(0,) * len(sources), dests=(dest,), dest_values=(0,),
            before=view(), raised=0, cause=None,
        )  # fmt: skip
        found = {b for b in behaviors_of(execution, history, NoMemory())}
        history.record(execution)
        return found

    assert ("operands", "packw", ("0", "0")) in behaviors("packw", (11, 12), 10)
    assert ("operands", "packw", ("0", "x0")) in behaviors("packw", (11, 0), 10)  # zext.h
    assert ("result", "div", "x0", 0, None) in behaviors("div", (11, 12), 0)
    # Nothing comes from the division: x0 is no result that could be forwarded
    assert ("reads x0 after", "div", "div", 1) in behaviors("rem", (11, 0), 10)
    assert ("reads from", "alu", "div", 1) in behaviors("add", (10, 11), 12)


def test_an_access_is_told_apart_by_the_store_it_meets():
    history = ProgramHistory()
    history.record(access("sd a0, 0(t6)", T6))

    def accesses(line, address):
        behaviors = behaviors_of(access(line, address), history, NoMemory())
        return {b for b in behaviors if b[0] == "accesses"}

    seen = {
        name: accesses(line, address)
        for name, line, address in (
            ("same bytes", "ld a0, 0(t6)", T6),
            ("inside", "lw a0, 4(t6)", T6 + 4),
            ("elsewhere", "ld a0, 64(t6)", T6 + 64),
        )
    }
    assert history.relation_to_stores(T6, 8) == ("same", 0)
    assert history.relation_to_stores(T6 + 4, 4) == ("inside", 0)
    assert history.relation_to_stores(T6 + 4, 8) == ("partial", 0)
    assert history.relation_to_stores(T6 + 64, 8) == ("none", 0)
    assert len(set().union(*seen.values())) == 3


def test_a_store_that_trapped_leaves_nothing_behind():
    history = ProgramHistory()
    history.record(access("sd a0, 0(t6)", T6, cause=7))
    assert history.relation_to_stores(T6, 8) == ("none", 0)
    assert history.previous == ("store", True)


# ------------------------------------------------------------------
# Memory relations
# ------------------------------------------------------------------


@pytest.mark.parametrize("misaligned", [False, True])
def test_aimed_accesses_stay_in_reach_and_aligned(misaligned):
    random.seed(0)
    history = ProgramHistory()
    met = across = 0
    for number in range(4000):
        name = random.choice(("sb", "sh", "sw", "sd", "lb", "lhu", "lw", "ld", "fld"))
        width = MemoryAccessManager.ACCESS_WIDTH[name]
        offset = random.randrange(-2048, 2048, width)
        register = "fa0" if name == "fld" else "a0"
        line = aim(f"{name} {register}, {offset}(t6)", T6, history, misaligned)
        execution = access(line, T6 + int(line.split()[2].split("(")[0]))
        address = accessed_address(execution)
        assert T6 - 2048 <= address and address + width <= T6 + 2048
        assert misaligned or address % width == 0
        met += history.relation_to_stores(address, width)[0] != "none"
        across += address % 64 + width > 64
        if name.startswith("s"):
            history.record(execution)
    # Without aim(), 40 of them meet a store and none crosses a line
    assert met > 1200
    assert across > 200 if misaligned else across == 0


def test_other_instructions_are_left_alone():
    history = ProgramHistory()
    history.record(access("sd a0, 0(t6)", T6))
    others = ("add a0, a1, a2", "amoadd.w a0, a1, (t6)", "ld a0, 8(sp)", "csrrw a0, mscratch, a1")
    for line in others:
        assert aim(line, T6, history, misaligned=True, near_store=True) == line


def test_a_profile_only_gets_its_own_loads():
    assert ("ld", "RV64_I") in loads_of(["RV_I", "RV64_I"])
    assert {extension for _, extension in loads_of(["RV_I"])} == {"RV_I"}
    assert not loads_of(["RV_M"])
