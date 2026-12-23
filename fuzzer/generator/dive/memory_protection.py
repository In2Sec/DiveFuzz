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
Changes of address translation and of physical memory protection (PMP), and
accesses that run into them.

The generated loads and stores reach two pages only. Here a program also jumps
to and accesses addresses on random ways through its page tables. Every such
address leads to a page that is there for it, or nowhere, so the program goes on
behind the access whether it is allowed or not.
"""

import random
from dataclasses import replace
from typing import List, Optional, Tuple

from ..asm_template_manager.page_tables import (
    ADDRESS_BITS,
    DATA_PAGES,
    PAGE_NUMBER,
    RETURN_PAGES,
    SECOND_STAGE_ROOT,
    SV39,
    SV48,
    UNCACHED_PAGE,
    PageTables,
    atp,
    first_stage_roots,
)
from ..instr_generator.memory_manager import MemoryAccessManager
from ..instr_generator.variables import float_range, reg_range
from .behavior import DIRTY, MachineView
from .behavior_counts import Behavior
from .cores import Core
from .memory_map import MemoryMap
from .state_change import (
    MACHINE,
    USER,
    StateChange,
    load_constant,
    machine_code,
    random_register_number,
)

_PAGE = 4096
_PROGRAM = 0x80000000
_T5 = 30

SFENCE = "sfence.vma zero, zero"
HFENCE_VVMA = machine_code(0x22000073)
HFENCE_GVMA = machine_code(0x62000073)
_FENCES = {"satp": SFENCE, "vsatp": HFENCE_VVMA, "hgatp": HFENCE_GVMA}

_LOADS = ("lb", "lbu", "lh", "lhu", "lw", "lwu", "ld", "flw", "fld")
_STORES = ("sb", "sh", "sw", "sd", "fsw", "fsd")

# Name -> (machine code without registers, bytes)
_GUEST_LOADS = {
    "hlv.b": (0x60004073, 1), "hlv.bu": (0x60104073, 1), "hlv.h": (0x64004073, 2),
    "hlv.hu": (0x64104073, 2), "hlvx.hu": (0x64304073, 2), "hlv.w": (0x68004073, 4),
    "hlv.wu": (0x68104073, 4), "hlvx.wu": (0x68304073, 4), "hlv.d": (0x6C004073, 8),
}  # fmt: skip
_GUEST_STORES = {
    "hsv.b": (0x62004073, 1), "hsv.h": (0x66004073, 2), "hsv.w": (0x6A004073, 4),
    "hsv.d": (0x6E004073, 8),
}  # fmt: skip
# On the cache block that an address belongs to. cbo.inval is left out, because
# what it leaves in memory depends on the caches.
_BLOCK_OPERATIONS = {
    "cbo.clean": 0x0010200F, "cbo.flush": 0x0020200F, "cbo.zero": 0x0040200F,
    "prefetch.i": 0x00006013, "prefetch.r": 0x00106013, "prefetch.w": 0x00306013,
}  # fmt: skip
_BLOCK = 64

_Access = Tuple[str, str, int, int, bool]

# PMP
_OPEN_ENTRY = 7  # allows everything the entries before it do not match
_RIGHTS = {"none": 0, "r": 1, "x": 4, "rw": 3, "rx": 5}
_TOR, _NA4, _NAPOT = 0x08, 0x10, 0x18
_LOCKED = 0x80


class MemoryProtection:
    def __init__(self, tables: PageTables, core: Core, misaligned: bool):
        """
        Args:
            tables: Page tables of the program
            core: The core that the program is for
            misaligned: Whether accesses may be misaligned
        """
        self._tables = tables
        self._core = core
        self._misaligned = misaligned
        self._space = random.getrandbits(9) << 3  # upper part of the ASIDs and VMIDs

    # ------------------------------------------------------------------
    # Address translation
    # ------------------------------------------------------------------

    @staticmethod
    def maps_program(view: MachineView) -> bool:
        """Whether the page tables in use, if any, let the current mode execute the program."""
        first, _ = view.translation(fetch=True)
        return not first or first & PAGE_NUMBER in first_stage_roots(view.prv == USER)

    def _tables_for(self, csr: str, user: bool) -> Tuple[int, Tuple]:
        """A value for satp, vsatp or hgatp, and what is special about it."""
        if random.random() < 0.15:
            return 0, (csr, "off")
        mode = SV48 if self._core.sv48 and random.random() < 0.35 else SV39
        if csr == "hgatp":
            return atp(mode, self._space | 2 | mode & 1, SECOND_STAGE_ROOT), (csr, mode)
        # Every combination of tables and mode has an ASID of its own
        number = random.randrange(2)
        identifier = self._space | user << 2 | number << 1 | mode & 1
        return atp(mode, identifier, first_stage_roots(user)[number]), (csr, mode, user)

    def _switch(self, csr: str, user: bool) -> Tuple[List[str], Behavior, int]:
        """Instructions that select other page tables, what they do, and the CSR's new value."""
        value, what = self._tables_for(csr, user)
        code: List[str] = []
        if value:
            # In one piece, because supervisor mode runs with it at once. The
            # mode and the identifier are moved in front of the page number.
            code += [f"lui t5, {value >> 44:#x}", "slli t5, t5, 23", "addi t5, t5, 1025"]
            code += ["slli t5, t5, 9", f"addi t5, t5, {(value & 0xFFFFF) - (1025 << 9)}"]
        code.append(f"csrrw zero, {csr}, {'t5' if value else 'zero'}")
        fence = not self._core.address_spaces or random.random() < 0.5
        if fence:
            code.append(_FENCES[csr])
        return code, ("state", "tables") + what + (fence,), value

    def switch_for(
        self, after: MachineView
    ) -> Tuple[List[str], Tuple[Behavior, ...], MachineView]:
        """
        Select page tables for a lower mode in machine mode.

        Args:
            after: The state in which the program will go on

        Returns:
            The instructions, what they do, and the state with the new tables
        """
        csrs: Tuple[str, ...] = ("satp",)
        if after.virtual:
            both = ("vsatp", "hgatp")
            csrs = random.choice((("vsatp",), ("hgatp",), both, both))
        code, seen = [], []
        for csr in csrs:
            instructions, what, value = self._switch(csr, after.prv == USER)
            code += instructions
            seen.append(what)
            after = replace(after, **{csr: value})
        return code, tuple(seen), after

    def translation(self, view: MachineView) -> StateChange:
        """Select other tables for this mode, or those that a lower mode or hlv and hsv use."""
        guests = self._core.hypervisor and not view.virtual
        csr = random.choice(("satp", "satp", "vsatp", "hgatp")) if guests else "satp"
        # The program goes on in supervisor mode with the new tables, which had
        # better not be those of user mode, or the next instruction faults
        user = random.random() < (0.5 if view.prv == MACHINE or csr != "satp" else 0.1)
        code, what, _ = self._switch(csr, user)
        return StateChange(tuple(code), (what + (view.mode,),))

    # ------------------------------------------------------------------
    # Physical memory protection
    # ------------------------------------------------------------------

    @staticmethod
    def is_open(view: MachineView) -> bool:
        """Whether PMP lets all modes execute the program."""
        return view.pmp_open and not any(
            start < DATA_PAGES[0] * _PAGE and end > _PROGRAM and rights & 7 != 7
            for start, end, rights in view.pmp_regions
        )

    def open(self) -> List[str]:
        """Allow everything, with the last entry, so that the others can make exceptions."""
        code = ["addi t5, zero, -1", f"csrrw zero, pmpaddr{_OPEN_ENTRY}, t5"]
        code += load_constant((_NAPOT | 7) << 8 * _OPEN_ENTRY) + ["csrrw zero, pmpcfg0, t5"]
        return code + self.fences()

    def fences(self) -> List[str]:
        """
        What has to follow a change of PMP before the next access. A core may have
        checked the access before, and cached the result with the translation.
        """
        return [SFENCE, HFENCE_GVMA] if self._core.hypervisor else [SFENCE]

    def region(self, view: MachineView) -> StateChange:
        """Restrict the access to a part of the data pages, the page tables or the return pages."""
        config = [view.pmpcfg >> 8 * entry & 0xFF for entry in range(_OPEN_ENTRY + 1)]
        # An address that belongs to no entry may be the start of the next one's region
        free = [
            entry
            for entry in range(_OPEN_ENTRY)
            if not config[entry] and config[entry + 1] & 0x18 != _TOR
        ]
        if config[_OPEN_ENTRY] & 0x1F != _NAPOT | 7 or not free or random.random() < 0.15:
            return StateChange(tuple(self.open()), (("state", "pmp", "open"),))

        entry = random.choice(free)
        rights = random.choices(list(_RIGHTS), (3, 3, 1, 2, 1))[0]
        where = random.choices(("data", "returns", "tables"), (55, 20, 25))[0]
        size = 1 << random.choice((2, 3, 3, 4, 5, 6, 8, 11, 12, 12))
        if where == "tables":
            start = self._tables.random_entry()
        else:
            pages = DATA_PAGES if where == "data" else RETURN_PAGES
            start = random.choice(pages) * _PAGE + random.randrange(0, _PAGE, 4)
        # The core would make a smaller region larger than Spike does
        size = max(size, self._core.protection_grain)
        start -= start % self._core.protection_grain
        code: List[str] = []
        if entry - 1 in free and random.random() < 0.4:
            # From one address to the other, in units of four bytes
            matching = _TOR
            size = min(size, _PAGE - start % _PAGE)
            code += load_constant(start >> 2) + [f"csrrw zero, pmpaddr{entry - 1}, t5"]
            code += load_constant((start + size) >> 2) + [f"csrrw zero, pmpaddr{entry}, t5"]
        else:
            matching = _NA4 if size == 4 else _NAPOT
            start -= start % size
            ones = (size >> 3) - 1 if size > 4 else 0
            code += load_constant(start >> 2 | ones) + [f"csrrw zero, pmpaddr{entry}, t5"]

        # A locked entry holds in machine mode, too, and until the next reset.
        # One of them is enough, because the program has to live with it.
        locked = not view.pmpcfg & 0x8080808080808080 and random.random() < 0.1
        setting = matching | _RIGHTS[rights] | (_LOCKED if locked else 0)
        code += load_constant(setting << 8 * entry) + ["csrrs zero, pmpcfg0, t5"]
        return StateChange(
            tuple(code + self.fences()),
            (
                ("state", "pmp", where, matching, rights, locked),
                ("state", "pmp", where, matching, size),
            ),
            undoable=not locked,
        )

    # ------------------------------------------------------------------
    # Far accesses
    # ------------------------------------------------------------------

    def far_access(self, view: MachineView) -> Optional[StateChange]:
        """One to three accesses to a page on a random way through the page tables."""
        guest = self._core.hypervisor and not view.virtual and view.prv != USER
        guest = guest and random.random() < 0.4
        memory = MemoryMap(self._tables, view, "guest" if guest else "data")
        page = self._random_page(memory, DATA_PAGES)
        if memory.translated and random.random() < 0.15:
            page = UNCACHED_PAGE * _PAGE
        accesses = self._guest_accesses() if guest else self._plain_accesses()
        if self._core.hypervisor and random.random() < 0.15:
            accesses = self._block_operation()

        mode, status = view.data_mode, (view.mstatus >> 18) & 3
        # The immediate operands reach half a page in both directions
        code = load_constant(page + _PAGE // 2)
        seen: List[Behavior] = []
        for name, line, offset, width, writes in accesses:
            address = page + offset
            if not memory.is_harmless(address - address % width, width, writes) or (
                not memory.is_harmless(address, width, writes)
            ):
                return None
            if name.startswith("fl") and view.fs != DIRTY and not memory.is_cached(address, width):
                # Co-simulation takes the result of an uncached load from the core,
                # and does not see that it makes FS dirty
                return None
            code.append(line)
            if not memory.translated and not memory.virtual:
                seen.append(("state", name, mode, "beyond memory"))
            seen += [("state", name, mode, status, rule) for rule in memory.rules(address, width)]
        return StateChange(tuple(code), tuple(seen)) if seen else None

    def _random_page(self, memory: MemoryMap, targets: Tuple[int, ...]) -> int:
        page = random.choice(targets)
        if not memory.translated:
            beyond_memory = 0 if memory.virtual else 1 << random.randrange(ADDRESS_BITS, 64)
            return page * _PAGE | beyond_memory
        address = self._tables.random_address(memory.first, memory.second, page)
        if random.random() < 0.08:
            address ^= 1 << random.randrange(38, 63)  # most likely not canonical
        return address

    def _offset(self, width: int) -> int:
        """Where in a page an access starts."""
        if self._misaligned and width > 1 and random.random() < 0.3:
            line = random.choice((16, 64, _PAGE, _PAGE))
            return random.randrange(line, _PAGE + 1, line) - random.randrange(1, width)
        return random.randrange(0, _PAGE, width)

    # The accesses as (name, instruction, offset in the page, bytes, whether it
    # writes), for t5 in the middle of the page

    def _plain_accesses(self) -> List[_Access]:
        accesses = []
        for _ in range(random.choice((1, 1, 2, 3))):
            writes = random.random() < 0.45
            name = random.choice(_STORES if writes else _LOADS)
            width = MemoryAccessManager.ACCESS_WIDTH[name]
            offset = self._offset(width)
            register = random.choice(float_range if name.startswith("f") else reg_range)
            line = f"{name} {register}, {offset - _PAGE // 2}(t5)"
            accesses.append((name, line, offset, width, writes))
        return accesses

    def _guest_accesses(self) -> List[_Access]:
        # These instructions have no immediate operand
        offset = self._offset(8)
        accesses = [_move_to(offset)]
        for _ in range(random.choice((1, 1, 2, 3))):
            writes = random.random() < 0.35
            table = _GUEST_STORES if writes else _GUEST_LOADS
            name, (code, width) = random.choice(list(table.items()))
            register = random_register_number() << (20 if writes else 7)
            line = machine_code(code | _T5 << 15 | register)
            accesses.append((name, line, offset, width, writes))
        return accesses

    @staticmethod
    def _block_operation() -> List[_Access]:
        name, code = random.choice(list(_BLOCK_OPERATIONS.items()))
        offset = random.randrange(0, _PAGE, 8)
        line = machine_code(code | _T5 << 15)
        return [_move_to(offset), (name, line, offset - offset % _BLOCK, _BLOCK, True)]

    def far_jump(self, view: MachineView) -> Optional[StateChange]:
        """
        Call one of the return pages by a random way through the page tables.
        If it must not be executed, the trap handlers return in its place.
        """
        target = self.far_target(view)
        if target is None:
            return None
        address, seen = target
        base = address - address % _PAGE + _PAGE // 2
        code = load_constant(base) + [f"jalr t5, {address - base}(t5)"]
        return StateChange(tuple(code), tuple([("state", "jump") + what for what in seen]))

    def far_target(self, view: MachineView) -> Optional[Tuple[int, List[Behavior]]]:
        """
        An address in a return page, or one from which nothing can be fetched.
        The code there goes on at the address in t5, and the trap handlers do.

        Args:
            view: The state in which the program gets there

        Returns:
            The address and what is special about it
        """
        memory = MemoryMap(self._tables, view, "fetch")
        page = self._random_page(memory, RETURN_PAGES)
        if not memory.translated and random.random() < 0.5:
            page = random.choice(RETURN_PAGES) * _PAGE
        if not memory.stays_in(page, _PAGE, RETURN_PAGES):
            return None
        # The last instruction of the first page goes on in the second one
        end = random.random() < 0.25
        offset = _PAGE - 2 if end else random.randrange(2, _PAGE - 2, 2)
        if end and memory.physical(page) == RETURN_PAGES[0] * _PAGE:
            if memory.physical(page + _PAGE) not in (None, RETURN_PAGES[1] * _PAGE):
                return None
        seen: List[Behavior] = [(view.mode, end, memory.physical(page) is None)]
        for rule in memory.rules(page + offset, 4 if end else 2):
            seen.append((view.mode, rule))
        return page + offset, seen


def _move_to(offset: int) -> _Access:
    return "address", f"addi t5, t5, {offset - _PAGE // 2}", 0, 1, False
