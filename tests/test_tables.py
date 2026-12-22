"""Consistency of the instruction tables, extension lists and probability tables."""

import importlib

import pytest

from generator.asm_template_manager.ext_list import extension_weights
from generator.instr_generator import get_instruction_format
from generator.instr_generator.formats import INSTRUCTION_FORMATS

ALLOWED = importlib.import_module("generator.asm_template_manager.ext_list.allowed_ext")
SPECIAL = importlib.import_module("generator.asm_template_manager.ext_list.special_probabilities")


@pytest.mark.parametrize("profile", sorted(ALLOWED.ALLOWED_EXT_PROFILES))
def test_allowed_extensions_have_formats(profile):
    # The generator indexes INSTRUCTION_FORMATS with these names as they are.
    missing = [ext for ext in ALLOWED.ALLOWED_EXT_PROFILES[profile] if ext not in INSTRUCTION_FORMATS]
    assert not missing, f"{profile}: no INSTRUCTION_FORMATS entry for {missing}"


@pytest.mark.parametrize("profile", sorted(ALLOWED.ALLOWED_EXT_PROFILES))
def test_f_comes_with_its_arithmetic(profile):
    # RV_F only holds flw and fsw; fadd.s and the like are in RV_F_ZFINX.
    allowed = ALLOWED.ALLOWED_EXT_PROFILES[profile]
    assert ("RV_F" in allowed) == ("RV_F_ZFINX" in allowed)


@pytest.mark.parametrize("profile", sorted(SPECIAL.SPECIAL_PROB_PROFILES))
def test_special_probabilities_name_known_extensions(profile):
    missing = [ext for ext in SPECIAL.SPECIAL_PROB_PROFILES[profile] if ext not in INSTRUCTION_FORMATS]
    assert not missing, f"{profile}: no INSTRUCTION_FORMATS entry for {missing}"


def _weights(profile):
    allowed = ALLOWED.ALLOWED_EXT_PROFILES[profile]
    return dict(zip(allowed, extension_weights(allowed, SPECIAL.SPECIAL_PROB_PROFILES[profile])))


@pytest.mark.parametrize("profile", sorted(ALLOWED.ALLOWED_EXT_PROFILES))
def test_extension_weights(profile):
    # extension_weights() raises on duplicates and on special probabilities
    # that leave nothing for the other extensions.
    weights = _weights(profile)
    assert all(w >= 0 for w in weights.values())
    assert abs(sum(weights.values()) - 1) < 1e-9
    special = SPECIAL.SPECIAL_PROB_PROFILES[profile]
    if any(ext not in special for ext in weights):
        # Some extensions share the leftover, so the values written in the
        # table are exactly the probabilities used.
        for ext, w in weights.items():
            if ext in special:
                assert abs(w - special[ext]) < 1e-9, (ext, w, special[ext])


@pytest.mark.parametrize("profile", sorted(SPECIAL.SPECIAL_PROB_PROFILES))
def test_special_entries_outside_the_profile_are_zero(profile):
    # Entries for extensions the profile does not allow are ignored; only
    # 0 entries (used to mark disabled extensions) may stay.
    allowed = ALLOWED.ALLOWED_EXT_PROFILES[profile]
    stray = {e: p for e, p in SPECIAL.SPECIAL_PROB_PROFILES[profile].items() if e not in allowed and p}
    assert not stray, f"{profile}: non-zero weights for extensions it does not allow: {stray}"


@pytest.mark.parametrize("profile", sorted(ALLOWED.ALLOWED_EXT_PROFILES))
def test_fence_i_is_not_overweighted(profile):
    # It is the only instruction of its extension; see FENCE_I_PROB.
    weights = _weights(profile)
    if "RV_ZIFENCEI" in weights:
        share = weights["RV_ZIFENCEI"]
        assert share < 0.01, f"{profile}: fence.i is {share:.1%} of extension picks"


def test_no_instruction_is_defined_twice():
    # get_instruction_type maps each mnemonic to the one extension defining it.
    seen, twice = {}, []
    for ext, instrs in INSTRUCTION_FORMATS.items():
        for instr in instrs:
            if instr in seen:
                twice.append(f"{instr}: {seen[instr]} and {ext}")
            seen[instr] = ext
    assert not twice, "\n".join(twice)


# Entries emitted as raw encodings rather than under their own mnemonic.
RAW_ENCODED = {("ROCC", "cease")}


def test_format_mnemonic_matches_key():
    mismatched = [
        f"{ext}: {instr!r} is emitted as {fmt['format']!r}"
        for ext, instrs in INSTRUCTION_FORMATS.items()
        if ext != "ILL"
        for instr, fmt in instrs.items()
        if (ext, instr) not in RAW_ENCODED and fmt.get("format", "").split()[:1] != [instr]
    ]
    assert not mismatched, "\n".join(mismatched)


def test_every_instruction_resolves_to_a_format():
    # ILL holds raw encodings emitted as .4byte, not mnemonics.
    missing = [
        (ext, instr)
        for ext, instrs in INSTRUCTION_FORMATS.items()
        if ext != "ILL"
        for instr in instrs
        if not get_instruction_format(instr)
    ]
    assert not missing, f"{len(missing)} instructions without a format, e.g. {missing[:10]}"
