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
Runs instructions on Spike and takes them back.

Everything -e decides is decided on the result of such a trial: which of
several candidates shows the rarest behavior, and whether the program can go
on after a change of the machine state.
"""

import re
from typing import Callable, List, Optional, Sequence, Tuple

from ..asm_template_manager.constants import MACHINE_MODE_REQUEST
from ..asm_template_manager.riscv_asm_syntex import CSR
from ..reg_analyzer.instruction_parser import InstructionParser
from .behavior import INTERRUPT, MEMORY, NOT_SKIPPED, UNKNOWN_CAUSE, Execution, MachineView
from .cores import Core

_MACHINE_MODE = 3
_MAX_STEPS = 200

Code = List[Tuple[int, int]]  # (machine code, size)

# Brings a program back to machine mode, see _dive_trap_handlers in template_builder.py
BACK_TO_MACHINE_MODE = (f"addi a7, zero, {MACHINE_MODE_REQUEST}", "ecall")

# Raises an exception in every mode, and the trap handler skips it
_ILLEGAL = ".4byte 0xffffffff"
# Does so in all modes but machine mode, like a wfi if mstatus.TW is set
_ONLY_IN_MACHINE_MODE = "csrrs zero, mscratch, zero"
_TW = 1 << 21

# (exception pc, cause) of the modes that can handle a trap
_TRAP_CSRS = ((CSR.MEPC, CSR.MCAUSE), (CSR.SEPC, CSR.SCAUSE), (CSR.VSEPC, CSR.VSCAUSE))

# What the handlers may overwrite: x13, and for a request a7 and t5
HANDLER_REGISTERS = frozenset((13, 17, 30))

# Writes that a rollback does not undo: some CSRs are missing from it, and a
# locked PMP entry stays locked
_NEVER_RESTORED = ("vsscratch", "mtinst", "mtval2", "stimecmp", "vstimecmp")
_PMP_LOCKS = 0x8080808080808080  # the L bits of a pmpcfg register
# Registers with PBMTE, which changes the meaning of page tables, see machine_state.py
_KEPT = ("menvcfg", "henvcfg")

_S_INTERRUPTS, _VS_INTERRUPTS, _SSIP = 0x222, 0x444, 0x2

_BASE_REGISTER = re.compile(r"\((\w+)\)")


def _is_guarded(csr: str) -> bool:
    """Whether there are values that a program must not write to a CSR."""
    return csr in _NEVER_RESTORED or csr in _KEPT or csr.startswith("pmpcfg")


def has_guarded_csr(instructions: Sequence[str]) -> bool:
    """
    Whether one of these instructions accesses such a CSR. A jump sequence must
    not contain it, because it is not known before what will be written.
    """
    return any(
        line.startswith("csrr") and _is_guarded(InstructionParser.literal_operands(line)[0])
        for line in instructions
    )


def _is_forbidden(
    opcode: str, literals: Sequence[str], sources: Sequence[int], source_values: Sequence[int]
) -> bool:
    """Whether a CSR instruction may write something that cannot be undone or must stay."""
    csr = literals[0]
    if not _is_guarded(csr):
        return False
    if not HANDLER_REGISTERS.isdisjoint(sources):
        return True  # after an interrupt it would write another value
    written = source_values[0] if source_values else int(literals[1], 0)
    if csr.startswith("pmpcfg"):
        written &= _PMP_LOCKS
    return written != 0 or (csr in _KEPT and opcode.startswith("csrrw"))


class Trials:
    def __init__(self, validator, core: Core):
        """
        Args:
            validator: InstructionValidator of the program; trials use its
                encoder, parser and Spike session
            core: The core that the program is for
        """
        self._core = core
        self._encoder = validator.encoder
        self._parser = validator.parser
        self._spike = validator.spike_session
        self._read_register = validator._read_register
        # Without the return address in t5, a jump to nowhere does not come back,
        # so that this fails if a trap vector does not lead to its handler
        self._way_back = self.encode(("addi t5, zero, 0", _ILLEGAL) + BACK_TO_MACHINE_MODE)
        self._nop = self.encode(("nop",))
        self._handlers = self._trap_handlers()

    def encode(self, instructions: Sequence[str]) -> Code:
        return [code for line in instructions for code in self._encoder.encode_sequence(line)]

    def view(self) -> MachineView:
        """The machine state in front of the next instruction."""
        csr = self._spike.get_csr
        mode = self._spike.get_privilege_state()
        return MachineView(
            prv=mode.prv,
            virtual=mode.v,
            mstatus=csr(CSR.MSTATUS),
            vsstatus=csr(CSR.VSSTATUS),
            hstatus=csr(CSR.HSTATUS),
            vsatp=csr(CSR.VSATP),
            hgatp=csr(CSR.HGATP),
            satp=csr(CSR.SATP),
            medeleg=csr(CSR.MEDELEG),
            frm=csr(CSR.FRM) & 7,
            pmpcfg=csr(CSR.PMPCFG0),
            pmpaddr=tuple(csr(CSR.PMPADDR0 + entry) for entry in range(8)),
        )

    def run(self, instruction: str, before: MachineView) -> Optional[Execution]:
        """
        Run an instruction and undo it.

        Args:
            instruction: The instruction
            before: The current state

        Returns:
            What it did, or None if it cannot be encoded or undone, or if Spike
            does not get to the next instruction
        """
        spike = self._spike
        try:
            codes, sizes = zip(*self._encoder.encode_sequence(instruction))
        except RuntimeError:
            return None
        opcode, sources, dests, _ = self._parser.parse_instruction_full(instruction)
        flags = spike.get_csr(CSR.FFLAGS)
        source_values = tuple(self._read_register(r) for r in sources)
        literals = tuple(self._parser.literal_operands(instruction))
        if opcode.startswith("csrr") and _is_forbidden(opcode, literals, sources, source_values):
            return None
        pc = spike.get_current_pc()
        try:
            spike.execute_sequence(codes, sizes)
        except RuntimeError:
            spike.restore_checkpoint_and_reset()
            return None
        execution = Execution(
            instruction=instruction,
            opcode=opcode,
            literals=literals,
            sources=tuple(sources),
            source_values=source_values,
            dests=tuple(dests),
            dest_values=tuple(self._read_register(r) for r in dests),
            before=before,
            raised=spike.get_csr(CSR.FFLAGS) & ~flags,
            cause=self._cause_of_trap(pc) if spike.was_last_execution_trapped() else None,
        )
        spike.restore_checkpoint_and_reset()
        return execution

    def _cause_of_trap(self, pc: int) -> int:
        """Cause of the trap that the instruction at pc ran into."""
        for epc, cause in _TRAP_CSRS:
            code = self._spike.get_csr(cause)
            interrupt = code >> 63
            goes_on_at = pc if interrupt or code in NOT_SKIPPED else pc + 4
            if self._spike.get_csr(epc) == goes_on_at:
                return INTERRUPT * interrupt + (code & 63)
        return UNKNOWN_CAUSE  # handled by a mode whose CSRs are hidden now

    def survives(self, instructions: Sequence[str]) -> bool:
        """
        Whether the program can go on after these instructions: the trap
        handlers still skip an instruction that raises an exception, and still
        bring the program back to machine mode. Trials must be possible, too.
        """
        try:
            if "wfi" in instructions and not self._goes_on_after_wfi(instructions):
                return False
            return self.survives_code(self.encode(instructions))
        except RuntimeError:
            return False  # not encodable

    def _goes_on_after_wfi(self, instructions: Sequence[str]) -> bool:
        """
        Whether the wfi in this sequence raises an exception or finds a pending
        interrupt. Otherwise it must not even be tried, because Spike would
        still be waiting after the rollback.
        """
        csr = self._spike.get_csr

        def goes_on() -> bool:
            if self._spike.get_privilege_state().prv != _MACHINE_MODE:
                return csr(CSR.MSTATUS) & _TW != 0
            return csr(CSR.MIP) & csr(CSR.MIE) != 0

        # The mode at the wfi is only known by running something there: it is
        # machine mode if the current one cannot fetch the program, for example
        before = tuple(instructions[: instructions.index("wfi")])
        return self._ends_with(goes_on, self.encode(before + (_ONLY_IN_MACHINE_MODE,)), _MAX_STEPS)

    def survives_code(self, code: Code, max_steps: int = _MAX_STEPS) -> bool:
        """The same for encoded instructions."""
        misa = self._spike.get_csr(CSR.MISA)
        return (
            self._ends_with(
                lambda: (
                    self._can_be_restored()
                    and self._is_the_same_on_the_core(misa)
                    and self._trap_handlers() == self._handlers
                ),
                code,
                max_steps,
            )
            # An interrupt that they leave behind is taken at the next instruction
            and self._ends_with(self._can_be_restored, code + self._nop, max_steps)
            and self._ends_with(
                lambda: (
                    self._spike.get_privilege_state().prv == _MACHINE_MODE
                    and self._can_be_restored()
                ),
                code + self._way_back,
                max_steps,
            )
        )

    def _ends_with(self, condition: Callable[[], bool], code: Code, max_steps: int) -> bool:
        """Whether instructions lead to a certain state. They are undone in any case."""
        codes, sizes = zip(*code)
        try:
            self._spike.execute_sequence(codes, sizes, max_steps)
            return condition()
        except RuntimeError:
            return False
        finally:
            self._spike.restore_checkpoint_and_reset()

    def _trap_handlers(self) -> Tuple[int, ...]:
        """
        Where all modes go after a trap. This must not change, even if no mode
        needs it at the moment. Only the bits for vectored mode are left out.
        """
        vectors = (CSR.MTVEC, CSR.STVEC, CSR.VSTVEC)
        return tuple(self._spike.get_csr(vector) & ~3 for vector in vectors)

    def _can_be_restored(self) -> bool:
        """
        Whether a rollback to the current state brings back exactly this state.
        If not, the program and Spike would part from here on.
        """
        csr = self._spike.get_csr
        if (csr(CSR.HIE) ^ csr(CSR.HVIP)) & _VS_INTERRUPTS:
            return False  # hvip is restored to the value of hie
        view = self.view()
        if not view.virtual:
            return True
        # In VS and VU mode, sie and sip are saved from the copies of VS mode but
        # restored to the registers of HS mode, and restoring fflags or vxsat
        # aborts the whole process if vsstatus says that their unit is off
        delegated = csr(CSR.MIDELEG)
        same_sie = not (csr(CSR.MIE) ^ csr(CSR.SIE)) & delegated & _S_INTERRUPTS
        same_sip = not (csr(CSR.MIP) ^ csr(CSR.SIP)) & delegated & _SSIP
        return same_sie and same_sip and view.virtual_units_on

    def _is_the_same_on_the_core(self, misa: int) -> bool:
        """
        Whether the current state is the same on a core that leaves software
        less choice than Spike, in misa and in the PMP entries.

        Args:
            misa: Its value before the last instructions
        """
        core = self._core
        if not core.writable_misa and self._spike.get_csr(CSR.MISA) != misa:
            return False
        view = self.view()
        return view.protected_memory() == view.protected_memory(
            core.protection_grain, core.address_bits
        )

    def execute(self, code: Code, max_steps: int = _MAX_STEPS) -> None:
        """Run instructions that become part of the program."""
        codes, sizes = zip(*code)
        self._spike.execute_sequence(codes, sizes, max_steps)
        self._spike.confirm_instruction()

    def touches_program(self, instruction: str) -> bool:
        """
        Whether a memory instruction may overwrite the program: its base
        register points to memory, but not to the data that programs may use.
        The machine code after the current instruction is not there yet on
        Spike, so it would run something else than the finished program.
        """
        match = _BASE_REGISTER.search(instruction)
        if match is None:
            return False
        base = self._spike.get_xpr(self._parser.reg_name_to_index(match.group(1)))
        start, size = self._spike.get_mem_region_info()
        return base in MEMORY and not start <= base < start + size
