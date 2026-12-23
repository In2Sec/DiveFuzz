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

"""What -e has to know about the cores, by template."""

from dataclasses import dataclass
from typing import Tuple


@dataclass(frozen=True)
class Core:
    # Extensions that the -march of the seeds may lack. Spike has to raise an
    # exception exactly where the core does. Else the finished program soon leaves
    # the path on which its instructions were chosen, and may not come to its end.
    letters: str = "c"  # single-letter extensions
    extensions: Tuple[str, ...] = ("zicntr", "zihpm")
    # At least eight PMP entries
    protection: bool = True
    # The smallest region that a PMP entry can cover, in bytes. The core makes a
    # smaller one that large.
    protection_grain: int = 4
    # Bits of a physical address. The PMP entries hold no more of them.
    address_bits: int = 32
    # Whether entries of the TLB carry the address space they belong to, so that
    # tables with an ASID or VMID of their own need no fence
    address_spaces: bool = False
    # Sv48 in addition to Sv39
    sv48: bool = False
    # Fields of mstatus that must keep their value
    fixed_status: Tuple[str, ...] = ()
    # Whether software can switch extensions off in misa, as it can on Spike
    writable_misa: bool = False

    @property
    def hypervisor(self) -> bool:
        return "h" in self.letters


_CORES = {
    "xiangshan": Core(
        letters="cvh",
        extensions=(
            "zicntr", "zihpm", "zfh", "zfa", "zvfh", "zicbom", "zicbop", "zicboz", "svinval",
            "svnapot", "svpbmt", "sstc", "sscofpmf", "ssdbltrp", "smstateen", "smaia", "ssaia",
            "smnpm", "ssnpm",
        ),
        protection_grain=4096, address_bits=48, address_spaces=True, sv48=True,
    ),
    "rocket": Core(writable_misa=True),
    "cva6": Core(protection_grain=8, address_bits=56),
    # See _nutshell_m_machine_mode_init for MPRV
    "nutshell": Core(extensions=(), protection=False, fixed_status=("MPRV",)),
}  # fmt: skip


def core_of(template_type: str) -> Core:
    return _CORES.get(template_type, Core())


def spike_isa(isa: str, template_type: str) -> str:
    """The ISA string for Spike: the -march of the seeds and what the core has besides."""
    core = core_of(template_type)
    base, *named = isa.split("_")
    letters = base[4:] + core.letters
    base = base[:4] + "".join(letter for letter in "imafdgcvh" if letter in letters)
    return "_".join([base, *named, *(e for e in core.extensions if e not in named)])
