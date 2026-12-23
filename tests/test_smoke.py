"""End-to-end runs of the generator and the mutator on every template."""

import pytest

from conftest import TEMPLATES, assemble, needs_spike, run_generator
from generator.dive import is_state_change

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
    # with probability 0.001, which happens twice in about 1 of 300 files, so
    # allow some slack. test_mutator.py checks the format lookups
    # deterministically.
    for seed in seeds:
        result = mut / f"{seed.stem}_mutated.S"
        extra = _blank_lines(result) - _blank_lines(seed)
        assert extra <= 5, f"{result.name}: {extra} more blank lines than {seed.name}"

    if assembler:
        assert not _assemble_all(assembler, seeds + mutated)


@needs_spike
@pytest.mark.parametrize("template, extensions", [(t, t) for t in TEMPLATES] + [("xiangshan", "base")])
def test_diversified_generation(template, extensions, tmp_path, assembler):
    gen, mut = tmp_path / "gen", tmp_path / "mut"
    common = ["-e", "--allowed-ext-name", extensions, "--template-type", template, "--max-workers", "2"]

    # The second run goes on with the inputs and behaviors of the first one
    for _ in range(2):
        out = run_generator("--generate", "--seeds", str(SEEDS), "--instr-number", "150", "--out-dir", str(gen), *common)
        assert f"Successfully generated: {SEEDS}/{SEEDS} seeds" in out, out[-3000:]
    assert (gen / "behaviors.counts").is_file()
    seeds = sorted(gen.glob("*.S"))
    assert len(seeds) == SEEDS

    run_generator("--mutation", "--seed-dir", str(gen), "--mutate-out", str(mut), *common)
    mutated = sorted(mut.glob("*.S"))
    assert len(mutated) == SEEDS
    for seed in seeds:
        changes = [line for line in seed.read_text().splitlines() if is_state_change(line)]
        assert changes
        kept = [line for line in (mut / f"{seed.stem}_mutated.S").read_text().splitlines() if is_state_change(line)]
        assert [line.strip() for line in kept] == [line.strip() for line in changes]
    if assembler:
        assert not _assemble_all(assembler, seeds + mutated)


def test_missing_instr_dict_says_how_to_generate_it(tmp_path):
    from generator.reg_analyzer.instruction_encoder import InstructionEncoder

    with pytest.raises(FileNotFoundError, match="python -m riscv_opcodes"):
        InstructionEncoder(instr_dict_path=tmp_path / "instr_dict.json")
