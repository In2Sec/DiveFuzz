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
Which entries of the page tables and of PMP an address meets.

This serves to tell accesses apart and to find harmless addresses. Whether an
access is allowed is up to Spike.
"""

from typing import Iterator, Optional, Sequence, Tuple

from ..asm_template_manager.page_tables import (
    DATA_PAGES,
    RETURN_PAGES,
    TABLE_PAGES,
    UNCACHED_PAGE,
    PageTables,
    Translation,
)
from .behavior import MachineView

_PAGE = 4096

# The physical pages that loads and stores may touch, by (whether it is a store,
# whether it is cached). Nothing writes to the pages that do not change.
_CONSTANT = RETURN_PAGES + tuple(TABLE_PAGES)
_ACCESSIBLE = {
    (False, True): DATA_PAGES + _CONSTANT,
    (False, False): (UNCACHED_PAGE,) + _CONSTANT,
    (True, True): DATA_PAGES,
    (True, False): (UNCACHED_PAGE,),
}


class MemoryMap:
    def __init__(self, tables: PageTables, view: MachineView, access: str = "data"):
        """
        Args:
            tables: Page tables of the program
            view: The current state
            access: "data" for loads and stores, "fetch" for instructions, or
                "guest" for hlv and hsv
        """
        self._tables = tables
        self._regions = view.pmp_regions
        if access == "guest":
            self.virtual = True
            self.first, self.second = view.vsatp, view.hgatp
        else:
            self.virtual = view.virtual if access == "fetch" else view.data_mode[1]
            self.first, self.second = view.translation(access == "fetch")

    @property
    def translated(self) -> bool:
        """Whether the tables of the program are in use, and no others."""
        used = [value for value in (self.first, self.second) if value >> 60]
        return bool(used) and all(self._tables.has(value) for value in used)

    def physical(self, address: int) -> Optional[int]:
        """The physical address, None if the page tables lead nowhere."""
        return self._translate(address).physical

    def _translate(self, address: int) -> Translation:
        return self._tables.translate(address, self.first, self.second)

    def rules(self, address: int, width: int) -> Iterator[Tuple]:
        """What decides about an access, for each of the pages it touches."""
        if not self.translated and not self._regions:
            return
        for number, (start, size) in enumerate(_pages(address, width)):
            entry, physical, _ = self._translate(start)
            if self.translated:
                yield ("page", number) + entry
            if self._regions and physical is not None:
                yield "region", number, self._region(physical, size)

    def _region(self, address: int, size: int) -> str:
        for start, end, rights in self._regions:
            if start < address + size and address < end:
                part = "" if start <= address and address + size <= end else "part of "
                return f"{part}{rights:x}"
        return "none"

    def stays_in(self, address: int, width: int, pages: Sequence[int]) -> bool:
        """
        Whether an access touches none but the given physical pages, no matter
        if it is allowed.
        """
        found = (self.physical(start) for start, _ in _pages(address, width))
        return all(physical is None or physical >> 12 in pages for physical in found)

    def is_harmless(self, address: int, width: int, writes: bool) -> bool:
        """Whether a load or store touches none but the pages that are there for it."""
        found = (self._translate(start) for start, _ in _pages(address, width))
        return all(
            to.physical is None or to.physical >> 12 in _ACCESSIBLE[writes, to.cached]
            for to in found
        )

    def is_cached(self, address: int, width: int) -> bool:
        return all(self._translate(start).cached for start, _ in _pages(address, width))


def _pages(address: int, width: int) -> Iterator[Tuple[int, int]]:
    """The parts of an access in the pages it touches, as (address, size)."""
    first = min(width, _PAGE - address % _PAGE)
    yield address, first
    if first < width:
        yield address + first, width - first
