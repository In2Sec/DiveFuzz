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

"""Runs a mutated program on Spike before it is written, as -e does with every generated instruction."""

import tempfile
from pathlib import Path

from ...reg_analyzer.elf_compiler import generate_elf
from ...reg_analyzer.spike_session import SPIKE_ENGINE_AVAILABLE, SpikeSession

_END = 0x0000006B  # the instruction behind the program in every template
# It runs in place of _END. Reaching the end is not enough: if nothing can be fetched any
# more, the trap handler skips one instruction after the other, and the end as well.
_AT_THE_END, _REGISTER, _VALUE = 0x5A500F93, 31, 0x5A5  # li t6, 0x5a5
_MAX_INSTRUCTIONS = 100_000
_STEPS_PER_INSTRUCTION = 1000  # in a loop, with a trap for each instruction, it takes about 300


def reaches_its_end(program: str, march: str, spike_isa: str) -> bool:
    """
    Whether `program`, the text of a .S file, comes to its end on Spike.

    A program that cannot be tried, because the Spike engine is missing or the
    program does not assemble, counts as one that does.
    """
    if not SPIKE_ENGINE_AVAILABLE:
        return True
    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory) / "program.S"
        source.write_text(program)
        elf = generate_elf(source_path=str(source), spike_args=f"-march={march}")
        if elf is None:
            return True
        with SpikeSession(elf, spike_isa, _MAX_INSTRUCTIONS) as session:
            return session.initialize() and _run(session)


def _run(session: SpikeSession) -> bool:
    code = _code_of_the_program(session) + [_AT_THE_END]
    try:
        session.execute_sequence(code, [4] * len(code), _STEPS_PER_INSTRUCTION * len(code))
    except RuntimeError:  # too many steps
        return False
    return session.get_xpr(_REGISTER) == _VALUE


def _code_of_the_program(session: SpikeSession) -> list:
    code = []
    address = session.get_current_pc()
    while len(code) < _MAX_INSTRUCTIONS:
        word = int.from_bytes(session.read_memory(address + 4 * len(code), 4), "little")
        if word == _END:
            break
        code.append(word)
    return code
