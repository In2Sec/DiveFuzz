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
Loads and stores that meet each other.

Random offsets in a 4 KB window hardly ever touch the bytes of a recent store,
so store-to-load forwarding, partial overlaps and accesses across a line or
page are next to never exercised. Here a part of the generated accesses is
moved to such an address. Everything stays inside the window of
MemoryAccessManager, and the base register stays t6.
"""

import random
import re
from typing import List, Optional, Tuple

from .behavior import ProgramHistory, facts_of

# Offsets that imm12(t6) can reach, see MemoryAccessManager.get_safe_offset_for_t6
_FIRST_OFFSET, _END_OFFSET = -2048, 2048
# t6 points to a page boundary, so offsets and addresses cross the same lines
_LINES = (16, 64, 4096)

_NEAR_STORE = 0.45  # share of accesses that aim at the bytes of a recent store
_ACROSS_LINE = 0.15  # share that aims across a line, if misaligned accesses are allowed

_T6_ACCESS = re.compile(r"-?\d+(?=\(t6\)$)")

# Loads to try right behind a store
_LOADS = [
    ("lb", "RV_I"), ("lbu", "RV_I"), ("lh", "RV_I"), ("lhu", "RV_I"), ("lw", "RV_I"),
    ("lwu", "RV64_I"), ("ld", "RV64_I"), ("flw", "RV_F"), ("fld", "RV_D"),
]  # fmt: skip


def loads_of(extensions: List[str]) -> List[Tuple[str, str]]:
    """The loads that a profile with these extensions has, as (name, extension)."""
    return [(name, extension) for name, extension in _LOADS if extension in extensions]


def aim(
    instruction: str,
    base: int,
    history: ProgramHistory,
    misaligned: bool,
    near_store: bool = False,
) -> str:
    """
    Move a part of the loads and stores to an address that relates to earlier
    stores or crosses a line. Every other instruction is returned as it is.

    Args:
        instruction: Generated instruction
        base: Value of t6
        history: The program so far
        misaligned: Whether the address may be misaligned
        near_store: Aim at a recent store in any case
    """
    if facts_of(instruction.split(None, 1)[0]).group not in ("load", "store"):
        return instruction
    if not _T6_ACCESS.search(instruction):
        return instruction
    width = facts_of(instruction.split(None, 1)[0]).access_width

    choice = 0 if near_store else random.random()
    offset = None
    if choice < _NEAR_STORE:
        offset = _near_store(width, base, history, misaligned)
    elif choice < _NEAR_STORE + _ACROSS_LINE and misaligned:
        offset = _across_line(width)
    if offset is None or not _FIRST_OFFSET <= offset <= _END_OFFSET - width:
        return instruction
    return _T6_ACCESS.sub(str(offset), instruction)


def _near_store(width: int, base: int, history: ProgramHistory, misaligned: bool) -> Optional[int]:
    """An offset whose access overlaps one of the recent stores."""
    if not history.stores:
        return None
    # The newest store is the likeliest one to be still in flight
    address, size = history.stores[min(int(random.expovariate(0.7)), len(history.stores) - 1)]
    start = address - base
    if random.random() < 0.3 and start % width == 0:
        return start
    overlapping = range(start - width + 1, start + size)
    if not misaligned:
        overlapping = [offset for offset in overlapping if offset % width == 0]
    return random.choice(overlapping) if overlapping else None


def _across_line(width: int) -> Optional[int]:
    if width == 1:
        return None
    line = random.choice(_LINES)
    boundary = random.randrange(-(2048 // line), 2048 // line + 1) * line
    return boundary - random.randrange(1, width)
