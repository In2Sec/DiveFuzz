"""State that the templates set up before the generated instructions run."""

import random
import re

import pytest

from conftest import TEMPLATES
from generator.asm_template_manager import create_template_instance
from generator.asm_template_manager.riscv_asm_syntex import ArchConfig
from generator.instr_generator.memory_manager import MemoryAccessManager

CENTER = MemoryAccessManager.MEM_REGION_CENTER  # t6 = mem_region + CENTER


def _mem_region(template):
    """Content of the block at label mem_region."""
    data = bytearray()
    for line in template.footer.split("mem_region:", 1)[1].splitlines():
        directive, _, operands = line.strip().partition(" ")
        if directive == ".word":
            for word in operands.split(","):
                data += int(word, 0).to_bytes(4, "little")
        elif directive == ".zero":
            data += bytes(int(operands, 0))
        elif directive:
            break
    return bytes(data)


@pytest.mark.parametrize("name", TEMPLATES)
def test_loads_read_random_data(name):
    # Loads used to reach only the part of the region that was filled with zeros.
    random.seed(0)
    data = _mem_region(create_template_instance(ArchConfig(), name))
    assert len(data) == MemoryAccessManager.MEM_REGION_SIZE
    for op in ("lh", "lw", "ld", "flw", "fld"):
        width = MemoryAccessManager.ACCESS_WIDTH[op]
        loaded = []
        for _ in range(1000):
            start = CENTER + MemoryAccessManager.get_safe_offset_for_t6(op)
            loaded.append(data[start : start + width])
        zero = sum(not any(value) for value in loaded)
        assert zero <= 2, f"{op}: {zero} of 1000 loads read 0"
        assert len(set(loaded)) > 350, f"{op}: only {len(set(loaded))} different values"


@pytest.mark.parametrize("name", TEMPLATES)
def test_t6_points_to_the_center_of_the_region(name):
    header = create_template_instance(ArchConfig(), name).header
    assert re.search(rf"la t6, mem_region\s+li t5, {CENTER}\s+add t6, t6, t5\s", header)


def test_xiangshan_enables_fp_and_vector_in_virtual_modes():
    # VS and VU mode check FS and VS in vsstatus as well: Off means a trap for
    # every floating-point and vector instruction.
    random.seed(0)
    values = set()
    for _ in range(40):
        header = create_template_instance(ArchConfig(), "xiangshan").header
        lines = [line.split("#")[0].strip() for line in header.splitlines()]
        write = lines.index("csrw 0x200, x13")
        # A hart without H traps on the write. Its trap handler must be set up
        # by then, and it changes mepc, so mepc has to be written afterwards.
        assert lines.index("csrw 0x305, x13") < write < lines.index("csrw 0x341, x13")
        vsstatus = int(re.fullmatch(r"li x13, (0x[0-9a-f]+)", lines[write - 1]).group(1), 16)
        assert vsstatus >> 13 & 3 and vsstatus >> 9 & 3, f"FS or VS is Off in {vsstatus:#x}"
        assert vsstatus >> 32 & 3 == 2, f"UXL is not 64 bits in {vsstatus:#x}"
        values.add(vsstatus)
    assert len(values) > 4
