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
Instruction sequences that change the machine state in the middle of a program.

Random instructions leave most of it as the template set it up: a program stays
in one privilege level from its first to its last instruction, delegates no
trap, takes no interrupt and never touches mstatus, mepc or mtvec. The
sequences here do all of that.

Each of them is straight-line code that goes on at its next instruction no
matter what traps on the way, and that may be cut short after any instruction.
They use t5, which no generated instruction reads or writes. Whether the
program can still go on afterwards depends on the state it is in, so the caller
tries a sequence on Spike first.
"""

import random
from dataclasses import replace
from typing import Dict, List, Optional, Tuple

from .behavior import MachineView
from .behavior_counts import Behavior
from .cores import Core
from .memory_protection import MemoryProtection
from .state_change import (
    MACHINE,
    SUPERVISOR,
    USER,
    StateChange,
    load_constant,
    machine_code,
    random_register,
    random_register_number,
)
from .trials import BACK_TO_MACHINE_MODE


def _bits(mask: int) -> List[int]:
    return [bit for bit in range(64) if mask >> bit & 1]


# ------------------------------------------------------------------------------
# Status registers
# ------------------------------------------------------------------------------

# Field -> (lowest bit, width). Left out: the endianness, which many cores
# hardwire, and reserved bits.
_MSTATUS_FIELDS = {
    "SIE": (1, 1), "MIE": (3, 1), "SPIE": (5, 1), "MPIE": (7, 1), "SPP": (8, 1),
    "VS": (9, 2), "MPP": (11, 2), "FS": (13, 2), "MPRV": (17, 1), "SUM": (18, 1),
    "MXR": (19, 1), "TVM": (20, 1), "TW": (21, 1), "TSR": (22, 1), "SDT": (24, 1),
}  # fmt: skip
_SSTATUS_FIELDS = ("SIE", "SPIE", "SPP", "VS", "FS", "SUM", "MXR", "SDT")
_UNITS_ON = 0x6600  # FS and VS dirty

_MPV = 39
_SPV = 7

# Instructions to meet a unit that is off
_USES = {
    "FS": (
        "fadd.s ft0, ft1, ft2", "fmv.x.d a0, ft0", "flw ft0, 0(t6)", "fsd ft0, 0(t6)",
        "csrrs a0, fcsr, zero", "csrrs a0, frm, zero", "vfadd.vv v8, v8, v8",
    ),
    "VS": (
        "vadd.vv v8, v8, v8", "vfadd.vv v8, v8, v8", "vsetvli zero, zero, e8, m1, ta, ma",
        "vle8.v v8, (t6)", "vse8.v v8, (t6)", "csrrs a0, vl, zero", "csrrs a0, vstart, zero",
        "csrrs a0, vxsat, zero",
    ),
}  # fmt: skip

# ------------------------------------------------------------------------------
# Registers that only hold a value or switch something that the program survives
# ------------------------------------------------------------------------------

_ANY = (1 << 64) - 1
_ADDRESS = (1 << 38) - 1  # positive addresses that are valid in every translation mode
_EXCEPTIONS = 0xF0B1FF  # causes that can be delegated, without the ecalls from S and M mode
_ECALL_FROM_S = 1 << 9  # if delegated, supervisor mode has no way back to machine mode
_S_INTERRUPTS = 0x222  # software, timer and external interrupt of supervisor mode
_VS_INTERRUPTS = 0x444

_ENVCFG = 1 << 59 | 0xF1  # DTE, the switches for cache block operations, FIOM

# CSR -> bits to write. A program takes interrupts only from pending bits that
# it sets itself: a real source would interrupt every simulator somewhere else.
_SUPERVISOR_CSRS = {
    "sscratch": _ANY, "sepc": _ADDRESS, "scause": 0x3F, "stval": _ADDRESS, "scounteren": 0xFFFFFFFF,
    "senvcfg": 0xF1, "sie": _S_INTERRUPTS, "sip": _S_INTERRUPTS,
}  # fmt: skip
_MACHINE_CSRS = {
    "mscratch": _ANY, "mepc": _ADDRESS, "mcause": 0x3F, "mtval": _ADDRESS, "mcounteren": 0xFFFFFFFF,
    "menvcfg": _ENVCFG, "medeleg": _EXCEPTIONS, "mideleg": _S_INTERRUPTS, "mie": _S_INTERRUPTS,
    "mip": _S_INTERRUPTS, "mcountinhibit": 0xFFFFFFFD, "mstatus": 0x17E19AA, "mcontext": 0xFFFF,
    # Below machine mode Smstateen can make this one and hcontext trap, which Spike ignores
    "scontext": 0xFFFFFFFF,
}  # fmt: skip
# miselect, siselect and vsiselect, with the bits that every core has. Not every
# assembler knows them, and a rollback does not undo them.
_REGISTER_SELECTS = {"0x350": 0xFF, "0x150": 0xFFF, "0x250": 0xFFF}
_HYPERVISOR_CSRS = {
    "hstatus": 0x7003C0, "hedeleg": _EXCEPTIONS, "hideleg": _VS_INTERRUPTS,
    "hcounteren": 0xFFFFFFFF, "henvcfg": _ENVCFG, "htval": _ADDRESS, "vsstatus": 0x10C6122,
    "vsepc": _ADDRESS, "vscause": 0x3F, "vstval": _ADDRESS, **_REGISTER_SELECTS,
}  # fmt: skip
_ONLY_IN_MACHINE_MODE = {"hcontext": 0xFFFF}

# CSRs that get their old value back at once, because the program or the trials
# (see Trials) could not go on with another one
_SWAPPED_CSRS = {"mtvec": _ANY, "stvec": _ANY, "satp": _ANY}
_SWAPPED_HYPERVISOR_CSRS = {
    "vstvec": _ANY, "vsatp": _ANY, "hgatp": _ANY, "hvip": _VS_INTERRUPTS, "hie": _VS_INTERRUPTS,
    "vsie": _S_INTERRUPTS, "vsip": _S_INTERRUPTS,
}  # fmt: skip

# ------------------------------------------------------------------------------
# System instructions
# ------------------------------------------------------------------------------

_DRET = machine_code(0x7B200073)
_URET = machine_code(0x00200073)  # of the withdrawn N extension
_FENCES = ("fence.tso", "fence r, rw", "fence rw, w", "fence w, r", "fence iorw, iorw", "fence.i")

# Name -> (machine code without registers, register fields)
_HYPERVISOR_INSTRUCTIONS = {
    "hfence.vvma": (0x22000073, "rs1 rs2"), "hfence.gvma": (0x62000073, "rs1 rs2"),
    "hlv.b": (0x60004073, "rd"), "hlv.bu": (0x60104073, "rd"), "hlv.h": (0x64004073, "rd"),
    "hlv.hu": (0x64104073, "rd"), "hlvx.hu": (0x64304073, "rd"), "hlv.w": (0x68004073, "rd"),
    "hlv.wu": (0x68104073, "rd"), "hlvx.wu": (0x68304073, "rd"), "hlv.d": (0x6C004073, "rd"),
    "hsv.b": (0x62004073, "rs2"), "hsv.h": (0x66004073, "rs2"), "hsv.w": (0x6A004073, "rs2"),
    "hsv.d": (0x6E004073, "rs2"),
    "sinval.vma": (0x16000073, "rs1 rs2"), "hinval.vvma": (0x26000073, "rs1 rs2"),
    "hinval.gvma": (0x66000073, "rs1 rs2"), "sfence.w.inval": (0x18000073, ""),
    "sfence.inval.ir": (0x18100073, ""),
}  # fmt: skip
_T6 = 31


def _is_custom(address: int) -> bool:
    """Whether a CSR address is set aside for custom use, where Spike cannot tell what is right."""
    access, privilege, block = address >> 10, address >> 8 & 3, address >> 6 & 3
    if privilege == USER:
        return access == 2 or (access == 3 and block == 3)
    return (access == 1 or access == 2 or access == 3) and block == 3


# ------------------------------------------------------------------------------
# The sequences
# ------------------------------------------------------------------------------


class StateChanges:
    """Proposes state changes that make sense in the current state."""

    # Kind of change -> weight, by privilege level
    _WEIGHTS = {
        USER: {
            "machine_mode": 40, "csr_probe": 15, "system": 15, "far_access": 20, "far_jump": 10,
        },
        SUPERVISOR: {
            "machine_mode": 25, "supervisor_return": 12, "status": 11, "csr_value": 11,
            "csr_probe": 7, "system": 11, "unit_off": 8, "translation": 8, "far_access": 10,
            "far_jump": 5,
        },
        MACHINE: {
            "lower_mode": 36, "supervisor_return": 4, "status": 10, "csr_value": 13,
            "csr_swap": 5, "csr_probe": 6, "system": 6, "interrupt": 6, "vectored": 2,
            "translation": 3, "region": 6, "far_access": 2, "far_jump": 1,
        },
    }  # fmt: skip

    def __init__(self, core: Core, protection: MemoryProtection):
        """
        Args:
            core: The core that the program is for
            protection: Proposes the changes that concern memory accesses
        """
        self._core = core
        self._protection = protection
        self._fields = {
            name: place for name, place in _MSTATUS_FIELDS.items() if name not in core.fixed_status
        }
        self._kinds = {
            "machine_mode": self._machine_mode, "lower_mode": self._lower_mode,
            "supervisor_return": self._supervisor_return, "status": self._status,
            "csr_value": self._csr_value, "csr_swap": self._csr_swap,
            "csr_probe": self._csr_probe, "vectored": self._vectored,
            "interrupt": self._interrupt, "system": self._system, "unit_off": self._unit_off,
            "translation": protection.translation, "far_access": protection.far_access,
            "far_jump": protection.far_jump,
        }  # fmt: skip
        if core.protection:
            self._kinds["region"] = protection.region

    def propose(self, view: MachineView, count: int) -> List[StateChange]:
        """
        Different changes of one kind, or fewer if the kind has no more to
        offer. The kind is drawn first, because the kinds with thousands of
        variants would crowd out the ones with a handful otherwise.

        Args:
            view: The current state
            count: Number of attempts to find a change
        """
        if view.prv != USER and not (view.fs and view.vs) and random.random() < 0.4:
            return [self._units_on(view)]
        weights = {k: w for k, w in self._WEIGHTS[view.prv].items() if k in self._kinds}
        if not view.virtual:
            weights.pop("unit_off", None)
        if not (view.satp or view.vsatp or view.hgatp):
            # Without page tables one address is like the other
            weights["far_access"] /= 4
            weights["far_jump"] /= 4
        kind = random.choices(list(weights), list(weights.values()))[0]
        proposed: Dict[Tuple[str, ...], StateChange] = {}
        for _ in range(count):
            change = self._kinds[kind](view)
            if change is not None:
                proposed[change.instructions] = change
        return list(proposed.values())

    @staticmethod
    def closing() -> Tuple[str, ...]:
        """The end of a program: the footer writes to memory, which has to work."""
        return BACK_TO_MACHINE_MODE + ("lui t5, 32", "csrrc zero, mstatus, t5")  # MPRV off

    # Privilege levels

    def _machine_mode(self, view: MachineView) -> StateChange:
        return StateChange(BACK_TO_MACHINE_MODE, (("state", "machine mode", view.mode),))

    def _lower_mode(self, view: MachineView) -> StateChange:
        """
        mret with a new mstatus, to machine mode as well now and then, and
        often with new page tables.
        """
        prv = random.choices((USER, SUPERVISOR, MACHINE), (45, 45, 10))[0]
        virtual = self._core.hypervisor and prv != MACHINE and random.random() < 0.35
        after = replace(view, prv=prv, virtual=virtual)
        code, tables, after = self._prepare(after)
        status, seen = 0, []
        for name, (low, width) in self._fields.items():
            value = self._status_value(name, width)
            if name == "MIE":
                value = 0  # an interrupt between here and mret would change mepc
            elif name == "MPP":
                value = prv
            status |= value << low
            seen.append((name, value))
        code += load_constant(status) + ["csrrw zero, mstatus, t5"]
        if virtual:
            code += self._virtual_units_on(view)
            code += load_constant(1 << _MPV) + ["csrrs zero, mstatus, t5"]
        way, far = self._return("mret", "mepc", after)
        return StateChange(
            tuple(code + way),
            (("state", "mret", view.mode, after.mode),)
            + tables
            + far
            + tuple(("state", "mret", after.mode, name, value) for name, value in seen),
        )

    def _supervisor_return(self, view: MachineView) -> Optional[StateChange]:
        """sret to supervisor or user mode, or to their virtual counterparts."""
        user, spie = random.random() < 0.5, random.random() < 0.5
        virtual = self._core.hypervisor and not view.virtual and random.random() < 0.35
        after = replace(view, prv=USER if user else SUPERVISOR, virtual=virtual or view.virtual)
        code, tables = [], ()
        if view.prv == MACHINE:
            code, tables, after = self._prepare(after)
        elif not self._protection.maps_program(after):
            return None
        code.append("csrrci zero, sstatus, 2")  # an interrupt would change sepc
        code += load_constant(0x100 | 0x20 * spie)  # SPP, SPIE
        code.append(f"csrr{'c' if user else 's'} zero, sstatus, t5")
        if virtual:
            code += self._virtual_units_on(view)
        if not view.virtual and virtual != bool(view.hstatus >> _SPV & 1):
            # A trap out of VS or VU mode has set it
            code += load_constant(1 << _SPV)
            code.append(f"csrr{'s' if virtual else 'c'} zero, hstatus, t5")
        way, far = self._return("sret", "sepc", after)
        tsr = view.mstatus >> 22 & 1
        return StateChange(
            tuple(code + way),
            (("state", "sret", view.mode, after.mode, spie, tsr),) + tables + far,
        )

    def _prepare(
        self, after: MachineView
    ) -> Tuple[List[str], Tuple[Behavior, ...], MachineView]:
        """
        What machine mode has to do before the program can go on in another
        mode, often with new page tables; see MemoryProtection.switch_for().
        """
        code, tables = [], ()
        if after.prv != MACHINE:
            if after.medeleg & _ECALL_FROM_S:
                code += ["addi t5, zero, 512", "csrrc zero, medeleg, t5"]
            if self._core.protection and not self._protection.is_open(after):
                code += self._protection.open()
            if random.random() < 0.4 or not self._protection.maps_program(after):
                switch, tables, after = self._protection.switch_for(after)
                code += switch
        return code, tables, after

    def _return(
        self, instruction: str, epc: str, after: MachineView
    ) -> Tuple[List[str], Tuple[Behavior, ...]]:
        """
        mret or sret to the instruction behind it. Now and then the way there
        leads through a return page, or through an address where the first
        fetch in the new mode fails.
        """
        target = self._protection.far_target(after) if random.random() < 0.2 else None
        if target is None:
            code = ["auipc t5, 0", "addi t5, t5, 16", f"csrrw zero, {epc}, t5", instruction]
            return code, ()
        address, seen = target
        code = load_constant(address) + [f"csrrw zero, {epc}, t5"]
        code += ["auipc t5, 0", "addi t5, t5, 12", instruction]
        return code, tuple([("state", instruction) + what for what in seen])

    @staticmethod
    def _virtual_units_on(view: MachineView) -> List[str]:
        if view.virtual_units_on:
            return []
        return load_constant(_UNITS_ON) + ["csrrs zero, vsstatus, t5"]

    # Status fields

    @staticmethod
    def _status_value(name: str, width: int) -> int:
        # Off makes all instructions of the unit trap, so it stays rare
        if name in ("FS", "VS"):
            return random.choices((0, 1, 2, 3), (1, 3, 3, 3))[0]
        return random.getrandbits(width)

    def _units_on(self, view: MachineView) -> StateChange:
        csr = "mstatus" if view.prv == MACHINE else "sstatus"
        code = load_constant(_UNITS_ON) + [f"csrrs zero, {csr}, t5"]
        return StateChange(tuple(code), (("state", "units on", csr),))

    def _status(self, view: MachineView) -> StateChange:
        """Set or clear one to three fields of mstatus or sstatus, and read them back at times."""
        csr = "mstatus" if view.prv == MACHINE else "sstatus"
        names = [n for n in self._fields if csr == "mstatus" or n in _SSTATUS_FIELDS]
        chosen = random.sample(names, random.choice((1, 1, 2, 3)))
        op = random.choice(("csrrs", "csrrc"))
        mask, seen = 0, []
        for name in chosen:
            low, width = self._fields[name]
            bits = random.randrange(1, 1 << width)
            mask |= bits << low
            seen.append(("state", csr, op, name, bits, view.mode))
        code = load_constant(mask) + [f"{op} {random_register()}, {csr}, t5"]
        if random.random() < 0.4:
            code.append(f"csrrs {random_register()}, {csr}, zero")
        return StateChange(tuple(code), tuple(seen))

    def _unit_off(self, view: MachineView) -> StateChange:
        """
        Use a unit that vsstatus switches off. Everywhere but in VS mode
        _status() does it, and there it has to be on again before the next trial.
        """
        name = random.choice(list(_USES))
        use = random.choice(_USES[name])
        code = load_constant(3 << self._fields[name][0])
        code += ["csrrc zero, sstatus, t5", use, "csrrs zero, sstatus, t5"]
        return StateChange(tuple(code), (("state", "unit off", name, use),))

    # Other CSRs

    def _csr_value(self, view: MachineView) -> StateChange:
        csrs = dict(_SUPERVISOR_CSRS)
        if view.prv == MACHINE:
            csrs = random.choice((_SUPERVISOR_CSRS, _MACHINE_CSRS, _MACHINE_CSRS))
        if self._core.hypervisor and not view.virtual and random.random() < 0.3:
            csrs = dict(_HYPERVISOR_CSRS)
            if view.prv == MACHINE:
                csrs.update(_ONLY_IN_MACHINE_MODE)
        csr = random.choice(list(csrs))
        mask = csrs[csr]
        ops = ("csrrs", "csrrc", "csrrw")
        # csrrw would clear PBMTE, and page tables must not change without a fence
        op = random.choice(ops[:2] if csr in ("menvcfg", "henvcfg") else ops)
        what, value = self._value_within(mask)
        code = load_constant(value) + [f"{op} {random_register()}, {csr}, t5"]
        if random.random() < 0.6:
            code.append(f"csrrs {random_register()}, {csr}, zero")
        return StateChange(
            tuple(code),
            (("state", csr, op, what), ("state", csr, op, view.mode)),
            undoable=csr not in _REGISTER_SELECTS,
        )

    @staticmethod
    def _value_within(mask: int) -> Tuple[object, int]:
        """A value for the bits of a mask, and what is special about it."""
        choice = random.random()
        if choice < 0.6:
            bit = random.choice(_bits(mask))
            return bit, 1 << bit
        if choice < 0.7:
            return "none", 0
        if choice < 0.8:
            return "all", _ANY if mask in (_ANY, _ADDRESS) else mask & 0x7FFFFFFF
        return "some", random.getrandbits(31) & mask

    def _csr_swap(self, view: MachineView) -> StateChange:
        """Write a CSR and swap its old value back at once, which also reads the new one."""
        csrs = _SWAPPED_CSRS
        if self._core.hypervisor and random.random() < 0.6:
            csrs = _SWAPPED_HYPERVISOR_CSRS
        csr = random.choice(list(csrs))
        what, value = self._value_within(csrs[csr])
        code = ["csrrci zero, mstatus, 8"] + load_constant(value)  # no interrupt in between
        code += [f"csrrw t5, {csr}, t5", f"csrrw {random_register()}, {csr}, t5"]
        return StateChange(tuple(code), (("state", csr, "swap", what),))

    def _vectored(self, view: MachineView) -> StateChange:
        """Switch a trap vector between direct and vectored mode; the handlers support both."""
        csr = random.choice(("mtvec", "stvec"))
        op = "csrrsi" if random.random() < 0.7 else "csrrci"
        return StateChange((f"{op} zero, {csr}, 1",), (("state", csr, op),))

    def _csr_probe(self, view: MachineView) -> Optional[StateChange]:
        """
        Access any CSR address. A read may find a CSR or trap. A write is only
        done where it has to trap: to a read-only CSR or one of a higher level.
        """
        address = random.randrange(4096)
        privilege = address >> 8 & 3
        too_low = privilege == MACHINE != view.prv or view.prv == USER != privilege
        if _is_custom(address) and not too_low:
            return None
        if random.random() < 0.8:
            code = f"csrrs {random_register()}, {address:#x}, zero"
        elif too_low or address >> 10 == 3:
            code = f"csrrw {random_register()}, {address:#x}, {random_register()}"
        else:
            return None
        return StateChange((code,), (("state", "csr probe", address, code[:5], view.mode),))

    # Interrupts

    def _interrupt(self, view: MachineView) -> StateChange:
        """Make interrupts pending and enabled, taken here or, if delegated, in a lower mode."""
        if self._core.hypervisor and random.random() < 0.3:
            return self._virtual_interrupt()
        bits = random.choice((0x2, 0x20, 0x200, 0x22, 0x202, 0x220, 0x222))
        delegated, enabled, stay = (random.random() < 0.5 for _ in range(3))
        code = load_constant(bits)
        code.append(f"csrrw zero, mideleg, {'t5' if delegated else 'zero'}")
        code += ["csrrs zero, mie, t5", "csrrs zero, mip, t5"]
        if enabled and not view.mstatus & 8:
            code.append("csrrsi zero, mstatus, 8")
        # A core may take an interrupt a little later, and not at a CSR instruction
        code += ["nop", "nop"]
        if not stay:
            code.append("csrrc zero, mip, t5")
        return StateChange(tuple(code), (("state", "interrupt", bits, delegated, enabled, stay),))

    @staticmethod
    def _virtual_interrupt() -> StateChange:
        """The same for the interrupts of VS mode, which HS mode or VS mode takes later."""
        bits = random.choice((0x4, 0x4, 0x4, 0x40, 0x400, 0x44, 0x444))
        delegated, enabled = random.random() < 0.6, random.random() < 0.7
        code = load_constant(bits)
        code.append(f"csrrw zero, hideleg, {'t5' if delegated else 'zero'}")
        code += ["csrrw zero, hie, t5", "csrrw zero, hvip, t5"]
        code.append(f"csrr{'s' if enabled else 'c'}i zero, vsstatus, 2")  # SIE
        seen = ("state", "virtual interrupt", bits, delegated, enabled)
        return StateChange(tuple(code), (seen,))

    # System instructions

    def _system(self, view: MachineView) -> StateChange:
        registers = ("zero", random_register())
        rs1, rs2 = random.choice(registers), random.choice(registers)
        fence = ("sfence.vma", (f"sfence.vma {rs1}, {rs2}",))
        choices = [fence, fence, ("dret", (_DRET,)), ("uret", (_URET,))]
        line = random.choice(_FENCES)
        choices.append((line, (line,)))
        if view.prv != MACHINE:
            choices.append(("mret", ("mret",)))
            if view.mstatus >> 21 & 1:
                choices.append(("wfi", ("wfi",)))  # TW: it traps instead of waiting
        else:
            # The interrupt is pending but disabled, so wfi goes on at once
            wait = ("csrrci zero, mstatus, 8", "csrrsi zero, mie, 2", "csrrsi zero, mip, 2")
            choices.append(("wfi", wait + ("wfi", "csrrci zero, mip, 2")))
        if view.prv == USER:
            choices.append(("sret", ("sret",)))
        if self._core.hypervisor:
            choices += [self._hypervisor_instruction() for _ in range(4)]
        name, code = random.choice(choices)
        traps = view.mstatus >> 20 & 7  # TVM, TW, TSR
        return StateChange(code, (("state", name, view.mode, traps), ("state", name, view.mode)))

    @staticmethod
    def _hypervisor_instruction() -> Tuple[str, Tuple[str, ...]]:
        name, (code, fields) = random.choice(list(_HYPERVISOR_INSTRUCTIONS.items()))
        if fields == "rs1 rs2":
            for shift in (15, 20):
                code |= random.choice((0, random_register_number())) << shift
        elif fields:
            code |= _T6 << 15 | random_register_number() << (7 if fields == "rd" else 20)
        return name, (machine_code(code),)
