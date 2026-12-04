"""End-to-end runs of the generator and the mutator on every template."""

import importlib.util
import shutil

import pytest

from conftest import FUZZER, REPO, assemble, run_generator

TEMPLATES = ["xiangshan", "nutshell", "rocket", "cva6", "boom"]
SEEDS = 2


def _blank_lines(path):
    return sum(1 for line in path.read_text().splitlines() if not line.strip())


def _assemble_all(assembler, files):
    errors = {f.name: assemble(assembler, f) for f in files}
    return {name: err[:1500] for name, err in errors.items() if err}


@pytest.mark.parametrize("template", TEMPLATES)
def test_generate_and_mutate(template, tmp_path, assembler):
    gen, mut = tmp_path / "gen", tmp_path / "mut"
    common = ["--allowed-ext-name", template, "--template-type", template, "--max-workers", "2"]

    out = run_generator("--generate", "--seeds", str(SEEDS), "--instr-number", "150", "--out-dir", str(gen), *common)
    seeds = sorted(gen.glob("*.S"))
    assert len(seeds) == SEEDS, out[-3000:]
    assert f"Successfully generated: {SEEDS}/{SEEDS} seeds" in out

    run_generator("--mutation", "--seed-dir", str(gen), "--mutate-out", str(mut), *common)
    mutated = sorted(mut.glob("*.S"))
    assert len(mutated) == SEEDS

    # An instruction the mutator cannot handle used to come back as an empty
    # line (dozens per file on rocket and cva6). The mutator also writes one
    # separator line per file and deletes a decreased instruction on purpose
    # with probability 0.001, so allow a little slack. test_mutator.py checks
    # the format lookups deterministically.
    for seed in seeds:
        result = mut / f"{seed.stem}_mutated.S"
        extra = _blank_lines(result) - _blank_lines(seed)
        assert extra <= 2, f"{result.name}: {extra} more blank lines than {seed.name}"

    if assembler:
        assert not _assemble_all(assembler, seeds + mutated)


def _diversified_generation_available():
    engine = REPO / "ref" / "riscv-isa-sim-adapter" / "spike_engine"
    has_engine = importlib.util.find_spec("spike_engine") is not None or any(engine.glob("spike_engine*.so"))
    has_dict = (FUZZER / "generator" / "reg_analyzer" / "riscv-opcodes" / "instr_dict.json").is_file()
    tools = ["dtc"] + [f"riscv64-unknown-elf-{t}" for t in ("as", "ld", "objcopy", "objdump")]
    return has_engine and has_dict and all(shutil.which(t) for t in tools)


@pytest.mark.skipif(
    not _diversified_generation_available(),
    reason="needs the built spike_engine, riscv-opcodes/instr_dict.json, dtc and RISC-V binutils on PATH",
)
def test_diversified_generation(tmp_path, assembler):
    out_dir = tmp_path / "gen"
    out = run_generator(
        "--generate", "-e", "--allowed-ext-name", "xiangshan", "--template-type", "xiangshan",
        "--seeds", str(SEEDS), "--instr-number", "150", "--max-workers", "2", "--out-dir", str(out_dir),
    )
    seeds = sorted(out_dir.glob("*.S"))
    assert len(seeds) == SEEDS, out[-3000:]
    if assembler:
        assert not _assemble_all(assembler, seeds)


def test_missing_instr_dict_says_how_to_generate_it(tmp_path):
    from generator.reg_analyzer.instruction_encoder import InstructionEncoder

    with pytest.raises(FileNotFoundError, match="python -m riscv_opcodes"):
        InstructionEncoder(instr_dict_path=tmp_path / "instr_dict.json")
