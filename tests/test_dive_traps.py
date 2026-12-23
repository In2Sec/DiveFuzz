"""
The trap handlers in the templates of -e, run by a small interpreter: where a
program goes on after each kind of trap, in which mode, and after how many steps.
"""

import re

import pytest

from conftest import TEMPLATES
from generator.asm_template_manager import create_template_instance
from generator.asm_template_manager.constants import MACHINE_MODE_REQUEST
from generator.asm_template_manager.riscv_asm_syntex import ArchConfig

MASK = (1 << 64) - 1
INTERRUPT = 1 << 63
PC = 0x80002100  # of an instruction of the program
RETURN_ADDRESS = 0x80002ABC  # in t5
MPP = 0x1800
CAUSE = {"m": 0x342, "s": 0x142}
EPC = {"m": 0x341, "s": 0x141}


class Handlers:
    def __init__(self, template):
        header = create_template_instance(ArchConfig(), template, dive=True).header
        lines = [line.split("#")[0].strip() for line in header.splitlines()]
        self.lines = [line for line in lines if line]
        self.labels = {line[:-1]: i for i, line in enumerate(self.lines) if line.endswith(":")}

    def run(self, mode, cause, epc=PC, a7=0):
        """Handle a trap. Returns the last instruction, the steps, the exception pc, MPP and a7."""
        # x13 and x30 are the only registers that the handlers may use
        x = {"x0": 0, "x13": 0, "x30": RETURN_ADDRESS, "a7": a7}
        csr = {CAUSE[mode]: cause, EPC[mode]: epc, "mstatus": 0}
        at, steps = self.labels[f"{mode}_trap"], 1  # the jump in the vector table
        while True:
            line = self.lines[at]
            at += 1
            if line.endswith(":"):
                continue
            steps += 1
            name, *operands = re.split(r"[ ,]+", line)
            if name in ("mret", "sret", "ecall"):
                return name, steps, csr[EPC[mode]], csr["mstatus"], x["a7"]
            if name in ("j", "beqz", "bnez", "bltz"):
                value = 0 if name == "j" else x[operands[0]]
                if {"j": True, "beqz": value == 0, "bnez": value != 0, "bltz": value >> 63}[name]:
                    at = self.labels[operands[-1]]
            elif name in ("csrw", "csrs"):
                target = int(operands[0], 0) if operands[0][0] == "0" else operands[0]
                csr[target] = x[operands[1]] | (csr[target] if name == "csrs" else 0)
            else:
                source = operands[1]
                number = int(operands[-1], 0)
                x[operands[0]] = MASK & {
                    "csrr": lambda: csr[number],
                    "li": lambda: number,
                    "addi": lambda: x[source] + number,
                    "andi": lambda: x[source] & number,
                    "srli": lambda: x[source] >> number,
                    "sltiu": lambda: x[source] < number,
                }[name]()


@pytest.fixture(scope="module", params=TEMPLATES)
def handlers(request):
    return Handlers(request.param)


BACK = {"m": "mret", "s": "sret"}
FETCH_FAULTS = (1, 12, 16, 20)  # and a double trap, which may hide one
OTHER_EXCEPTIONS = [c for c in range(24) if c not in FETCH_FAULTS]
STEPS = {**dict.fromkeys(range(2, 12), 11), **dict.fromkeys((13, 15, 21, 23), 13)}


@pytest.mark.parametrize("mode", ["m", "s"])
def test_an_exception_skips_its_instruction(handlers, mode):
    for cause in OTHER_EXCEPTIONS:
        back, steps, pc, mpp, _ = handlers.run(mode, cause)
        assert (back, pc, mpp) == (BACK[mode], PC + 4, 0), cause
        # A core should still have the instructions before the trap in flight
        assert steps <= STEPS.get(cause, 24), cause


@pytest.mark.parametrize("cause", [8, 9, 10, 11])
def test_a_request_leads_to_machine_mode_once(handlers, cause):
    back, _, pc, mpp, a7 = handlers.run("m", cause, a7=MACHINE_MODE_REQUEST)
    assert (back, pc, mpp, a7) == ("mret", PC + 4, MPP, 0)


def test_supervisor_mode_passes_a_request_on(handlers):
    back, _, pc, _, a7 = handlers.run("s", 8, a7=MACHINE_MODE_REQUEST)
    assert (back, pc, a7) == ("ecall", PC, MACHINE_MODE_REQUEST)


@pytest.mark.parametrize("mode", ["m", "s"])
@pytest.mark.parametrize("cause", [c for c in OTHER_EXCEPTIONS if not 8 <= c <= 11])
def test_only_an_ecall_is_a_request(handlers, mode, cause):
    back, _, pc, mpp, a7 = handlers.run(mode, cause, a7=MACHINE_MODE_REQUEST)
    assert (back, pc, mpp, a7) == (BACK[mode], PC + 4, 0, MACHINE_MODE_REQUEST)


@pytest.mark.parametrize("cause", FETCH_FAULTS)
def test_a_jump_to_nowhere_returns(handlers, cause):
    for mode in ("m", "s"):
        for address in (0, 0x7FFFFFFE, 0x80100000, 1 << 38, MASK - 1):
            back, _, pc, mpp, _ = handlers.run(mode, cause, epc=address)
            assert (back, pc, mpp) == (BACK[mode], RETURN_ADDRESS, 0)


@pytest.mark.parametrize("cause", FETCH_FAULTS)
def test_a_mode_that_cannot_fetch_the_program_is_left(handlers, cause):
    back, _, pc, mpp, _ = handlers.run("m", cause)
    assert (back, pc, mpp) == ("mret", PC, MPP)
    # In supervisor mode only a request gets there
    back, _, pc, _, a7 = handlers.run("s", cause)
    assert (back, pc, a7) == ("ecall", PC, MACHINE_MODE_REQUEST)


@pytest.mark.parametrize("mode", ["m", "s"])
def test_an_interrupt_goes_on_where_it_came_from(handlers, mode):
    for cause in (1, 5, 9):
        back, _, pc, mpp, _ = handlers.run(mode, INTERRUPT | cause)
        assert (back, pc, mpp) == (BACK[mode], PC, 0)
