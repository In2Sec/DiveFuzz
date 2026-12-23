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
How -e chooses the instructions of a program.

Without -e the extension weights alone decide. With -e every instruction is
chosen on the result of trial runs on Spike:

- Rare behavior: several candidates are tried for every place in the program,
  and the one whose behavior was generated least often so far is kept (see
  behavior.py). The duplicate check of InstructionValidator still applies.
- Memory relations: part of the loads and stores is aimed at the bytes of
  recent stores and across lines (see memory_relations.py).
- Machine state: sequences in between change the privilege level, the trap
  delegation and other CSRs, and take interrupts (see machine_state.py). They
  also change address translation and memory protection, and access pages that
  are affected by it (see memory_protection.py).
"""

import random
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from ..asm_template_manager import TemplateInstance
from ..instr_generator import INSTRUCTION_FORMATS, generate_new_instr, special_instr
from ..reg_analyzer.hybrid_encoder import CompiledSequence
from .behavior import DIRTY, Execution, MachineView, ProgramHistory, behaviors_of
from .behavior_counts import Behavior, BehaviorCounts
from .cores import core_of
from .machine_state import StateChanges
from .memory_map import MemoryMap
from .memory_protection import MemoryProtection
from .memory_relations import aim, loads_of
from .state_change import StateChange
from .trials import HANDLER_REGISTERS, Trials, has_guarded_csr

_T6 = 31
_ILLEGAL_INSTRUCTION = 2  # as the cause of a trap
_MAX_STEPS = 10_000  # for jump sequences, whose loops run several times
_JUMPS = ("JUMP", "BRANCH")
_NOT_TRIED = ("RV_V", "ILL")  # extensions whose instructions are taken as they come

Rarity = Tuple[int, float]


@dataclass(frozen=True)
class _Place:
    """What all candidates for one place in the program have in common."""

    view: MachineView
    memory: MemoryMap
    registers: Tuple[List[str], ...]  # the register histories so far


@dataclass(frozen=True)
class _Candidate:
    execution: Execution
    behaviors: Tuple[Behavior, ...]
    rarity: Rarity
    repeatable: bool  # it has no operands to vary
    registers: Tuple[List[str], ...]  # the register histories with this instruction


class DiveSession:
    """Chooses the instructions of one program and keeps Spike in step with it."""

    CANDIDATES = 16
    # Loads that are tried in addition while a store is likely to be in flight
    LOADS_AFTER_STORE, IN_FLIGHT = 2, 3
    # Share of the instructions that stay the ones the extension weights chose,
    # so that only their operands compete
    KEEP_INSTRUCTION = 0.125
    # Share of the places in a program where the machine state changes
    STATE_CHANGES = 0.07
    STATE_CANDIDATES = 8

    CLOSING_BYTES = 4 * len(StateChanges.closing())

    def __init__(
        self,
        validator,
        counts: BehaviorCounts,
        histories: Sequence,
        weights: Dict[str, float],
        template: TemplateInstance,
    ):
        """
        Args:
            validator: InstructionValidator of this program
            counts: Behaviors generated so far, shared by all workers
            histories: RegisterHistory of rd, rs, frd and frs
            weights: Extension -> weight, for all extensions of the profile
            template: Template of the program
        """
        self._validator = validator
        self._counts = counts
        self._histories = histories
        self._spike = validator.spike_session
        core = core_of(template.template_type.value)
        self._trials = Trials(validator, core)
        self._loads = loads_of(list(weights))
        registry = validator.precision_registry
        self._misaligned = not (registry and registry.get_filter("M-1_misaligned_access"))
        self._tables = template.page_tables
        self._protection = MemoryProtection(self._tables, core, misaligned=self._misaligned)
        self._changes = StateChanges(core, self._protection)
        self.history = ProgramHistory()
        self._asked_at = -1  # length of the program at the last change_state()
        self._fenced = self._trials.view().protected_memory()  # at the last fence

        self._instructions = {ext: _plain_instructions(ext) for ext in weights}
        self._extensions = [ext for ext in weights if self._instructions[ext]]
        self._weights = [weights[ext] for ext in self._extensions]

    # ------------------------------------------------------------------
    # Instructions
    # ------------------------------------------------------------------

    def next_instruction(self, name: str, extension: str) -> Optional[Tuple[str, int]]:
        """
        Choose the next instruction of the program and run it.

        Args:
            name, extension: The instruction that the extension weights chose

        Returns:
            The instruction and its size in bytes, or None if no candidate
            passes the bug filters
        """
        if extension in _NOT_TRIED:
            instruction = generate_new_instr(name, extension, *self._histories)
            size = self.follow(instruction)
            return (instruction, size) if size else None

        view = self._trials.view()
        place = _Place(
            view=view,
            memory=MemoryMap(self._tables, view),
            registers=tuple(history.get_history() for history in self._histories),
        )
        keep = random.random() < self.KEEP_INSTRUCTION
        candidates = [self._try(name, extension, place)]
        for _ in range(self.CANDIDATES - 1):
            if not keep:
                name, extension = self._draw()
            candidates.append(self._try(name, extension, place))
        if self.history.length - self.history.last_store <= self.IN_FLIGHT and self._loads:
            for _ in range(self.LOADS_AFTER_STORE):
                candidates.append(self._try(*random.choice(self._loads), place, near_store=True))

        ranked = sorted((c for c in candidates if c is not None), key=lambda c: c.rarity)
        for repeat in (False, True):
            for candidate in ranked:
                # Known inputs are no repetition in a situation that is new
                new = candidate.repeatable or candidate.rarity[0] == 0
                size = self._accept(candidate, allow_duplicate=repeat or new)
                if size:
                    return candidate.execution.instruction, size
        self._use_registers(place.registers)
        return None

    def _draw(self) -> Tuple[str, str]:
        extension = random.choices(self._extensions, self._weights)[0]
        return random.choice(self._instructions[extension]), extension

    def _use_registers(self, registers: Sequence[List[str]]) -> None:
        for history, used in zip(self._histories, registers):
            history.history = list(used)

    def _try(
        self, name: str, extension: str, place: _Place, near_store: bool = False
    ) -> Optional[_Candidate]:
        self._use_registers(place.registers)
        instruction = generate_new_instr(name, extension, *self._histories)
        instruction = aim(
            instruction, self._spike.get_xpr(_T6), self.history, self._misaligned, near_store
        )
        execution = self._trials.run(instruction, place.view)
        if execution is None:
            return None
        if execution.after_trap and not HANDLER_REGISTERS.isdisjoint(execution.sources):
            return None  # the checks would see other inputs than the ones it runs with
        behaviors = tuple(behaviors_of(execution, self.history, place.memory))
        return _Candidate(
            execution=execution,
            behaviors=behaviors,
            rarity=self._rarity(behaviors),
            repeatable="{" not in INSTRUCTION_FORMATS[extension][name]["format"],
            registers=tuple(history.get_history() for history in self._histories),
        )

    def _rarity(self, behaviors: Sequence[Behavior]) -> Rarity:
        """Smaller is rarer: the rarest behavior counts, then all of them together."""
        counts = [self._counts.count(behavior) for behavior in behaviors]
        return min(counts), -sum(1 / (1 + count) for count in counts)

    def _accept(self, candidate: _Candidate, allow_duplicate: bool) -> int:
        """Run a candidate for good. Returns its size, or 0 if it was rejected."""
        execution = candidate.execution
        instruction = execution.instruction
        if execution.after_trap and not self._validator.passes_filters(("nop", instruction)):
            return 0  # with a nop to take the trap, the filters see the state after it
        if execution.opcode.startswith("csrr") and not execution.skipped:
            if not self._trials.survives([instruction]):
                return 0
        valid, size = self._validator.validate_instruction(
            instruction, allow_duplicate=allow_duplicate
        )
        if not valid:
            return 0
        self._counts.add(candidate.behaviors)
        self.history.record(execution)
        self._use_registers(candidate.registers)
        return size

    def follow(self, instruction: str) -> int:
        """
        Run an instruction that is not chosen by trials: a vector instruction,
        or the machine code of an illegal one.

        Returns:
            Its size in bytes, or 0 if the program must not contain it
        """
        if self._trials.touches_program(instruction) or not self._trials.survives([instruction]):
            return 0
        if instruction.startswith("vl") and not self._leaves_a_known_status(instruction):
            return 0
        valid, size = self._validator.validate_instruction(instruction, allow_duplicate=True)
        if not valid:
            return 0
        self.history.pass_over("vector", trapped=self._spike.was_last_execution_trapped())
        return size

    def _leaves_a_known_status(self, load: str) -> bool:
        """
        Whether it is clear what a vector load does to VS. After one that traps, it
        is up to the core if VS is dirty, because it may have loaded some elements.
        """
        view = self._trials.view()
        if view.vs in (0, DIRTY):
            return True
        execution = self._trials.run(load, view)
        return execution is not None and execution.cause in (None, _ILLEGAL_INSTRUCTION)

    def follow_jump(self, sequence: Optional[CompiledSequence], room: int) -> bool:
        """
        Run a jump with the instructions it jumps over, or a loop.

        Args:
            sequence: The encoded instructions, None if that failed
            room: Bytes left in the program

        Returns:
            Whether the program may contain the sequence
        """
        if sequence is None or sum(sequence.sizes) > room or has_guarded_csr(sequence.asm_list):
            return False
        code = list(zip(sequence.codes, sequence.sizes))
        if not self._trials.survives_code(code, _MAX_STEPS):
            return False
        self._trials.execute(code, _MAX_STEPS)
        self.history.pass_over("jump", len(code))
        return True

    # ------------------------------------------------------------------
    # Machine state
    # ------------------------------------------------------------------

    def change_state(self, room: int) -> Tuple[str, ...]:
        """
        Now and then, change the machine state. A random instruction that changed
        PMP gets its fences here, too.

        Args:
            room: Bytes left in the program

        Returns:
            The instructions that were run, usually none
        """
        view = self._trials.view()
        if view.protected_memory() != self._fenced:  # by a random CSR instruction
            fences = StateChange(tuple(self._protection.fences()), ())
            if self._possible(fences, room):
                return self._change(fences)
        asked_before, self._asked_at = self._asked_at == self.history.length, self.history.length
        if asked_before or random.random() >= self.STATE_CHANGES:
            return ()
        changes: List[StateChange] = []
        while not changes:  # some kinds of changes make no sense in some states
            changes = self._changes.propose(view, self.STATE_CANDIDATES)
        changes.sort(key=lambda change: self._rarity(change.behaviors))
        for change in changes:
            if self._possible(change, room):
                return self._change(change)
        return ()

    def _possible(self, change: StateChange, room: int) -> bool:
        if 4 * len(change.instructions) > room:
            return False
        if not change.undoable:
            return True
        return self._trials.survives(change.instructions) and self._validator.passes_filters(
            change.instructions
        )

    def _change(self, change: StateChange) -> Tuple[str, ...]:
        self._trials.execute(self._trials.encode(change.instructions))
        self._counts.add(change.behaviors)
        self.history.pass_over("state", len(change.instructions))
        self._fenced = self._trials.view().protected_memory()
        return change.instructions

    def finish(self) -> Tuple[str, ...]:
        """Bring the program back to the state that the end of the template needs."""
        closing = self._changes.closing()
        self._trials.execute(self._trials.encode(closing))
        return closing


def _plain_instructions(extension: str) -> List[str]:
    """
    The instructions of an extension that can be tried one by one. Compressed
    instructions are not generated at all, see generate_instructions.
    """
    if extension in _NOT_TRIED:
        return []
    return [
        name
        for name, form in INSTRUCTION_FORMATS.get(extension, {}).items()
        if not name.startswith("c.")
        and name not in special_instr
        and "LABEL" not in form.get("variables", [])
        and form.get("category") not in _JUMPS
    ]
