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
Keeps mutated programs from running for ever.

Two kinds of jumps depend on values that other instructions compute:

- A loop ends because its body counts a register down:
      li s11, 3 / bwd_0: / ... / addi s11, s11, -1 / bne s11, zero, bwd_0
- An indirect jump goes to the address in its register:
      la a0, fwd_1 / jalr t0, 0(a0) / ... / fwd_1:

If the mutator changes one of these instructions, or lets another one write such
a register, the loop does not end, or the program jumps to a random address and
takes one fetch fault after the other. JumpGuard finds the instructions that have
to stay as they are, and the registers that the others must not write.
"""

import re
from typing import List, NamedTuple, Optional, Sequence, Set, Tuple

from ...instr_generator import get_instruction_format
from ...reg_analyzer.register_mapping import RegisterMapping

_RA = 1


class _Instruction(NamedTuple):
    target: Optional[str]  # of a direct jump or a branch
    is_indirect_jump: bool
    writes: Set[int]  # integer registers without x0
    reads: Set[int]


def _parse(line: str) -> Tuple[Optional[str], Optional[_Instruction]]:
    """The label and the instruction of a line, each None if there is none."""
    text = line.split("#", 1)[0].strip()
    label = re.match(r"([\w.$]+):", text)
    if label:
        text = text[label.end() :]
        label = label.group(1)
    mnemonic, *operands = re.split(r"[\s,()]+", text.strip().rstrip(")"))
    if not mnemonic:
        return label, None

    instr_format = get_instruction_format(mnemonic)
    category = instr_format.get("category", "")
    is_direct_jump = "LABEL" in instr_format.get("variables", [])
    registers = [RegisterMapping.xpr_name_to_num(operand) for operand in operands]
    if mnemonic in ("c.jal", "c.jalr"):
        written, read = [_RA], registers
    elif category in ("BRANCH", "STORE", "STORE_SP") or mnemonic in ("c.j", "c.jr"):
        written, read = [], registers
    else:
        # The destination comes first. Compressed instructions mostly read it as well.
        written, read = registers[:1], registers[0 if mnemonic.startswith("c.") else 1 :]
    return label, _Instruction(
        target=operands[-1] if is_direct_jump else None,
        is_indirect_jump=category == "JUMP" and not is_direct_jump,
        writes=set(written) - {None, 0},
        reads=set(read) - {None, 0},
    )


class JumpGuard:
    """Knows for each line of a program what a mutation must not do to it."""

    def __init__(self, lines: Sequence[str]):
        parsed = [_parse(line) for line in lines]
        self._instructions = [instruction for _, instruction in parsed]
        self._kept = [False] * len(parsed)
        self._reserved: List[Set[int]] = [set() for _ in parsed]

        labels = {}  # those before the current line, so a jump to one of them leads back
        for index, (label, instruction) in enumerate(parsed):
            if label:
                labels[label] = index
            if instruction is None:
                continue
            if instruction.target in labels:
                self._keep_loop(labels[instruction.target], index)
            elif instruction.is_indirect_jump:
                self._kept[index] = True
                self._keep_origin(instruction.reads, index)

    def keeps(self, index: int) -> bool:
        """Whether line `index` has to stay as it is."""
        return self._kept[index]

    def allows(self, index: int, replacement: str) -> bool:
        """Whether `replacement` may take the place of line `index`."""
        _, instruction = _parse(replacement)
        return instruction is None or not instruction.writes & self._reserved[index]

    def _keep_loop(self, start: int, end: int):
        """Line `end` jumps back to line `start`: keep what decides how often."""
        self._kept[end] = True
        needed = set(self._instructions[end].reads)
        size = 0
        while size < len(needed):
            size = len(needed)
            for index in range(start, end):
                self._reserved[index] |= needed
                if self._keep_if_it_writes(index, needed):
                    needed |= self._instructions[index].reads
        self._keep_origin(needed, start)

    def _keep_origin(self, needed: Set[int], end: int):
        """Keep the instructions before line `end` that give the registers `needed` their values."""
        for index in reversed(range(end)):
            if not needed:
                break
            self._reserved[index] |= needed
            if self._keep_if_it_writes(index, needed):
                instruction = self._instructions[index]
                needed = (needed - instruction.writes) | instruction.reads

    def _keep_if_it_writes(self, index: int, registers: Set[int]) -> bool:
        instruction = self._instructions[index]
        if instruction is None or not instruction.writes & registers:
            return False
        self._kept[index] = True
        return True
