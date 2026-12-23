import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
FUZZER = REPO / "fuzzer"
sys.path.insert(0, str(FUZZER))

TEMPLATES = ["xiangshan", "nutshell", "rocket", "cva6", "boom"]

# The -march that fuzzer/utils/elf_to_img.py uses for RV64 seeds.
MARCH = "rv64gcv_zicsr_zifencei_zfh_zba_zbb_zbkc_zbc_zbkb_zbs_zmmul_zknh_zkne_zknd_zbkx_zfhmin"


def _diversified_generation_available():
    engine = REPO / "ref" / "riscv-isa-sim-adapter" / "spike_engine"
    has_engine = importlib.util.find_spec("spike_engine") is not None or any(engine.glob("spike_engine*.so"))
    has_dict = (FUZZER / "generator" / "reg_analyzer" / "riscv-opcodes" / "instr_dict.json").is_file()
    tools = ["dtc"] + [f"riscv64-unknown-elf-{t}" for t in ("as", "ld", "objcopy", "objdump")]
    return has_engine and has_dict and all(shutil.which(t) for t in tools)


needs_spike = pytest.mark.skipif(
    not _diversified_generation_available(),
    reason="needs the built spike_engine, riscv-opcodes/instr_dict.json, dtc and RISC-V binutils on PATH",
)


@pytest.fixture(scope="session")
def assembler():
    """
    Path of riscv64-unknown-elf-as (or $RISCV_AS), or None when it is missing.

    Tests that get None skip only their assembly checks. On CI (CI=true) a
    missing assembler is an error, so those checks cannot be skipped silently.
    """
    path = os.environ.get("RISCV_AS") or shutil.which("riscv64-unknown-elf-as")
    if not path and os.environ.get("CI"):
        pytest.fail("riscv64-unknown-elf-as is required on CI")
    return path


@pytest.fixture(scope="session")
def tools(assembler):
    """Paths of the assembler and objcopy, the two programs RiscvCompiler runs."""
    if not assembler:
        pytest.skip("needs riscv64-unknown-elf-as")
    objcopy = Path(assembler).with_name(Path(assembler).name.replace("-as", "-objcopy"))
    objcopy = str(objcopy) if objcopy.exists() else shutil.which("riscv64-unknown-elf-objcopy")
    if not objcopy:
        pytest.skip("needs riscv64-unknown-elf-objcopy")
    return assembler, objcopy


def assemble(assembler, source, march=MARCH):
    """Assemble one .S file; return the assembler's error output ('' if it succeeded)."""
    proc = subprocess.run(
        [assembler, f"-march={march}", str(source), "-o", os.devnull],
        capture_output=True,
        text=True,
    )
    return "" if proc.returncode == 0 else proc.stderr.strip()


def run_generator(*args, timeout=600):
    """Run `python -m generator.main` from fuzzer/ and return its stdout."""
    proc = subprocess.run(
        [sys.executable, "-m", "generator.main", *args],
        cwd=FUZZER,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]
    return proc.stdout
