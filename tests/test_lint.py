"""Static checks that catch errors Python only reports when the code path runs."""

import ast

import pytest

from conftest import FUZZER

checker = pytest.importorskip("pyflakes.checker")
messages = pytest.importorskip("pyflakes.messages")

# Only error classes; style warnings such as unused imports are not checked.
ERRORS = (
    messages.UndefinedName,
    messages.UndefinedLocal,
    messages.UndefinedExport,
    messages.MultiValueRepeatedKeyLiteral,
)

# fuzzer/scripts holds the old runners that run_dut.py replaced; they are not
# maintained. riscv-opcodes is a third-party submodule.
EXCLUDED = (FUZZER / "scripts", FUZZER / "generator" / "reg_analyzer" / "riscv-opcodes")


def _sources():
    for path in sorted(FUZZER.rglob("*.py")):
        if not any(path.is_relative_to(ex) for ex in EXCLUDED):
            yield path


def test_no_undefined_names_or_duplicate_keys():
    problems = []
    for path in _sources():
        tree = ast.parse(path.read_text(), filename=str(path))
        for msg in checker.Checker(tree, filename=str(path.relative_to(FUZZER))).messages:
            if isinstance(msg, ERRORS):
                problems.append(str(msg))
    assert not problems, "\n".join(problems)
