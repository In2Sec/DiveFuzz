"""The page tables in the data of an -e seed, and the trap handlers in front of its program."""

import random
import re
import struct
import subprocess

import pytest

from conftest import FUZZER, MARCH, TEMPLATES
from generator.asm_template_manager import create_template_instance
from generator.asm_template_manager.page_tables import (
    DATA_PAGES,
    PAGE_NUMBER,
    RETURN_PAGES,
    SECOND_STAGE_ROOT,
    SV39,
    SV48,
    TABLE_PAGES,
    UNCACHED_PAGE,
    PageTables,
    atp,
    first_stage_roots,
)
from generator.asm_template_manager.riscv_asm_syntex import ArchConfig
from generator.dive.cores import core_of
from generator.dive.memory_map import MemoryMap
from generator.dive.memory_protection import MemoryProtection
from test_dive_choice import view
from test_dive_state import run

PROGRAM = 0x80000000
CONSTANT = RETURN_PAGES + tuple(TABLE_PAGES)
V, R, W, X, U = 1, 2, 4, 8, 16
MEMORY_TYPE = 3 << 61


def link(tools, source, tmp_path):
    """The memory image of a seed from 0x80000000 on, and the addresses of its labels."""
    obj, elf, image = (tmp_path / name for name in ("seed.o", "seed.elf", "seed.bin"))
    assembler, objcopy = map(str, tools)
    linker, nm = (assembler[: -len("as")] + name for name in ("ld", "nm"))
    script = FUZZER / "generator" / "reg_analyzer" / "linker" / "link.ld"
    subprocess.run([assembler, f"-march={MARCH}", str(source), "-o", str(obj)], check=True)
    link_command = [linker, "-T", str(script), str(obj), "-o", str(elf)]
    subprocess.run(link_command, check=True, capture_output=True)
    subprocess.run([objcopy, "-O", "binary", str(elf), str(image)], check=True)
    symbols = subprocess.run([nm, str(elf)], check=True, capture_output=True, text=True).stdout
    lines = map(str.split, symbols.splitlines())
    return image.read_bytes(), {name: int(value, 16) for value, _, name in lines}


def walk(memory, root, mode, address):
    """What a hart finds for an address: the entry of the last level it gets to, and that level."""
    page = root
    for level in range({SV39: 2, SV48: 3}[mode], -1, -1):
        start = (page << 12) - PROGRAM + (address >> (12 + 9 * level) & 511) * 8
        entry = struct.unpack_from("<Q", memory, start)[0]
        if not entry & V or entry & (R | W | X):
            return entry, level
        page = entry >> 10 & PAGE_NUMBER
    return 0, 0


@pytest.mark.parametrize("name", TEMPLATES)
def test_the_program_runs_with_and_without_page_tables(name, tools, tmp_path):
    random.seed(0)
    template = create_template_instance(ArchConfig(), name, dive=True)
    source = tmp_path / "seed.S"
    source.write_text(template.get_complete_template("  nop\n" * 300))
    memory, symbols = link(tools, source, tmp_path)

    # User mode executes the program, but not the trap handlers on the pages before
    assert symbols["main"] % 4096 == 0
    assert max(symbols["m_trap"], symbols["s_interrupt"]) < symbols["main"]
    # Vectored interrupts enter at a multiple of 4 behind the start of a table
    assert symbols["other_exp"] % 256 == symbols["other_exp_s"] % 256 == 0
    for user in (False, True):
        for root in first_stage_roots(user):
            for mode in (SV39, SV48):
                for address in range(PROGRAM, symbols["main"] + 8192, 4096):
                    entry, level = walk(memory, root, mode, address)
                    page = (entry >> 10) + (address >> 12) % (1 << 9 * level)
                    assert page == address >> 12
                    assert entry & (V | R | W | X) == V | R | W | X
                    assert bool(entry & U) == (user and address >= symbols["main"])


@pytest.mark.parametrize("name", ["xiangshan", "rocket"])
def test_the_assembled_tables_are_the_ones_that_addresses_are_drawn_from(name, tools, tmp_path):
    random.seed(1)
    template = create_template_instance(ArchConfig(), name, dive=True)
    source = tmp_path / "seed.S"
    source.write_text(template.get_complete_template("  nop\n"))
    memory, _ = link(tools, source, tmp_path)
    for page in TABLE_PAGES:
        start = (page << 12) - PROGRAM
        found = struct.unpack_from("<512Q", memory, start)
        assert {i: entry for i, entry in enumerate(found) if entry} == {
            i: entry for i, entry in template.page_tables._entries[page].items() if entry
        }
    # The return pages: c.jr t5, but one jalr x0, 0(t5) from the first page into the second
    code = memory[(RETURN_PAGES[0] << 12) - PROGRAM :][:8192]
    assert code[4094:4098] == struct.pack("<I", 0x000F0067)
    assert set(struct.unpack("<4096H", code)) == {0x8F02, 0x0067, 0x000F}


def configurations():
    """Values of (first stage, second stage) that programs use."""
    roots = first_stage_roots(False) + first_stage_roots(True)
    first = [atp(mode, 0, root) for mode in (SV39, SV48) for root in roots]
    second = [atp(mode, 0, SECOND_STAGE_ROOT) for mode in (SV39, SV48)]
    return [(value, 0) for value in first] + [(value, h) for value in first + [0] for h in second]


def test_far_accesses_and_jumps_lead_to_harmless_pages_or_nowhere():
    random.seed(0)
    arrived, nowhere, not_cached = 0, 0, 0
    for _ in range(10):
        tables = PageTables()
        protection = MemoryProtection(tables, core_of("xiangshan"), misaligned=True)
        for first, second in configurations():
            state = view(prv=1, virtual=bool(second), satp=first, vsatp=first, hgatp=second)
            memory = MemoryMap(tables, state)
            reached = []
            for _ in range(20):
                target = protection.far_target(state)
                if target:
                    reached.append((target[0], RETURN_PAGES, RETURN_PAGES))
                change = protection.far_access(state)
                lines = change.instructions if change else ()
                accesses = [line for line in lines if line.endswith("(t5)")]
                others = [line for line in lines if line not in accesses]
                t5 = run([line for line in others if not line.startswith(".4byte")])
                for name, _, operand in map(str.split, accesses):
                    offset = int(operand.split("(")[0])
                    constant = CONSTANT if "l" in name else ()
                    pages = (DATA_PAGES + constant, (UNCACHED_PAGE,) + constant)
                    reached.append((t5 + offset, *pages))
            for address, cached, uncached in reached:
                physical = memory.physical(address)
                if physical is None:
                    nowhere += 1
                    continue
                pages = cached if memory.is_cached(address, 1) else uncached
                assert physical >> 12 in pages, [hex(n) for n in (address, physical, first, second)]
                arrived += 1
                not_cached += physical >> 12 == UNCACHED_PAGE
    assert arrived > 1000 and nowhere > 500 and not_cached > 10


def test_a_page_is_accessed_with_one_memory_type_only():
    random.seed(0)
    for _ in range(30):
        tables = PageTables()
        types = set()
        for table in tables._entries.values():
            for entry in table.values():
                if entry >> 10 & PAGE_NUMBER == UNCACHED_PAGE:
                    types.add(entry & MEMORY_TYPE)
        assert 0 not in types and len(types) <= 1
        # The generated loads and stores never leave cached memory
        for first, second in configurations():
            for page in DATA_PAGES:
                to = tables.translate(page << 12, first, second)
                assert to.physical is None or to.cached and to.physical >> 12 in DATA_PAGES


@pytest.mark.parametrize(
    "fs, cached, allowed", [(3, False, True), (2, False, False), (2, True, True)]
)
def test_an_uncached_load_does_not_change_the_state_of_the_unit(monkeypatch, fs, cached, allowed):
    monkeypatch.setattr(MemoryMap, "is_harmless", lambda *_: True)
    monkeypatch.setattr(MemoryMap, "is_cached", lambda *_: cached)
    protection = MemoryProtection(PageTables(), core_of("rocket"), misaligned=False)
    load = ("flw", "flw f0, 0(t5)", 0, 4, False)
    monkeypatch.setattr(protection, "_plain_accesses", lambda: [load])
    satp = atp(SV39, 0, first_stage_roots(False)[0])
    change = protection.far_access(view(prv=1, satp=satp, mstatus=fs << 13))
    assert bool(change) == allowed


def test_a_guest_executes_the_program_with_both_stages():
    random.seed(0)
    for _ in range(10):
        tables = PageTables()
        for first, second in configurations():
            for address in (PROGRAM + 0x1000, PROGRAM + 0x2000, PROGRAM + 0x5123):
                assert tables.translate(address, first, second)[1] == address


def test_entries_that_the_program_needs_are_never_taken_away():
    random.seed(0)
    tables = PageTables()
    for _ in range(500):
        address = tables.random_entry()
        page, index = address >> 12, address >> 3 & 511
        assert page in TABLE_PAGES
        saved = tables._entries[page].pop(index)
        for first, second in configurations():
            assert tables.translate(PROGRAM + 0x2000, first, second)[1] == PROGRAM + 0x2000
        tables._entries[page][index] = saved


def test_addresses_that_are_not_canonical():
    tables = PageTables()
    sv39, sv48 = (atp(mode, 0, first_stage_roots(False)[0]) for mode in (SV39, SV48))
    assert tables.translate(1 << 38, sv39)[0][0] == "not canonical"
    assert tables.translate(1 << 38, sv48)[0][0] != "not canonical"
    assert tables.translate(1 << 47, sv48)[0][0] == "not canonical"
    # Without translation an address may have more bits than any memory
    assert tables.translate(PROGRAM, 0) == (("bare", ""), PROGRAM, True)
    assert tables.translate(1 << 60 | PROGRAM, 0) == (("too large", ""), None, True)


def test_what_an_access_meets():
    tables = PageTables()
    satp = atp(SV39, 0, first_stage_roots(False)[0])
    start = DATA_PAGES[0] << 12
    region = dict(pmpcfg=0x1F << 56 | 0x18, pmpaddr=(start >> 2 | 1,) + (0,) * 6 + ((1 << 54) - 1,))
    bare, translated = MemoryMap(tables, view(**region)), MemoryMap(tables, view(prv=1, satp=satp))
    assert not list(MemoryMap(tables, view()).rules(start, 8))
    assert list(bare.rules(start, 8)) == [("region", 0, "18")]
    assert list(bare.rules(start + 12, 8)) == [("region", 0, "part of 18")]
    assert list(bare.rules(start + 64, 8)) == [("region", 0, "none")]
    # Machine mode does not translate, and an access across a page meets two entries
    assert not bare.translated and translated.translated
    assert [rule[:2] for rule in translated.rules(start + 4092, 8)] == [("page", 0), ("page", 1)]


@pytest.mark.parametrize("name", TEMPLATES)
def test_without_e_there_are_no_tables(name):
    random.seed(0)
    template = create_template_instance(ArchConfig(), name)
    assert template.page_tables is None
    assert "Page tables" not in template.footer
    assert not re.search(r"\bm_trap\b", template.header)
