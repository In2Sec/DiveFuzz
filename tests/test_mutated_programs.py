"""A mutated program has to come to its end: loops still count down, indirect jumps still arrive."""

import random
import re

import pytest

from conftest import MARCH, TEMPLATES, needs_spike
from generator.asm_template_manager import create_template_instance
from generator.asm_template_manager.riscv_asm_syntex import ArchConfig
from generator.core.mutator import mutate_instructions
from generator.core.mutator.jump_guard import JumpGuard
from generator.core.mutator.trial_run import reaches_its_end
from generator.dive import is_state_change, mark_state_change

LOOP = ["li s11, 3", "bwd_0:", "add a0, a1, a2", "xor a3, a0, a1", "addi s11, s11, -1", "bne s11, zero, bwd_0"]
INDIRECT = ["la a0, fwd_0", "jalr t0, 0(a0)", "add a1, a2, a3", "fwd_0:"]
ENDLESS = ["again:", "add a0, a1, a2", "beq zero, zero, again"]
ARCH = ArchConfig(64, MARCH)


def _kept(lines):
    guard = JumpGuard(lines)
    return [line for index, line in enumerate(lines) if guard.keeps(index)]


def test_loop_keeps_what_decides_how_often_it_runs():
    lines = ["add s11, a0, a1", "sub a4, a5, a6", *LOOP, "or a0, a0, a1"]
    assert _kept(lines) == ["li s11, 3", "addi s11, s11, -1", "bne s11, zero, bwd_0"]
    guard = JumpGuard(lines)
    body = lines.index("add a0, a1, a2")
    for replacement in ("mul s11, a0, a1", "lw x27, 8(t6)", "csrrw s11, fflags, a0", "vsetvli s11, a0, e8, m1, ta, ma"):
        assert not guard.allows(body, replacement)
        assert guard.allows(0, replacement)  # the loop sets the register itself
        assert guard.allows(len(lines) - 1, replacement)
    for replacement in ("mul a0, s11, a1", "sw s11, 8(t6)", "fadd.d fs11, fs0, fs1", "nop", ".4byte 0x0000000b"):
        assert guard.allows(body, replacement)


def test_loop_with_a_bound_from_other_instructions():
    # Everything the counter and the bound depend on belongs to the loop
    lines = ["li a0, 2", "li s0, 5", "slli s1, a0, 1", "loop:", "add t1, t1, t2", "add s0, s0, a0",
             "xori t3, t1, 1", "bltu s0, s1, loop"]  # fmt: skip
    assert _kept(lines) == [lines[0], lines[1], lines[2], lines[5], lines[7]]
    guard = JumpGuard(lines)
    assert not guard.allows(6, "li a0, 0")
    assert not guard.allows(4, "li s1, 0")
    assert guard.allows(4, "li t3, 0")


@pytest.mark.parametrize("address", [["la a0, fwd_0"], ["auipc a0, 0", "addi a0, a0, 28"]])
@pytest.mark.parametrize("jump", ["jalr t0, 0(a0)", "jalr zero, a0, 0", "c.jr a0", "c.jalr a0"])
def test_indirect_jump_keeps_its_address(address, jump):
    lines = ["add a0, a1, a2", *address, "sub a4, a5, a6", jump, "add a1, a2, a3", "fwd_0:", "xor a0, a0, a1"]
    assert _kept(lines) == [*address, jump]
    guard = JumpGuard(lines)
    between = lines.index("sub a4, a5, a6")
    assert not guard.allows(between, "xor a0, a1, a2")
    assert guard.allows(between, "xor a1, a0, a2")
    assert guard.allows(lines.index("add a1, a2, a3"), "xor a0, a1, a2")


def test_forward_branches_and_labels_are_free():
    lines = ["beq a0, a1, fwd_0", "add a0, a1, a2", "fwd_0:", "jal t0, fwd_1", "la a4, fwd_0", "fwd_1:", "", "# text"]
    assert _kept(lines) == []


def _seed(repetitions):
    lines = []
    for n in range(repetitions):
        for sequence in (LOOP, INDIRECT):
            lines += [re.sub(r"wd_0\b", f"wd_{n}", line) for line in sequence]
            lines += [random.choice(("sub a4, a5, a6", "andi a5, a4, 3", "addi a2, a2, 1", "sltu a3, a2, a1"))]
    return lines


def _mutate(tmp_path, lines, template="rocket", dive=False, **options):
    program = create_template_instance(ARCH, template, dive=dive).get_complete_template("\n".join(lines) + "\n")
    seed = tmp_path / "seed.S"
    seed.write_text(program)
    arguments = dict(enable_ext=False, exclude_extensions=[], eliminate_enable=False, arch=ARCH)
    mutate_instructions.process_content(
        str(seed), "\n".join(lines), tmp_path, tmp_path, template_type=template, **{**arguments, **options}
    )
    return program, (tmp_path / "seed_mutated.S").read_text()


def _main_function(program):
    lines = [line.strip() for line in program.splitlines()]
    return lines[lines.index("main:") + 1 : lines.index("write_tohost:")]


def test_mutator_respects_the_guard(tmp_path):
    random.seed(0)
    lines = _seed(40)
    result = _main_function(_mutate(tmp_path, lines)[1])
    for n in range(40):
        start, end = result.index(f"bwd_{n}:"), result.index(f"bne s11, zero, bwd_{n}")
        assert result[start - 1] == "li s11, 3" and result[end - 1] == "addi s11, s11, -1"
        assert not any(re.match(r"\S+ s11,", line) for line in result[start + 1 : end - 1])
        assert result[result.index(f"la a0, fwd_{n}") + 1] == "jalr t0, 0(a0)"
    free = [line for line in result if line in ("add a0, a1, a2", "xor a3, a0, a1", "add a1, a2, a3")]
    assert len(free) < 60  # of 120: the other instructions are still mutated


def test_state_changes_and_their_page_tables_are_left_alone(tmp_path):
    # Such a sequence only works as a whole, and it was tried with the page tables of the seed
    random.seed(0)
    sequence = ["lui t5, 2", "csrrs zero, mstatus, t5", "auipc t5, 0", "addi t5, t5, 16", "csrrw zero, mepc, t5", "mret"]
    lines = []
    for _ in range(30):
        lines += _seed(1)[-3:] + mark_state_change(sequence)
    program, result = _mutate(tmp_path, lines, dive=True)
    changes = [line for line in _main_function(result) if is_state_change(line)]
    assert changes == mark_state_change(sequence) * 30
    assert _main_function(result) != _main_function(program)
    assert result.partition("main:")[0] == program.partition("main:")[0]
    assert result.partition("write_tohost:")[2] == program.partition("write_tohost:")[2]


def test_seed_stays_if_no_mutation_ends(tmp_path, monkeypatch):
    trials = []
    monkeypatch.setattr(mutate_instructions, "reaches_its_end", lambda *arguments: trials.append(arguments))
    random.seed(0)
    program, result = _mutate(tmp_path, _seed(10))
    assert result == program
    assert len({program for program, *_ in trials}) == mutate_instructions.MAX_TRIAL_RUNS


@needs_spike
@pytest.mark.parametrize("template", TEMPLATES)
def test_trial_run_finds_endless_programs(template):
    def ends(lines):
        program = create_template_instance(ARCH, template).get_complete_template("\n".join(lines) + "\n")
        return reaches_its_end(program, MARCH, MARCH)

    assert ends(LOOP + INDIRECT + ["ecall", "ebreak"])
    assert not ends(LOOP + ENDLESS)
    assert not ends(["li a0, 0x100", *INDIRECT[1:]])  # nothing can be fetched there
    assert ends(["this does not assemble"])


@needs_spike
def test_trial_run_finds_programs_without_a_way_on():
    # The timer interrupt stays pending, so the handler skips the rest, the last instruction too
    interrupts = ["li a0, 0x80", "csrw mie, a0", "csrsi mstatus, 8", *LOOP]
    ends = {}
    while len(ends) < 2:
        template = create_template_instance(ARCH, "nutshell")
        for lines in (interrupts, interrupts[:2] + LOOP):
            program = template.get_complete_template("\n".join(lines) + "\n")
            mode = re.search(r"MPP=(\d)", program)[1]
            ends.setdefault(mode == "3", []).append(reaches_its_end(program, MARCH, MARCH))
    assert ends[True][:2] == [False, True]
    assert ends[False][:2] == [True, True]  # writing mie is an exception in S and U mode
