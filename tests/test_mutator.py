"""Mutating a single instruction must give back a well-formed instruction."""

import random

import pytest

from generator.core.generator.register_history import RegisterHistory
from generator.core.mutator.modify_instr import modify_instruction_dec, modify_instruction_inc
from generator.instr_generator import (
    generate_new_instr,
    get_instruction_type,
    normalize_operand_separators,
)
from generator.instr_generator.formats import INSTRUCTION_FORMATS

EXTENSIONS = sorted(ext for ext in INSTRUCTION_FORMATS if ext != "ILL")


def _problems(original, result, unchanged=None):
    """
    Reasons why `result` is not a well-formed mutation of `original`.

    Returning `unchanged` (the line the mutator was asked to change) is fine:
    the mutator keeps it when it cannot rebuild the instruction.
    """
    if unchanged is not None and result == unchanged:
        return None
    if not result.strip():
        return "empty"
    if result.split()[0] != original.split()[0]:
        return "mnemonic changed"
    if ", ," in result or result.rstrip().endswith(","):
        return "dangling separator"
    if "{" in result or "}" in result:
        return "unfilled placeholder"
    return None


def _new_instr(name, ext):
    histories = [RegisterHistory() for _ in range(4)]
    return generate_new_instr(name, ext, *histories)


@pytest.mark.parametrize("ext", EXTENSIONS)
def test_modify_instruction_inc(ext):
    random.seed(0)
    bad = []
    for name, fmt in INSTRUCTION_FORMATS[ext].items():
        if "LABEL" in fmt.get("variables", []):
            continue  # the mutator keeps instructions with labels as they are
        line = _new_instr(name, ext)
        result = modify_instruction_inc(line, 1.0, get_instruction_type(name))
        problem = _problems(line, result, unchanged=line)
        if problem:
            bad.append(f"{line!r} -> {result!r}: {problem}")
    assert not bad, "\n".join(bad[:20])


@pytest.mark.parametrize("ext", EXTENSIONS)
def test_modify_instruction_dec(ext):
    random.seed(0)
    bad = []
    for name, fmt in INSTRUCTION_FORMATS[ext].items():
        if "LABEL" in fmt.get("variables", []):
            continue
        replacement = _new_instr(name, ext)
        result = modify_instruction_dec("nop", replacement, 1, get_instruction_type(name))
        problem = _problems(replacement, result, unchanged="nop")
        if problem:
            bad.append(f"{replacement!r} -> {result!r}: {problem}")
    assert not bad, "\n".join(bad[:20])


def test_mutation_changes_most_instructions():
    # Keeping an instruction unchanged is allowed, so a broken format lookup
    # would no longer show up as an empty line. Catch it here instead: about
    # 10-15% stay unchanged today, mostly lines that use ra/sp/gp/tp, which
    # the mutator leaves alone on purpose.
    random.seed(0)
    total = unchanged = 0
    for ext in EXTENSIONS:
        for name, fmt in INSTRUCTION_FORMATS[ext].items():
            if not fmt.get("variables") or "LABEL" in fmt["variables"]:
                continue
            line = _new_instr(name, ext)
            total += 1
            unchanged += modify_instruction_inc(line, 1.0, get_instruction_type(name)) == line
    assert unchanged / total < 0.3, f"{unchanged} of {total} instructions were not mutated"


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("vsuxei16.v v28, (t0), v20, , ", "vsuxei16.v v28, (t0), v20"),
        ("vaadd.vv v6, v24, v21, ", "vaadd.vv v6, v24, v21"),
        ("vaadd.vv v6, v24, v21, v0.t", "vaadd.vv v6, v24, v21, v0.t"),
        ("add a0, a1, a2", "add a0, a1, a2"),
    ],
)
def test_normalize_operand_separators(raw, expected):
    assert normalize_operand_separators(raw) == expected
