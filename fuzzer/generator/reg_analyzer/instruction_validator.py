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
Instruction Validator (v5.0 - Precision Filter Integration)

All-in-one instruction validation with:
- Instruction encoding (HybridEncoder)
- Instruction parsing (InstructionParser)
- XOR uniqueness checking (XORCache - fast Bloom filter)
- Legacy bug filtering (bug_filter) - backward compatible
- Precision filtering (FilterRegistry) - two-phase runtime state inspection
- Spike execution (SpikeSession)
- Debug logging (SpikeDebugLogger)

Two-Phase Filtering:
    Pre-execution (Level 1): φ(s_pre, opcode, operand)
        - Checked before instruction execution
        - Uses source register values, opcode, operands
        - No checkpoint needed for rejection

    Post-execution (Level 2 & 3): φ(s_pre, s_post) or φ(s_pre, opcode, operand, s_post)
        - Checked after instruction execution
        - Uses state transitions, side effects, trap info
        - Checkpoint rollback on rejection

Usage:
    # Legacy mode (backward compatible)
    validator = InstructionValidator(
        spike_session=session,
        xor_cache=xor_cache,
        architecture='xs'
    )

    # Precision mode (recommended)
    from bug_filter import FilterRegistry, register_architecture_filters

    registry = FilterRegistry()
    registry.set_architecture('xs')
    register_architecture_filters('xs', registry)

    validator = InstructionValidator(
        spike_session=session,
        xor_cache=xor_cache,
        architecture='xs',
        precision_registry=registry
    )

    is_valid, actual_bytes = validator.validate_instruction("add x1, x2, x3")
"""

from typing import Optional, Sequence, Tuple, List, TYPE_CHECKING

if TYPE_CHECKING:
    from ..bug_filter.registry import FilterRegistry
    from ..bug_filter.context import FilterContext

try:
    from .hybrid_encoder import HybridEncoder
    from .instruction_parser import InstructionParser
    from .spike_session import SpikeSession
    from .xor_cache import XORCache, operand_key
    from .spike_debug_logger import SpikeDebugLogger
    from .stateful_xor_cache import StatefulXORCache, InstructionContext
    from ..bug_filter import bug_filter
    from ..bug_filter.context import (
        FilterContext,
        PreExecutionState,
        PostExecutionState,
    )
    from ..bug_filter.registry import FilterRegistry
except ImportError:
    import sys
    from pathlib import Path

    sys.path.append(str(Path(__file__).parent))
    sys.path.append(str(Path(__file__).parent.parent))
    from hybrid_encoder import HybridEncoder
    from instruction_parser import InstructionParser
    from spike_session import SpikeSession
    from xor_cache import XORCache, operand_key
    from spike_debug_logger import SpikeDebugLogger
    from stateful_xor_cache import StatefulXORCache, InstructionContext
    from bug_filter import bug_filter
    from bug_filter.context import FilterContext, PreExecutionState, PostExecutionState
    from bug_filter.registry import FilterRegistry

FPR_OFFSET = 32


class InstructionValidator:
    """
    Instruction validator with precision filtering (v5.0).

    Integrates:
    - Uniqueness check of the instruction's inputs via XORCache
    - Legacy bug filtering via bug_filter (backward compatible)
    - Precision filtering via FilterRegistry (two-phase)
    - Spike execution with checkpoint protection

    Usage:
        validator = InstructionValidator(
            spike_session=session,
            xor_cache=xor_cache,
            architecture='xs',
            precision_registry=registry
        )

        is_valid, actual_bytes = validator.validate_instruction("add x1, x2, x3")
    """

    _debug_file = None
    _debug_enabled = False
    _debug_logger: Optional[SpikeDebugLogger] = None
    _debug_logger_enabled = False
    _instr_counter = 0

    def __init__(
        self,
        spike_session: SpikeSession,
        xor_cache: Optional[XORCache] = None,
        architecture: str = "",
        encoder: Optional[HybridEncoder] = None,
        precision_registry: Optional["FilterRegistry"] = None,
        use_stateful_cache: bool = True,
        bug_filter_enable: bool = True,
    ):
        """
        Initialize validator.

        Args:
            spike_session: Initialized SpikeSession instance
            xor_cache: XORCache for uniqueness checking (None = no checking)
            architecture: Architecture for bug filter ('xs', 'nts', 'cva6', 'boom', 'rocket')
            encoder: HybridEncoder instance (creates default if None)
            precision_registry: FilterRegistry for precision filtering (None = legacy mode)
            use_stateful_cache: Enable context-aware XOR deduplication when available
            bug_filter_enable: Enable known-bug filtering (legacy bug_filter)
        """
        self.spike_session = spike_session
        self.xor_cache = xor_cache
        self.encoder = encoder or HybridEncoder(quiet=True)
        self.parser = InstructionParser()
        self.architecture = architecture
        self.precision_registry = precision_registry
        self.use_stateful_cache = use_stateful_cache
        self.bug_filter_enable = bug_filter_enable

        if architecture:
            bug_filter.set_architecture(architecture)

    def _read_register(self, reg_idx: int) -> int:
        """Read register value by index (0-31: XPR, 32-63: FPR)."""
        if reg_idx < 32:
            return self.spike_session.get_xpr(reg_idx)
        return self.spike_session.get_fpr(reg_idx - FPR_OFFSET)

    def _read_state_operand(self, instruction_seq: List[Tuple[int, int]]) -> List[int]:
        """
        Read the operand an instruction takes from outside the register files:
        the content of the CSR it accesses or of the memory it loads.

        Returns:
            List with that value, empty for all other instructions
        """
        if len(instruction_seq) != 1:
            return []
        code = instruction_seq[0][0]
        major, funct3 = code & 0x7F, (code >> 12) & 0x7

        if major == 0x73 and funct3 & 0x3:  # csrrw, csrrs, csrrc and the immediate forms
            return [self.spike_session.get_csr(code >> 20)]

        if major in (0x03, 0x07, 0x2F):  # load, floating-point load, LR/SC/AMO
            offset = 0
            if major != 0x2F:
                offset = (code >> 20) - ((code >> 31) << 12)  # sign-extended imm[11:0]
            address = self.spike_session.get_xpr((code >> 15) & 0x1F) + offset
            data = self.spike_session.read_memory(
                address & 0xFFFFFFFFFFFFFFFF, 1 << (funct3 & 0x3)
            )
            return [int.from_bytes(data, "little")]

        return []

    def _check_xor_unique(self, opcode: str, xor_value: int) -> bool:
        """
        Check that these inputs are new for this opcode, and remember them.

        Args:
            opcode: Instruction opcode
            xor_value: Key of the instruction's inputs (operand_key)
        """
        if self.xor_cache is None:
            return True

        if (
            self.use_stateful_cache
            and isinstance(self.xor_cache, StatefulXORCache)
            and self.spike_session is not None
        ):
            return self.xor_cache.check_and_add_stateful(
                opcode, xor_value, self.spike_session
            )
        return self.xor_cache.check_and_add(opcode, xor_value)

    def _check_bug_legacy(self, opcode: str, source_values: List[int]) -> Optional[str]:
        """Check if instruction triggers a known bug (legacy filter)."""
        return bug_filter.filter_known_bug(opcode, source_values)

    def _check_filters_before(
        self, instruction: str, opcode: str, source_values: List[int], s_pre: PreExecutionState
    ) -> Optional[str]:
        """Check the filters that need not know what the instruction does."""
        if self.bug_filter_enable:
            bug_name = self._check_bug_legacy(opcode, source_values)
            if bug_name:
                return bug_name
        if self.precision_registry:
            operands = [op.strip().rstrip(",") for op in instruction.split()[1:]]
            ctx = self._build_filter_context(instruction, opcode, operands, s_pre)
            return self.precision_registry.check_pre_execution(ctx)
        return None

    def passes_filters(self, instructions: Sequence[str]) -> bool:
        """
        Whether the bug filters accept a sequence of instructions that only
        makes sense as a whole. It is taken back again.
        """
        if not self.bug_filter_enable and not self.precision_registry:
            return True
        code: List[Tuple[int, int]] = []
        for instruction in instructions:
            opcode, sources, _, immediate = self.parser.parse_instruction_full(instruction)
            try:
                if code:  # bring Spike to the state in front of the instruction
                    self.spike_session.execute_sequence(*zip(*code), max_steps=1000)
                source_values = [self._read_register(r) for r in sources]
                if immediate is not None:
                    source_values.append(immediate)
                if self._check_filters_before(
                    instruction, opcode, source_values, self._build_pre_execution_state()
                ):
                    return False
            except RuntimeError:
                return False
            finally:
                if code:
                    self.spike_session.restore_checkpoint_and_reset()
            # wfi changes nothing, but Spike would still be waiting after the rollback
            if opcode != "wfi":
                code += self.encoder.encode_sequence(instruction)
        return True

    def _build_pre_execution_state(self) -> PreExecutionState:
        """
        Return a lazy pre-execution state proxy.

        No Spike queries are made here; fields are fetched on first access
        by the filter that actually needs them.
        """
        return PreExecutionState(self.spike_session)

    def _build_post_execution_state(self) -> PostExecutionState:
        """
        Return a lazy post-execution state proxy.

        No Spike queries are made here; fields are fetched on first access
        by the filter that actually needs them.
        """
        return PostExecutionState(self.spike_session)

    def _build_filter_context(
        self,
        instruction: str,
        opcode: str,
        operands: List[str],
        s_pre: PreExecutionState,
        s_post: Optional[PostExecutionState] = None,
    ) -> FilterContext:
        """Build FilterContext for precision filters."""
        return FilterContext(
            spike_session=self.spike_session,
            opcode=opcode,
            operands=operands,
            machine_code=0,
            instruction_size=4,
            assembly=instruction,
            s_pre=s_pre,
            s_post=s_post,
        )

    def validate_instruction(
        self, instruction: str, allow_duplicate: bool = False
    ) -> Tuple[bool, int]:
        """
        Validate and execute instruction.

        Pipeline:
        1. Encode instruction to machine code
        2. Parse to extract registers
        3. Read source values
        4. Check that the inputs are new for this opcode
        5. Check legacy bug filter
        6. Check pre-execution precision filters
        7. Set checkpoint
        8. Execute instruction
        9. Check post-execution precision filters
        10. Log and confirm

        Args:
            instruction: Assembly instruction string
            allow_duplicate: Accept inputs that were seen before; the bug
                filters still apply

        Returns:
            Tuple of (is_valid, actual_bytes)
        """
        instruction_seq = self.encoder.encode_sequence(instruction)
        if not instruction_seq:
            return False, 0

        opcode, source_regs, dest_regs, immediate = self.parser.parse_instruction_full(
            instruction
        )
        actual_bytes = sum(size for _, size in instruction_seq)

        source_values = [self._read_register(r) for r in source_regs]
        xor_value = operand_key(
            self.parser.literal_operands(instruction),
            source_values + self._read_state_operand(instruction_seq),
        )
        if immediate is not None:
            source_values.append(immediate)

        if not self._check_xor_unique(opcode, xor_value) and not allow_duplicate:
            return False, 0

        s_pre = self._build_pre_execution_state()
        if self._check_filters_before(instruction, opcode, source_values, s_pre):
            return False, 0

        try:
            if not self.spike_session.checkpoint_set:
                self.spike_session.set_checkpoint()

            if self._debug_logger_enabled and self._debug_logger:
                self._debug_logger.capture_pre_state(self.spike_session)

            machine_codes = [mc for mc, _ in instruction_seq]
            sizes = [sz for _, sz in instruction_seq]
            self.spike_session.execute_sequence(machine_codes, sizes)

            if self.precision_registry:
                s_post = self._build_post_execution_state()
                operands = (
                    [op.strip().rstrip(",") for op in instruction.split()[1:]]
                    if len(instruction.split()) > 1
                    else []
                )
                ctx = self._build_filter_context(
                    instruction, opcode, operands, s_pre, s_post
                )

                post_reason = self.precision_registry.check_post_execution(ctx)
                if post_reason:
                    self.spike_session.restore_checkpoint_and_reset()
                    return False, 0

            self._log_instruction(
                instruction,
                instruction_seq,
                opcode,
                source_regs,
                source_values,
                dest_regs,
                xor_value,
                immediate,
            )

            self.spike_session.confirm_instruction()
            return True, actual_bytes

        except Exception as e:
            self._log_exception(instruction, e)
            try:
                self.spike_session.restore_checkpoint_and_reset()
            except:
                pass
            return False, 0

    def _log_instruction(
        self,
        instruction: str,
        instruction_seq: List[Tuple[int, int]],
        opcode: str,
        source_regs: List[int],
        source_values: List[int],
        dest_regs: List[int],
        xor_value: int,
        immediate: Optional[int],
    ):
        """Log accepted instruction."""
        was_trapped = self.spike_session.was_last_execution_trapped()
        trap_handler_steps = self.spike_session.get_last_trap_handler_steps()

        if self._debug_logger_enabled and self._debug_logger:
            dest_values = (
                [self._read_register(r) for r in dest_regs] if dest_regs else []
            )

            self._debug_logger.log_instruction(
                spike_session=self.spike_session,
                instruction=instruction,
                machine_codes=instruction_seq,
                is_accepted=True,
                source_regs=source_regs,
                source_values=source_values,
                dest_regs=dest_regs,
                dest_values=dest_values,
                xor_value=xor_value,
                reject_reason=None,
                was_trapped=was_trapped,
                trap_handler_steps=trap_handler_steps,
            )

        if self._debug_enabled and self._debug_file:
            pc = self.spike_session.get_current_pc()
            f = self._debug_file
            trap_info = f" [TRAPPED: {trap_handler_steps} steps]" if was_trapped else ""
            f.write(f"[ACCEPTED]{trap_info} {instruction}\n")
            if len(instruction_seq) > 1:
                f.write(f"  Expanded: {len(instruction_seq)} instrs\n")
                for i, (mc, sz) in enumerate(instruction_seq):
                    f.write(f"    [{i}] 0x{mc:08x} (size={sz})\n")
            else:
                mc, _ = instruction_seq[0]
                f.write(f"  Code: 0x{mc:08x}, PC: 0x{pc:x}\n")
            f.write(f"  Src: {source_regs} -> {[hex(v) for v in source_values]}\n")
            if immediate is not None:
                f.write(f"  Imm: {immediate} (0x{immediate & 0xFFFFFFFFFFFFFFFF:x})\n")
            f.write("\n")
            f.flush()
            InstructionValidator._instr_counter += 1

    def _log_exception(self, instruction: str, e: Exception):
        """Log exception."""
        if self._debug_logger_enabled and self._debug_logger:
            self._debug_logger.log_exception(instruction, e)
        if self._debug_enabled and self._debug_file:
            self._debug_file.write(f"[EXCEPTION] {instruction}\n  Error: {e}\n\n")
            self._debug_file.flush()

    @classmethod
    def enable_detailed_debug(
        cls,
        filepath: str,
        mode: str = "FULL",
        log_csr: bool = True,
        log_fpr: bool = True,
        accepted_only: bool = True,
    ):
        """Enable detailed debug logging."""
        cls._debug_logger = SpikeDebugLogger(
            filepath=filepath,
            mode=mode,
            log_csr=log_csr,
            log_fpr=log_fpr,
            accepted_only=accepted_only,
        )
        cls._debug_logger_enabled = True

    @classmethod
    def disable_detailed_debug(cls):
        """Disable detailed debug logging."""
        if cls._debug_logger:
            cls._debug_logger.close()
            cls._debug_logger = None
        cls._debug_logger_enabled = False

    @classmethod
    def enable_debug_output(cls, filepath: str, accepted_only: bool = False):
        """Enable legacy debug output."""
        cls._debug_file = open(filepath, "w")
        cls._debug_enabled = True
        cls._instr_counter = 0
        cls._debug_file.write("# SPIKE DEBUG OUTPUT\n")
        cls._debug_file.write("#" + "=" * 60 + "\n\n")

    @classmethod
    def disable_debug_output(cls):
        """Disable legacy debug output."""
        if cls._debug_file:
            cls._debug_file.close()
            cls._debug_file = None
        cls._debug_enabled = False
