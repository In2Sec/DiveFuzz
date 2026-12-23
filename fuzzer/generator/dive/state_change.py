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

"""What a change of the machine state consists of, and the parts all of them share."""

import random
from dataclasses import dataclass
from typing import List, Sequence, Tuple

from ..instr_generator.variables import reg_range
from .behavior_counts import Behavior

USER, SUPERVISOR, MACHINE = 0, 1, 3


@dataclass(frozen=True)
class StateChange:
    instructions: Tuple[str, ...]
    behaviors: Tuple[Behavior, ...]
    undoable: bool = True  # a trial run can be taken back


# Ends the lines of a state change in a seed. The mutator leaves them alone,
# because a sequence that lost an instruction may not come back.
_MARK = "# state change"


def mark_state_change(instructions: Sequence[str]) -> List[str]:
    return [f"{line}  {_MARK}" for line in instructions]


def is_state_change(line: str) -> bool:
    return line.rstrip().endswith(_MARK)


def random_register() -> str:
    return random.choice(reg_range)


def random_register_number() -> int:
    return random.randrange(len(reg_range))  # it starts with x0 and has no gaps


def machine_code(code: int) -> str:
    """An instruction as a number, because the -march of the seeds lacks its extension."""
    return f".4byte {code:#010x}"


def load_constant(value: int) -> List[str]:
    """
    Instructions that load a 64-bit value into t5. They are spelled out, as the
    assembler does it for li, because the fast encoder does not know li.
    """
    value &= (1 << 64) - 1
    value -= value >> 63 << 64
    if -2048 <= value < 2048:
        return [f"addi t5, zero, {value}"]
    lower = (value + 2048) % 4096 - 2048
    if _fits_in_32_bits(value):
        code = [f"lui t5, {(value - lower) >> 12 & 0xFFFFF}"]
        return code + [f"addiw t5, t5, {lower}"] if lower else code
    shift = (value & -value).bit_length() - 1
    if lower and not _fits_in_32_bits(value >> shift):
        return load_constant(value - lower) + [f"addi t5, t5, {lower}"]
    return load_constant(value >> shift) + [f"slli t5, t5, {shift}"]


def _fits_in_32_bits(value: int) -> bool:
    return -(1 << 31) <= value < 1 << 31
