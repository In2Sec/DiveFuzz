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
Page tables in the data of a seed, for programs generated with -e.

A program switches address translation on by writing one of the root pages to
satp, vsatp or hgatp. The tables never change while it runs. They lie at fixed
addresses behind mem_region, so the values for these registers are the same in
every seed, while the contents of the tables are random.

- Every set of tables maps the program at its physical address, because the
  program goes on at its next instruction when translation is switched on or
  off. The trap handlers belong to supervisor mode in all sets, the program to
  supervisor mode in some and to user mode in the others.
- A set has one page for each of three levels. Its root serves Sv39 and Sv48:
  entry 0 points to the root itself, which makes it the second level of Sv48.
- The pages that generated loads and stores use have random permissions.
- The entries that nothing else needs hold superpages, misaligned superpages,
  pointers to other tables or to nowhere, reserved bits and so on. A leaf never
  leads out of the pages below, so a wild access does no harm.

Two more pages contain nothing but returns to the address in t5, as the target
of jumps that may or may not be allowed to fetch there. Another one is for
accesses that are not cached.
"""

import random
from typing import Dict, List, NamedTuple, Optional, Tuple

from .riscv_asm_syntex import AsmProgram

# Numbers of 4 KB pages. link.ld puts mem_region at 0x80100000.
_PROGRAM = 0x80000
_FIRST_MAIN_PAGE = _PROGRAM + 2  # behind the startup code and the trap handlers
DATA_PAGES = (0x80100, 0x80101)  # mem_region
RETURN_PAGES = (0x80102, 0x80103)
_GUEST_ROOTS = tuple(range(0x80104, 0x80108))  # one table of four pages, aligned to its size
_GUEST_TABLES = (0x80108, 0x80109)
_SETS = tuple(0x8010A + 3 * number for number in range(4))
TABLE_PAGES = range(_GUEST_ROOTS[0], _SETS[-1] + 3)
_LAST_TABLES = (_GUEST_TABLES[1],) + tuple(root + 2 for root in _SETS)
# Loads and stores get here only by entries with a memory type (Svpbmt), and to the
# data pages only by entries without one. If a page were accessed both ways, the
# result of a load would depend on the caches.
UNCACHED_PAGE = TABLE_PAGES.stop
_TARGETS = DATA_PAGES + RETURN_PAGES + (UNCACHED_PAGE,)
# Guest page numbers without memory of their own. The second stage maps some of
# them to the tables of the first stage, with permissions that may be missing.
_ALIASES = range(0x80140, 0x80200)

_ENTRIES = 512
V, R, W, X, U, _G, A, D = (1 << bit for bit in range(8))
_ALL = V | R | W | X | A | D
_NAPOT = 1 << 63  # one entry for each of 16 pages in a row (Svnapot)
_NON_CACHEABLE, _IO = 1 << 61, 1 << 62  # memory types (Svpbmt)
_MEMORY_TYPE = _NON_CACHEABLE | _IO
_HIGH_BITS = 0x7FF << 53  # reserved, memory type and _NAPOT
PAGE_NUMBER = (1 << 44) - 1  # of the root, in satp, vsatp and hgatp, or in an entry after a shift

SV39, SV48 = 8, 9
_LEVELS = {SV39: 3, SV48: 4}
ADDRESS_BITS = 48  # of a physical address; nothing is mapped beyond them

# Indices for the topmost level of Sv48. The others make addresses that take a
# long sequence to load.
_NEAR = tuple(range(16)) + tuple(range(496, 512))


def atp(mode: int, identifier: int, root: int) -> int:
    """A value for satp, vsatp or hgatp; the identifier is the ASID or VMID."""
    return mode << 60 | identifier << 44 | root


def first_stage_roots(user: bool) -> Tuple[int, ...]:
    """Root pages of the sets that let the program run in user or in supervisor mode."""
    return _SETS[2:] if user else _SETS[:2]


SECOND_STAGE_ROOT = _GUEST_ROOTS[0]


class Translation(NamedTuple):
    """Where the tables lead to, no matter what the permissions say."""

    what: Tuple[str, str]  # what each of the two stages ends with
    physical: Optional[int]  # None if there is no such address
    cached: bool  # neither stage gives it a memory type


class PageTables:
    """The tables of one seed."""

    def __init__(self):
        self._entries: Dict[int, Dict[int, int]] = {page: {} for page in TABLE_PAGES}
        self._memory_type = random.choice((_NON_CACHEABLE, _IO))  # of UNCACHED_PAGE
        # Where unusual pointers lead to: tables, or pages that are only there
        # for the second stage or not at all
        tables = list(TABLE_PAGES[len(_GUEST_ROOTS) + len(_GUEST_TABLES) :])
        aliases = random.sample(_ALIASES, 40)
        self._pointed_to = tables + aliases[:12] + random.sample(_ALIASES, 4)
        self._add_second_stage(aliases, tables)
        for number, root in enumerate(_SETS):
            self._add_set(root, user=number >= 2)

    # ------------------------------------------------------------------
    # Contents
    # ------------------------------------------------------------------

    def _add_set(self, root: int, user: bool) -> None:
        middle, last = root + 1, root + 2
        shape = random.random() if not user else 1  # handlers and program differ in the U bit
        top, middle_table, last_table = (self._entries[page] for page in (root, middle, last))
        top[0] = _pointer(root)
        top[2] = _leaf(_PROGRAM, _ALL) if shape < 0.12 else _pointer(middle)
        middle_table[0] = _leaf(_PROGRAM, _ALL) if shape < 0.3 else _pointer(last)
        for page in range(256):
            for_user = user and _PROGRAM + page >= _FIRST_MAIN_PAGE
            last_table[page] = _leaf(_PROGRAM + page, _ALL | (U if for_user else 0))

        user_bit = U if user else 0
        self._add_data_pages(last_table, user_bit)
        for index in random.sample(_NEAR[3:], 14):
            top[index] = self._odd_entry(2, user_bit)
        for index in random.sample(range(1, _ENTRIES), 24):
            middle_table[index] = self._odd_entry(1, user_bit)
        for index in random.sample(range(264, _ENTRIES), 32):
            last_table[index] = self._odd_entry(0, user_bit)
        self._add_contiguous_pages(last_table, user_bit)
        self._add_last_page(root, user_bit)

    def _add_last_page(self, root: int, user_bit: int) -> None:
        """Map the page below the addresses that are not canonical, in one of the two modes."""
        middle, last = root + 1, root + 2
        way = [(root, 255, middle), (middle, 511, last)]
        if random.random() < 0.5:
            way = [(root, 255, root), (root, 511, middle), (middle, 511, last)]  # Sv48
        for table, index, target in way:
            self._entries[table][index] = _pointer(target)
        self._entries[last][511] = self._odd_entry(0, user_bit)

    def _add_second_stage(self, aliases: List[int], tables: List[int]) -> None:
        """Tables from guest-physical to physical addresses, where every leaf needs the U bit."""
        middle, last = _GUEST_TABLES
        shape = random.random()
        top, middle_table, last_table = (
            self._entries[page] for page in (SECOND_STAGE_ROOT, middle, last)
        )
        top[0] = _pointer(SECOND_STAGE_ROOT)
        top[2] = _leaf(_PROGRAM, _ALL | U) if shape < 0.12 else _pointer(middle)
        middle_table[0] = _leaf(_PROGRAM, _ALL | U) if shape < 0.3 else _pointer(last)
        for page in range(256):
            last_table[page] = _leaf(_PROGRAM + page, _ALL | U)
        # The tables of the first stage can be read, or no guest would run
        for page in tables:
            last_table[page & 511] = _leaf(page, V | R | A | U | random.choice((0, W, X, D)))

        self._add_data_pages(last_table, U)
        for index in random.sample(_NEAR[3:], 14):
            top[index] = self._odd_entry(2, U)
        for index in random.sample(range(1, _ENTRIES), 24):
            middle_table[index] = self._odd_entry(1, U)
        for page in aliases:
            target = random.choice(_TARGETS if random.random() < 0.4 else tables)
            last_table[page & 511] = self._unusual_leaf(target, _ALL | U)
        self._add_contiguous_pages(last_table, U)

    def _add_data_pages(self, table: Dict[int, int], user_bit: int) -> None:
        """Map the pages that the program accesses by their usual addresses."""
        for page in _TARGETS:
            table[page & 511] = self._unusual_leaf(page, _ALL | user_bit)
        if random.random() < 0.25:  # two addresses for the same page
            page, other = random.sample(DATA_PAGES, 2)
            table[page & 511] = self._unusual_leaf(other, _ALL | user_bit)

    @staticmethod
    def _add_contiguous_pages(table: Dict[int, int], user_bit: int) -> None:
        if random.random() < 0.5:
            entry = _NAPOT | _change_flags(_leaf(DATA_PAGES[0] | 8, _ALL | user_bit))
            table.update({index: entry for index in range(0x180, 0x190)})

    def _odd_entry(self, level: int, user_bit: int) -> int:
        """An entry that nothing depends on, for the given level (0 is the last one)."""
        choice = random.random()
        if level == 0 or choice < 0.35:
            target = _PROGRAM if level else random.choice(DATA_PAGES + _TARGETS)
            return self._unusual_leaf(target, _ALL | user_bit)
        if choice < 0.45:  # misaligned superpage
            return _leaf(random.choice(DATA_PAGES), _ALL | user_bit)
        if choice < 0.85:
            return _pointer(random.choice(self._pointed_to))
        if choice < 0.92:  # reserved bits of a pointer
            return _pointer(random.choice(_SETS) + 1) | random.choice((U, A, D, 1 << 61, _NAPOT))
        # More address bits than any memory has
        return _pointer(random.getrandbits(14) << 30 | random.getrandbits(20))

    def _unusual_leaf(self, page: int, flags: int) -> int:
        """A leaf with unusual flags, but with the memory type that the page has to have."""
        if page == UNCACHED_PAGE:
            return _change_flags(_leaf(page, flags | self._memory_type), memory_type=False)
        return _change_flags(_leaf(page, flags), memory_type=page not in DATA_PAGES)

    # ------------------------------------------------------------------
    # Lookup
    # ------------------------------------------------------------------

    @staticmethod
    def has(value: int) -> bool:
        """Whether satp, vsatp or hgatp with this value selects one of the tables."""
        return value >> 60 in _LEVELS and value & PAGE_NUMBER in (SECOND_STAGE_ROOT,) + _SETS

    def translate(self, address: int, first: int, second: int = 0) -> Translation:
        """
        Follow an address through the tables.

        Args:
            address: Virtual address
            first: Value of satp or vsatp
            second: Value of hgatp, 0 without a second stage
        """

        def locate(page: int) -> Optional[int]:
            return self._walk(page << 12, second, guest=True)[1]

        what, result, leaf = self._walk(
            address & (1 << 64) - 1, first, locate=locate if second else None
        )
        what_second = ""
        if result is not None and second:
            what_second, result, second_leaf = self._walk(result, second, guest=True)
            leaf |= second_leaf
        return Translation((what, what_second), result, cached=not leaf & _MEMORY_TYPE)

    def _walk(
        self, address: int, value: int, guest: bool = False, locate=None
    ) -> Tuple[str, Optional[int], int]:
        """One stage: what it ends with, the address it leads to, and the leaf entry."""
        levels = _LEVELS.get(value >> 60, 0)
        if not levels:
            return ("too large", None, 0) if address >> ADDRESS_BITS else ("bare", address, 0)
        bits = 9 * levels + 12
        if guest:
            if address >> (bits + 2):
                return "too large", None, 0
        elif address >> (bits - 1) not in (0, (1 << (65 - bits)) - 1):
            return "not canonical", None, 0
        page = value & PAGE_NUMBER
        for level in range(levels - 1, -1, -1):
            index = address >> (12 + 9 * level) & (2047 if guest and level == levels - 1 else 511)
            if locate:
                table = locate(page)
                if table is None:
                    return f"{level} table not mapped", None, 0
                page = table >> 12
            entry = self._entries.get(page + (index >> 9), {}).get(index & 511, 0)
            target = entry >> 10 & PAGE_NUMBER
            flags = f"{level} {entry & 0xFF:x} {(entry & _HIGH_BITS) >> 53:x}"
            if not entry & V:
                return f"{level} not valid", None, 0
            if not entry & (R | W | X):
                if not level or entry & (U | A | D | _HIGH_BITS):
                    return "reserved " + flags, None, 0
                page = target
                continue
            if entry & _NAPOT and not level and target & 15 == 8:
                target = target & ~15 | address >> 12 & 15
            if target & ((1 << 9 * level) - 1):
                return "misaligned " + flags, None, 0
            return flags, target << 12 | address & ((1 << (12 + 9 * level)) - 1), entry

    def random_address(self, first: int, second: int, page: int) -> int:
        """
        The address of a page on a random way through the tables.

        Args:
            first, second: As for translate()
            page: Physical page to arrive at if the way ends in a superpage

        Returns:
            A virtual address as a signed number, mostly one that has an entry,
            or a guest-physical one if there is no first stage
        """
        guest = not first >> 60
        if guest:
            first, second = second, 0
        levels = _LEVELS[first >> 60]
        if not guest and random.random() < 0.1:  # see _add_last_page
            return (1 << (9 * levels + 11)) - 4096
        address, table, on_the_way = 0, first & PAGE_NUMBER, True
        for level in range(levels - 1, -1, -1):
            indices = self._useful_indices(table, level) if on_the_way else []
            if not on_the_way:
                index = page >> 9 * level & 511
            elif indices and random.random() < 0.9:
                index = random.choice(indices)
            else:
                index = random.choice(_NEAR)
            address |= index << (12 + 9 * level)
            entry = self._entries.get(table, {}).get(index, 0)
            on_the_way = bool(entry & V) and not entry & (R | W | X)
            table = entry >> 10 & PAGE_NUMBER
            if second and on_the_way:
                table = (self._walk(table << 12, second, guest=True)[1] or 0) >> 12
        bits = 9 * levels + 12
        return address if guest else address - (address >> (bits - 1) << bits)

    def _useful_indices(self, table: int, level: int) -> List[int]:
        """Indices of the entries that do not lead to the program."""
        found = []
        for index, entry in self._entries.get(table, {}).items():
            leaf = entry & (R | W | X)
            if level == 3 and index not in _NEAR:
                continue
            if not level and leaf and entry >> 10 & PAGE_NUMBER < DATA_PAGES[0]:
                continue
            found.append(index)
        return found

    def random_entry(self) -> int:
        """The physical address of an entry that the program can do without."""
        table = random.choice([page for page in TABLE_PAGES if self._entries[page]])
        if table in _LAST_TABLES:
            # All but the pages of the program and, for the second stage, of the tables
            indices = [
                i for i in self._entries[table] if i > 255 and _PROGRAM + i not in TABLE_PAGES
            ]
        else:
            indices = [i for i in self._entries[table] if i not in (0, 2)]
        return table << 12 | random.choice(indices) << 3

    # ------------------------------------------------------------------
    # Assembly
    # ------------------------------------------------------------------

    def add_to(self, p: AsmProgram) -> None:
        """Append the return pages and the tables to a program, right behind mem_region."""
        p.comment("Targets for jumps: c.jr t5, and one jalr x0, 0(t5) across the page boundary")
        for count, code in ((2047, 0x8F02), (1, 0x0067), (1, 0x000F), (2047, 0x8F02)):
            p.directive("fill", f"{count}, 2, {code:#x}")
        p.comment("Page tables")
        for page in TABLE_PAGES:
            _render(p, self._entries[page])
        p.comment("The page that is not cached")
        p.directive("fill", f"512, 8, {random.getrandbits(32):#x}")


def _pointer(page: int) -> int:
    return page << 10 | V


def _leaf(page: int, flags: int) -> int:
    return page << 10 | flags


def _change_flags(entry: int, memory_type: bool = True) -> int:
    """
    Take away or add up to two flags of a leaf, and rarely one of the bits that
    are reserved or left to software, or that select a memory type.
    """
    for _ in range(random.choices((0, 1, 2), (45, 40, 15))[0]):
        entry ^= random.choice((V, R, W, X, U, A, D))
    if random.random() < 0.1:
        bits = [1 << bit for bit in (8, 9, 54, 57, 60)]
        entry |= random.choice(bits + 2 * [_NON_CACHEABLE, _IO] * memory_type)
    return entry


def _render(p: AsmProgram, table: Dict[int, int]) -> None:
    """Write a table, where runs of neighboring pages take a loop instead of a line each."""
    position = 0
    for index in sorted(table):
        if index < position:
            continue
        if index > position:
            p.data_zero(8 * (index - position))
        entry, length = table[index], 1
        while table.get(index + length) == entry + (length << 10):
            length += 1
        if length > 3:
            p.directive("set", f"entry, {entry:#x}")
            p.directive("rept", str(length))
            p.data_dword("entry")
            p.directive("set", "entry, entry + 0x400")
            p.directive("endr")
        else:
            length = 1
            p.data_dword(entry)
        position = index + length
    if position < _ENTRIES:
        p.data_zero(8 * (_ENTRIES - position))
