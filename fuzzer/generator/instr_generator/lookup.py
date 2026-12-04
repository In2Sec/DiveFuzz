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

"""Which extension defines an instruction, derived from INSTRUCTION_FORMATS."""

from .formats import INSTRUCTION_FORMATS

# No mnemonic is defined in two extensions (tests/test_tables.py checks this),
# so the mapping does not depend on the order of INSTRUCTION_FORMATS.
EXTENSION_OF = {
    instr: ext
    for ext, instrs in INSTRUCTION_FORMATS.items()
    for instr in instrs
}


def get_instruction_type(instruction):
    """Return the INSTRUCTION_FORMATS key that defines `instruction`, or "Unknown"."""
    return EXTENSION_OF.get(instruction, "Unknown")
