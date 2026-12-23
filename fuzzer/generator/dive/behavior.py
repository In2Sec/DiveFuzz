# Copyright (c) 2024-2025 Institute of Information Engineering, Chinese Academy of Sciences
#
# DiveFuzz is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
#
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
#
# See the Mulan PSL v2 for more details.

"""
What an instruction did, as a set of behaviors that can be counted.

The duplicate check asks whether the exact inputs of an instruction were used
before. Nearly every random 64-bit operand passes, although it makes the
instruction do the same as thousands of others. The behaviors below are coarse
instead: classes of values, the outcome, the machine state around the
instruction and its relation to the instructions before it. An instruction that
shows a behavior seen rarely so far is worth more than one that repeats what
every program does.
"""

from collections import deque
from dataclasses import dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING, Deque, Dict, Iterator, List, Optional, Tuple

from ..instr_generator import get_instruction_format
from ..instr_generator.memory_manager import MemoryAccessManager
from .behavior_counts import Behavior

if TYPE_CHECKING:
    from .memory_map import MemoryMap

FPR_OFFSET = 32  # register indices 32-63 are f0-f31, as in InstructionParser
MEMORY = range(0x80000000, 0x100000000)

_MASK_64 = (1 << 64) - 1
_ROUNDING_MODES = ("rne", "rtz", "rdn", "rup", "rmm")
DIRTY = 3  # state of the floating-point or the vector unit, see MachineView.fs and vs

# Causes of a trap. After these exceptions the handlers do not skip the
# instruction: it could not be fetched, or a double trap (16) hides why it failed
NOT_SKIPPED = (1, 12, 16, 20)
UNKNOWN_CAUSE, INTERRUPT = 63, 64  # the second one is added to the cause of an interrupt


@dataclass(frozen=True)
class MachineView:
    """The machine state that decides how an instruction behaves."""

    prv: int
    virtual: bool  # VS or VU mode
    mstatus: int
    vsstatus: int  # this and the next ones: 0 without the H extension
    hstatus: int
    vsatp: int
    hgatp: int
    satp: int  # vsatp in VS and VU mode
    medeleg: int
    frm: int
    pmpcfg: int  # of the entries 0 to 7
    pmpaddr: Tuple[int, ...]

    @property
    def mode(self) -> str:
        return ("V" if self.virtual else "") + "US?M"[self.prv]

    @property
    def fs(self) -> int:
        """State of the floating-point unit, 0 if it is off."""
        return self._unit(13)

    @property
    def vs(self) -> int:
        """State of the vector unit, 0 if it is off."""
        return self._unit(9)

    def _unit(self, shift: int) -> int:
        state = (self.mstatus >> shift) & 3
        return min(state, (self.vsstatus >> shift) & 3) if self.virtual else state

    @property
    def virtual_units_on(self) -> bool:
        """Whether vsstatus leaves both units on; it matters in VS and VU mode only."""
        return bool((self.vsstatus >> 13) & 3 and (self.vsstatus >> 9) & 3)

    @property
    def data_mode(self) -> Tuple[int, bool]:
        """Privilege level of loads and stores and whether they are virtual (MPRV: MPP, MPV)."""
        mpp = (self.mstatus >> 11) & 3
        if self.prv == 3 and (self.mstatus >> 17) & 1:
            return mpp, mpp != 3 and bool((self.mstatus >> 39) & 1)
        return self.prv, self.virtual

    def translation(self, fetch: bool = False) -> Tuple[int, int]:
        """The values that select the page tables of the first and the second stage, 0 for none."""
        prv, virtual = (self.prv, self.virtual) if fetch else self.data_mode
        if prv == 3:
            return 0, 0
        return (self.vsatp, self.hgatp) if virtual else (self.satp, 0)

    @property
    def pmp_regions(self) -> Tuple[Tuple[int, int, int], ...]:
        """(start, end, configuration) of the PMP entries before the one that allows everything."""
        return self._pmp[0]

    @property
    def pmp_open(self) -> bool:
        """Whether there is an entry that allows everything the ones before it do not match."""
        return self._pmp[1]

    @cached_property
    def _pmp(self) -> Tuple[Tuple[Tuple[int, int, int], ...], bool]:
        regions = []
        for start, end, config in self._pmp_entries():
            if config & 7 == 7 and start == 0 and end >= 1 << 56:
                return tuple(regions), True
            regions.append((start, end, config))
        return tuple(regions), False

    def _pmp_entries(
        self, grain: int = 4, address_bits: int = 56
    ) -> Iterator[Tuple[int, int, int]]:
        ignored = grain // 4 - 1  # low bits of an address, which counts words
        mask = (1 << (address_bits - 2)) - 1
        for entry, address in enumerate(self.pmpaddr):
            config = (self.pmpcfg >> (8 * entry)) & 0x9F
            matching = (config >> 3) & 3
            address &= mask
            if matching == 1:  # from the address of the entry before to this one
                before = self.pmpaddr[entry - 1] & mask if entry else 0
                yield (before & ~ignored) << 2, (address & ~ignored) << 2, config
            elif matching == 2 and not ignored:
                yield address << 2, (address + 1) << 2, config
            elif matching:  # the number of ones at the end gives the size
                address |= ignored >> 1
                size = (address ^ (address + 1)) + 1
                yield (address & ~(size - 1)) << 2, ((address & ~(size - 1)) + size) << 2, config

    def protected_memory(
        self, grain: int = 4, address_bits: int = 56
    ) -> List[Tuple[int, int, int]]:
        """
        The parts of the memory that PMP entries cover, as (start, end,
        configuration) in the order of the entries.

        Args:
            grain, address_bits: Of the core, see cores.py; those of Spike if left out
        """
        covered = []
        for start, end, config in self._pmp_entries(grain, address_bits):
            start, end = max(start, MEMORY.start), min(end, MEMORY.stop)
            if start < end:
                covered.append((start, end, config))
                if end - start == len(MEMORY):
                    break
        return covered


@dataclass(frozen=True)
class Execution:
    """One instruction as it ran on Spike."""

    instruction: str
    opcode: str
    literals: Tuple[str, ...]
    sources: Tuple[int, ...]
    source_values: Tuple[int, ...]
    dests: Tuple[int, ...]
    dest_values: Tuple[int, ...]
    before: MachineView
    raised: int  # fflags that this instruction set
    cause: Optional[int]  # None without a trap

    @property
    def after_trap(self) -> bool:
        """
        Whether it ran after the trap: the handlers go back to an instruction
        that was interrupted or that could not be fetched.
        """
        cause = self.cause
        return cause is not None and (cause in NOT_SKIPPED or cause >= UNKNOWN_CAUSE)

    @property
    def skipped(self) -> bool:
        """Whether it did not run at all."""
        return self.cause is not None and not self.after_trap


# ------------------------------------------------------------------------------
# Value classes
# ------------------------------------------------------------------------------

_SPECIAL_INTEGERS = {
    0: "0",
    1: "1",
    _MASK_64: "-1",
    1 << 63: "min64",
    (1 << 63) - 1: "max64",
    0x7FFFFFFF: "max32",
    0xFFFFFFFF80000000: "min32",
    0x80000000: "bit31",
    0xFFFFFFFF: "umax32",
}

# width -> (exponent bits, fraction bits)
_FLOAT_LAYOUT = {16: (5, 10), 32: (8, 23), 64: (11, 52)}


def integer_class(value: int) -> str:
    value &= _MASK_64
    special = _SPECIAL_INTEGERS.get(value)
    if special:
        return special
    if value < 64:
        return "small"
    if value > _MASK_64 - 64:
        return "-small"
    if value < 1 << 31:
        return "32"
    if value > _MASK_64 - (1 << 31):
        return "-32"
    if value < 1 << 32:
        return "u32"
    return "-64" if value >> 63 else "64"


def float_class(value: int, width: int) -> str:
    if width < 64 and (value & _MASK_64) >> width != _MASK_64 >> width:
        return "unboxed"
    exponent_bits, fraction_bits = _FLOAT_LAYOUT[width]
    sign = "-" if (value >> (width - 1)) & 1 else ""
    largest = (1 << exponent_bits) - 1
    exponent = (value >> fraction_bits) & largest
    fraction = value & ((1 << fraction_bits) - 1)
    if exponent == largest:
        if fraction:
            return "qnan" if fraction >> (fraction_bits - 1) else "snan"
        return sign + "inf"
    if exponent == 0:
        return sign + ("subnormal" if fraction else "0")
    if exponent == 1:
        return sign + "tiny"
    if exponent == largest - 1:
        return sign + "huge"
    return sign + "normal"


def operand_class(register: int, value: int, width: int) -> str:
    """The class of a source or result; width is the one of floating-point values."""
    if register >= FPR_OFFSET:
        return float_class(value, width)
    # x0 is no register with the value 0: decoders make other instructions of
    # some that use it (zext.h, sext.w, neg), and a result must not go there
    return integer_class(value) if register else "x0"


# ------------------------------------------------------------------------------
# Static facts about an instruction
# ------------------------------------------------------------------------------

_CATEGORY_GROUP = {
    "LOAD": "load",
    "FLOAT_LOAD": "load",
    "STORE": "store",
    "FLOAT_STORE": "store",
    "AMO": "amo",
    "AMO_LOAD": "lr",
    "AMO_STORE": "sc",
    "CSR": "csr",
    "SYSTEM": "system",
    "SYNCH": "fence",
}


@dataclass(frozen=True)
class InstructionFacts:
    group: str  # roughly the unit that executes it
    access_width: int  # bytes, 0 if it does not access memory
    source_format: int  # width of its floating-point sources
    dest_format: int


_facts: Dict[str, InstructionFacts] = {}


def facts_of(opcode: str) -> InstructionFacts:
    facts = _facts.get(opcode)
    if facts is None:
        facts = _facts[opcode] = _find_facts(opcode)
    return facts


def _find_facts(opcode: str) -> InstructionFacts:
    category = get_instruction_format(opcode).get("category", "")
    group = _CATEGORY_GROUP.get(category)
    suffixes = opcode.split(".")[1:]
    formats = [{"h": 16, "s": 32, "d": 64}[s] for s in suffixes if s in ("h", "s", "d")]

    width = 0
    if group in ("load", "store"):
        width = MemoryAccessManager.ACCESS_WIDTH[opcode]
        formats = [width * 8] if category.startswith("FLOAT") else []
    elif group in ("amo", "lr", "sc"):
        width = 8 if "d" in suffixes else 4

    if group is None:
        if category == "FLOAT":
            if opcode.startswith(("fdiv", "fsqrt")):
                group = "fdiv"
            elif opcode.startswith(("fmadd", "fmsub", "fnmadd", "fnmsub")):
                group = "fma"
            elif opcode.startswith(("fadd", "fsub", "fmul")):
                group = "fadd"
            else:
                group = "fmisc"
        elif opcode.startswith(("div", "rem")):
            group = "div"
        elif opcode.startswith("mul"):
            group = "mul"
        else:
            group = "alu"

    return InstructionFacts(
        group=group,
        access_width=width,
        source_format=formats[-1] if formats else 64,
        dest_format=formats[0] if formats else 64,
    )


# ------------------------------------------------------------------------------
# History of the current program
# ------------------------------------------------------------------------------


@dataclass
class ProgramHistory:
    """What earlier instructions of the program leave for later ones."""

    length: int = 0
    previous: Tuple[str, bool] = ("start", False)  # group, trapped
    # Register -> (position, group) of the last instruction with this destination
    producers: Dict[int, Tuple[int, str]] = field(default_factory=dict)
    # (address, width) of the last stores, newest first
    stores: Deque[Tuple[int, int]] = field(default_factory=lambda: deque(maxlen=8))
    last_store: int = -100

    def record(self, execution: Execution) -> None:
        facts = facts_of(execution.opcode)
        trapped = execution.cause is not None
        self.previous = (facts.group, trapped)
        if not trapped:
            for register in execution.dests:
                self.producers[register] = (self.length, facts.group)
            address = accessed_address(execution)
            if address is not None and facts.group in ("store", "amo", "sc"):
                self.stores.appendleft((address, facts.access_width))
                self.last_store = self.length
        self.length += 1

    def pass_over(self, group: str, length: int = 1, trapped: bool = False) -> None:
        """Instructions that are not looked at one by one, like a jump or a vector instruction."""
        self.previous = (group, trapped)
        self.length += length

    def relation_to_stores(self, address: int, width: int) -> Tuple[str, int]:
        """How an access meets the bytes of the newest store it overlaps, and the store's age."""
        for age, (start, size) in enumerate(self.stores):
            if address < start + size and start < address + width:
                if (start, size) == (address, width):
                    relation = "same"
                elif start <= address and address + width <= start + size:
                    relation = "inside"
                elif address <= start and start + size <= address + width:
                    relation = "around"
                else:
                    relation = "partial"
                return relation, min(age, 3)
        return "none", 0


def accessed_address(execution: Execution) -> Optional[int]:
    if not facts_of(execution.opcode).access_width or not execution.sources:
        return None
    offset = 0
    if execution.literals:
        try:
            offset = int(execution.literals[0], 0)
        except ValueError:
            return None
    # The base is the last register operand: rd, imm(rs1) and rd, rs2, (rs1)
    return (execution.source_values[-1] + offset) & _MASK_64


# ------------------------------------------------------------------------------
# Behaviors
# ------------------------------------------------------------------------------


def behaviors_of(
    execution: Execution, history: ProgramHistory, memory: "MemoryMap"
) -> List[Behavior]:
    """
    Args:
        execution: The instruction
        history: The program before it
        memory: What the state before it says about data accesses
    """
    opcode, view, cause = execution.opcode, execution.before, execution.cause
    facts = facts_of(opcode)
    group = facts.group
    found: List[Behavior] = [("runs in", opcode, view.mode, cause)]

    if execution.sources:
        classes = tuple(
            operand_class(register, value, facts.source_format)
            for register, value in zip(execution.sources, execution.source_values)
        )
        found.append(("operands", opcode, classes))

    uses_float = any(r >= FPR_OFFSET for r in execution.sources + execution.dests)
    if execution.dests:
        result = operand_class(execution.dests[0], execution.dest_values[0], facts.dest_format)
        found.append(("result", opcode, result, execution.raised, cause))

    if uses_float:
        found.append(("FS", opcode, view.fs, cause))
        if execution.literals and execution.literals[-1] in _ROUNDING_MODES + ("dyn",):
            mode = execution.literals[-1]
            if mode == "dyn":
                mode = (_ROUNDING_MODES + ("5", "6", "7"))[view.frm]
            found.append(("rounds", opcode, mode, execution.raised))

    if facts.access_width:
        translation = tuple(value >> 60 for value in view.translation())
        sum_mxr = (view.mstatus >> 18) & 3
        address = accessed_address(execution)
        if address is not None:
            width = facts.access_width
            crossed = next(
                (line for line in (4096, 64, 16) if address % line + width > line), 0
            )
            found.append(
                (
                    "accesses",
                    opcode if group in ("load", "store") else group,
                    width,
                    address % width != 0,
                    crossed,
                    history.relation_to_stores(address, width),
                    cause,
                )
            )
            for rule in memory.rules(address, width):
                found.append(("meets", group, view.data_mode, sum_mxr, rule, cause))
        found.append(("access rights", group, view.data_mode, translation, sum_mxr, cause))

    if group == "csr":
        if opcode.startswith("csr"):
            csr, operand = execution.literals[0], execution.literals[1:]
            found.append(("csr", csr, opcode[:5], view.mode, cause))
            written = (
                integer_class(execution.source_values[0])
                if execution.source_values
                else "".join(operand)
            )
            found.append(("csr value", csr, opcode[4:5], written))
        else:
            found.append(("csr", opcode, view.fs, view.mode, cause))

    for register in execution.sources:
        producer = history.producers.get(register)
        if producer is not None and history.length - producer[0] <= 6:
            distance = min(history.length - producer[0], 4)
            # The result of an instruction with the destination x0 must not be forwarded
            relation = "reads from" if register else "reads x0 after"
            found.append((relation, group, producer[1], distance))
    found.append(("follows", group, cause is not None) + history.previous)
    return found
