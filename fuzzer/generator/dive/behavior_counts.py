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

"""
How often every behavior was generated so far.

The table is shared by all workers of a run and saved next to the seeds, so a
later run into the same directory goes on where the last one stopped.

A behavior is any tuple (see behavior.py). It is hashed to one of the 16-bit
counters. Two behaviors that share a counter only make each other look more
common than they are, which costs a little guidance and nothing else, and so
do the updates that get lost when two workers count at the same moment.
"""

import hashlib
from multiprocessing import shared_memory
from typing import Any, Dict, Iterable, Optional, Tuple

import numpy as np

Behavior = Tuple[Any, ...]

_FILE_MAGIC = b"DFCOUNT1"  # change it whenever the meaning of the counters changes


class BehaviorCounts:
    SLOTS = 1 << 22  # 8 MB
    _MAX_COUNT = 0xFFFF
    _CACHE_LIMIT = 200_000

    def __init__(self) -> None:
        self._shm: Optional[shared_memory.SharedMemory] = None
        self._counts: Optional[np.ndarray] = None
        self._is_owner = False
        self._slot_of: Dict[Behavior, int] = {}

    # Lifecycle: the master creates the table, the workers attach to it

    @classmethod
    def create(cls) -> "BehaviorCounts":
        table = cls()
        table._shm = shared_memory.SharedMemory(create=True, size=cls.SLOTS * 2)
        table._is_owner = True
        table._map()
        table._counts[:] = 0
        return table

    def get_state_for_worker(self) -> Dict[str, str]:
        return {"shm_name": self._shm.name}

    @classmethod
    def from_worker_state(cls, state: Dict[str, str]) -> "BehaviorCounts":
        table = cls()
        table._shm = shared_memory.SharedMemory(name=state["shm_name"])
        table._map()
        return table

    def _map(self) -> None:
        self._counts = np.ndarray((self.SLOTS,), dtype=np.uint16, buffer=self._shm.buf)

    def close(self) -> None:
        """Detach from the table; the owner also removes it."""
        self._counts = None
        if self._shm is not None:
            self._shm.close()
            if self._is_owner:
                self._shm.unlink()
            self._shm = None

    # Counting

    def _slot(self, behavior: Behavior) -> int:
        # hash() differs from process to process, so it is no option here.
        slot = self._slot_of.get(behavior)
        if slot is None:
            digest = hashlib.blake2b(repr(behavior).encode(), digest_size=8).digest()
            slot = int.from_bytes(digest, "little") % self.SLOTS
            if len(self._slot_of) >= self._CACHE_LIMIT:
                self._slot_of.clear()
            self._slot_of[behavior] = slot
        return slot

    def count(self, behavior: Behavior) -> int:
        return int(self._counts[self._slot(behavior)])

    def add(self, behaviors: Iterable[Behavior]) -> None:
        for behavior in behaviors:
            slot = self._slot(behavior)
            if self._counts[slot] < self._MAX_COUNT:
                self._counts[slot] += 1

    # Persistence

    def save(self, filepath: str) -> None:
        with open(filepath, "wb") as f:
            f.write(_FILE_MAGIC)
            f.write(self._counts.tobytes())

    def load(self, filepath: str) -> None:
        """Go on from a saved table; a file of another version is ignored."""
        with open(filepath, "rb") as f:
            magic, data = f.read(len(_FILE_MAGIC)), f.read()
        if magic != _FILE_MAGIC or len(data) != self.SLOTS * 2:
            print(f"# {filepath} comes from another version, starting with empty behavior counts")
            return
        self._counts[:] = np.frombuffer(data, dtype=np.uint16)
