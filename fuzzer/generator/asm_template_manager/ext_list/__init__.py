# Copyright (c) 2024-2025 Institute of Information Engineering, Chinese Academy of Sciences
# 
# DiveFuzz is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# 
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# 
# See the Mulan PSL v2 for more details.

from .allowed_ext import ALLOWED_EXT_PROFILES
from .special_probabilities import SPECIAL_PROB_PROFILES


def extension_weights(allowed, special):
    """
    Probability of picking each extension in `allowed` (same order, sums to 1).

    An extension with an entry in `special` gets that value; the probability
    left over is shared equally by the other allowed extensions. Entries of
    `special` for extensions that are not allowed are ignored (some profiles
    keep 0 entries to mark disabled extensions).
    """
    if len(set(allowed)) != len(allowed):
        raise ValueError(f"duplicate extensions in {allowed}")
    own = {ext: special[ext] for ext in allowed if ext in special}
    rest = [ext for ext in allowed if ext not in own]
    leftover = 1.0 - sum(own.values())
    if rest and leftover <= 0:
        raise ValueError(f"special probabilities sum to {sum(own.values())}, "
                         f"nothing left for {rest}")
    share = leftover / len(rest) if rest else 0.0
    weights = [own.get(ext, share) for ext in allowed]
    total = sum(weights)
    return [w / total for w in weights]


class AllowedEXT:
    
    def __init__(self):
        self.EXT_NAMES = tuple(ALLOWED_EXT_PROFILES.keys())  # ('cva6', 'cva6_cascade', 'rv32', 'general', 'base', 'nutshell')
        self.special_probabilities = {}
        self.allowed_ext = []
    
    def _set_allowed_ext(self, allowed_ext_name: str):
        self.allowed_ext = ALLOWED_EXT_PROFILES[allowed_ext_name]

    def _set_special_probabilities(self, allowed_ext_name: str):
        self.special_probabilities = SPECIAL_PROB_PROFILES[allowed_ext_name]
        
    
    def setup_ext(self, allowed_ext_name: str):
        self._set_allowed_ext(allowed_ext_name)
        self._set_special_probabilities(allowed_ext_name)

    def extension_weights(self):
        """Probabilities aligned with self.allowed_ext; see extension_weights()."""
        return extension_weights(self.allowed_ext, self.special_probabilities)

allowed_ext = AllowedEXT()
