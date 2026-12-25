# DiveFuzz

DiveFuzz is a diversified instruction generation approach designed specifically for RISC-V CPUs. Its core idea is to drive testing through dynamically diversified instruction write-back values, enabling effective exploration of CPU states. More details can be found in the [paper](https://dl.acm.org/doi/10.1145/3719027.3765167). In addition, the project is under active development and will continue to incorporate new extensions and features.


## For AI agents

Paste this into your coding agent and put in your core:

```text
Set up DiveFuzz (https://github.com/In2Sec/DiveFuzz), a RISC-V CPU fuzzer, and generate test programs for my core: CORE.
CORE is xiangshan, rocket, cva6, boom or nutshell. For another RISC-V core, take the closest one and tell me why.

1. Clone it and follow "Get Start" and "Requirements" in README.md up to instr_dict.json. Skip the CPU submodules in dut/. Ask me before you use sudo.
2. In fuzzer/, run: python -m generator.main --generate -e --seeds 10 --template-type CORE --allowed-ext-name CORE --architecture CORE --out-dir out
   Keep -e. It is the approach of the paper, and it is off by default.
3. Look for "Successfully generated: 10/10 seeds" in the output. The exit code is 0 even if no program was generated.
4. Ask me for the path of my emulator. Then copy demo.yaml.dev, set the paths, template_type, allowed_ext_name and architecture, and run: python run_dut.py --config FILE
```


## For humans

The rest of this file explains the installation, the options and the tests.


## Get Start


Clone the main repository

```
git clone https://github.com/In2Sec/DiveFuzz
cd DiveFuzz
```

Clone the runtime-diversified version of riscv-isa-sim adapted for DiveFuzz as a `git submodule`

```
git submodule init ref/riscv-isa-sim-adapter
git submodule update ref/riscv-isa-sim-adapter
```

Navigate to the dut directory and select your target RISC-V CPU for testing. **If you already have the target existing, you can skip this step.**

```
cd dut

# Example: XiangShan
git submodule update --init XiangShan
```

## Requirements

### RISC-V toolchain

*DiveFuzz using RISC-V toolchain to generate test cases. For base usage, the following dependencies are required: `riscv64-unknown-elf-*`*

You can obtain the toolchain by following the instructions [here](https://github.com/riscv-collab/riscv-gnu-toolchain). We need the `newlib` version of the toolchain, which prefixes with `riscv64-unknown-elf-`, designed for embedded applications and bare metal development.

We recommend version 2025.11.27; Older versions may have issues with certain extensions not being supported.


### Spike RISC-V ISA simulator
*DiveFuzz's diverse test generation capability relies on the Spike RISC-V ISA simulator.*

The following dependencies are required to install Spike on Debian-based systems:

```
apt-get install build-essential device-tree-compiler libboost-regex-dev libboost-system-dev
```

Enter the submodule directory (`ref/riscv-isa-sim-adapter` and `ref/riscv-isa-sim`) to compile and install Spike.

```shell
cd ref/riscv-isa-sim-adapter # or cd ref/riscv-isa-sim
mkdir build
cd build
../configure
make
```

### Python libraries

*DiveFuzz requires the installation of Python, pip, and the necessary Python libraries.*

Assumes you have Python and pip installed, with a Python version **of** 3.10 **or newer**.Then install the necessary Python packages using pip:

```shell
cd DiveFuzz
pip install -r requirements.txt
```

Then, build the Spike C/C++ and python wrapper

```shell
cd ref/riscv-isa-sim-adapter/spike_engine
make
```

Finally, generate the instruction dictionary that the generator uses to encode instructions. Diversified generation (`dive_enable: true`) needs it:

```shell
# from the DiveFuzz root directory
git submodule update --init fuzzer/generator/reg_analyzer/riscv-opcodes
cd fuzzer/generator/reg_analyzer/riscv-opcodes
PYTHONPATH=src python -m riscv_opcodes -c 'rv*' 'unratified/rv*'   # writes instr_dict.json
```

## Environment Setup

### REF Configuration

To ensure that the system can locate the `spike` executable you just built, you need to add its path to your shell's `PATH` variable.

```shell
# make sure you are in the DiveFuzz root directory, then run:
export PATH="$(pwd)/ref/riscv-isa-sim-adapter/build:${PATH}"
```

**Important**: You need to re-run this command every time you open a new terminal session.

### DUT Configuration

Enter your DUT directory and build the emulator with:
```shell
export NOOP_HOME="$(pwd)"
make emu   
```



## Usage Example
This project is adapted for the **XiangShan** processor developed by the Beijing Institute of Open Source Chip (BOSC). The following examples are based on XiangShan; usage on other CPUs is similar.

`fuzzer/demo.yaml.dev` is the configuration file for DiveFuzz. You can modify it to fit your needs. Then rename it to `your_test.yaml` and place it in the `fuzzer` directory.

```yaml
# Device under test target config
dut_target:
# The name of the DUT target
- name: "XiangShan KMH DiveFuzz Inst 100"
  # How many threads to use
  threads: 16
  # The version of the DUT target
  version: commit:718a93f
  # Spike or NEMU or None
  diff_ref: Spike
  # The path of the DUT
  emu_path: /path/many_version/718a93f/XiangShan
  # Tell DiveFuzz how to run the DUT
  # notice: $1 is the input file
  cmd: ./build/emu -i $1  --diff /path/dut_fuzz/dut_instance/xs-env/XiangShan/ready-to-run/riscv64-spike-so

seeds:
- name: divefuzz_ins_10
  # Type of input for the seed. Allowed values: dir (directory input), divefuzz (DiveFuzz-formatted input), or leave unset for a single test case.
  input: divefuzz
  divefuzz:
    # TODO: Only generate seeds, do not deliver to DUT
    # gen_only: false
    # parallelism
    threads: 128
    # Whether to enable diversification, see "Diversified generation" below
    dive_enable: true
    # Generate or mutate
    mode: generate
    # Path to store seeds after generation/mutation
    seeds_output: /path/seeds_output_inst_100

    # The following features are only effective when the mode is set to generate
    # Number of seeds to generate
    seeds_num: 4
    # Number of instructions for each seed
    ins_num: 100
    # Special instruction generation for cva6
    is_cva6: false
    # Special instruction generation for rv32
    is_rv32: false
    template_type: 'xiangshan'
    # # The following features are only effective when the mode is set to mutate
    # # In mutation mode, the path to the initial corpus
    # mutate_input: /path/seeds_output_inst_100
    # # Enable instruction expansion mutation
    # enable_extension: true
    # # Excluded instruction extensions
    # exclude_extension: ['zicsr']
- name: dir_seeds
  # directory input
  input: dir
  # filter seeds by file suffix
  suffix: elf
  # the path of the directory
  path: /path/riscv_a

- name: seed_0
  # the path of the single test case
  path: /path/riscv_b/seed_0.elf

```


When you are ready to run DiveFuzz, run the following command:

```shell
cd fuzzer/
python run_dut.py --config your_test.yaml
```


After the execution is complete, you can find the results in the `outputs` directory.

DiveFuzz implements a three-tier logging system
1. **DiveFuzz runtime logs**  
   Directly output during execution of `run_dut.py`
   
2. **Seed configuration logs**  
   Stored at: `outputs/{configuration_file}-{seed_profile_name}.log`, like `outputs/your_test_divefuzz_ins_10.log`

3. **Per-seed execution logs**  
   Stored at: `outputs/{configuration_file}-{seed_profile_name}_{seed_basename}.log`, like `outputs/your_test-divefuzz_ins_10_seed_0_.elf.log`


## Diversified generation

With `dive_enable: true` (`-e` for `python -m generator.main`) DiveFuzz runs every instruction on Spike while it generates a program, and puts the program together from what these trial runs show. Without it the extension weights alone decide, and none of the following applies.

- **New inputs.** An instruction whose inputs were generated before gets other operands.
- **Rare behavior.** Several candidates are tried for every place in the program. The one whose behavior came up least often so far is kept: the classes of its operands and results, the trap it raises, the privilege mode, the stores and results it depends on, the page table entry it meets, and so on. Vector instructions and jumps are taken as they come.
- **Memory accesses that meet.** Loads and stores often touch the bytes of recent stores. They also cross cache lines and pages, unless a bug filter rules out misaligned accesses, as it does for XiangShan by default.
- **Changes of the machine state.** In between, the program changes its privilege mode (on XiangShan VS and VU mode as well), delegates traps, takes interrupts and writes CSRs. It switches between page tables with all kinds of entries, restricts parts of the memory with PMP, and accesses and jumps to pages that are affected by this. Such a sequence is used only if the program can go on behind it. Its lines end with `# state change`, and the mutator leaves them alone.

The numbers of generated behaviors are kept in `behaviors.counts` (8 MB) next to the seeds, so a later run into the same directory goes on where the last one stopped. The page tables make the ELF file of a seed about 90 KB larger. Diversified generation supports RV64.


## Comparing with DiveFuzz

Diversified generation is the approach of the paper. On the command line it is off by default. An experiment that compares another tool with DiveFuzz should turn it on and set DiveFuzz up for the core under test, for example for CVA6:

```shell
cd fuzzer
python -m generator.main --generate -e --seeds 1000 --instr-number 200 \
    --template-type cva6 --allowed-ext-name cva6 --architecture cva6 \
    --out-dir /path/seeds_output
```

- **Diversified generation.** Pass `-e`, or set `dive_enable: true` in the configuration file.
- **Core.** Set the template, the instruction set and the filter: `--template-type`, `--allowed-ext-name` and `--architecture`, or `template_type`, `allowed_ext_name` and `architecture` in the configuration file. Each takes `xiangshan`, `rocket`, `cva6`, `boom` or `nutshell`. The instruction set does not follow the template. If it is not given, the command line uses `general` and the configuration file uses `base`, which has no compressed, CSR or vector instructions.
- **Filter.** For XiangShan and Rocket, `-e` leaves out instructions whose results may differ between the core and Spike although both are correct, such as misaligned loads and stores. `--no-bug-filter` keeps them.
- **Version.** State the commit, and use 21f5cd9 or a later one. Before b53daca, `-e` also rejected instructions that were no duplicates. Before 21f5cd9, some mutated programs never came to their end.


## Mutated programs come to their end

The mutator leaves the instructions alone that count a loop down or compute the target of an indirect jump, and lets no other instruction write their registers. If the Spike engine is available, it also runs each mutated program before it writes it, because a mutation can store into the code or write a CSR value with which the program cannot go on. Such a mutation is thrown away and the next one is tried. If five in a row do not come to their end, the seed is written unchanged.


## Running the tests

```shell
pip install -r requirements-dev.txt
pytest
```

The tests check the instruction tables, the parts of diversified generation (`-e`) and the state the templates set up, mutate every instruction once, and generate, mutate and assemble seeds for each template. Assembly needs `riscv64-unknown-elf-as` on `PATH` (or `RISCV_AS=/path/to/as`); without it those checks are skipped. The tests that generate whole seeds with `-e` or run mutated programs run only when the Spike engine, `instr_dict.json`, `dtc` and the RISC-V binutils are all available. CI runs the same tests on every push.


## Affiliation

This project is developed by the Institute of Information Engineering, Chinese Academy of Sciences (CAS).

## Citation
```
@inproceedings{guo2025divefuzz,
  title={DiveFuzz: Enhancing CPU Fuzzing via Diverse Instruction Construction},
  author={Guo, Zihui and Yuan, Miaomiao and Yang, Yanqi and Chen, Liwei and Shi, Gang and Meng, Dan},
  booktitle={Proceedings of the 2025 ACM SIGSAC Conference on Computer and Communications Security},
  pages={1964--1978},
  year={2025}
}
```
