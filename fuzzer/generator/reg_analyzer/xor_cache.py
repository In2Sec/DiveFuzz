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
XORCache - Multi-process shared deduplicator based on Bloom Filter

Core functionality:
    Efficiently detect duplicate (opcode, key) combinations, where the key
    stands for the inputs of an instruction (see operand_key)

Design features:
    1. Bloom Filter: Multiple hash functions, space-efficient
    2. Pure integer hashing: FNV-1a + SplitMix64 double hashing
    3. Shared memory: Multi-process safe
    4. Dynamic capacity: Auto-calculate optimal size based on workload

Usage example:
    # Master process
    cache = XORCache.create_for_workload(num_seeds=10, instrs_per_seed=1000)
    cache.create()
    state = cache.get_state_for_worker()

    # Worker process
    cache = XORCache.from_worker_state(state)
    if cache.check_and_add("add", operand_key((), source_values)):
        # New combination, accept
    else:
        # Possible duplicate, regenerate

    # Master cleanup
    cache.cleanup()
"""

import hashlib
import math
import os
from multiprocessing import shared_memory
from typing import Optional, Dict, Any, Iterable

# =============================================================================
# Constants
# =============================================================================

# FNV-1a hash constants (64-bit)
_FNV_PRIME: int = 0x100000001b3
_FNV_OFFSET: int = 0xcbf29ce484222325

# SplitMix64 / Knuth multiplicative hash constants
_HASH_MUL_1: int = 0x9e3779b97f4a7c15  # Golden ratio
_HASH_MUL_2: int = 0x517cc1b727220a95  # Quality multiplier
_HASH_MUL_3: int = 0xbf58476d1ce4e5b9  # SplitMix64
_HASH_MUL_4: int = 0x94d049bb133111eb  # SplitMix64

# 64-bit mask
_MASK_64: int = 0xFFFFFFFFFFFFFFFF

# Default configuration
_DEFAULT_SIZE_MB: float = 1.0
_DEFAULT_NUM_HASHES: int = 7
_MIN_SIZE_BITS: int = 64 * 1024 * 8       # 64 KB
_MAX_SIZE_BITS: int = 16 * 1024 * 1024 * 8  # 16 MB
_CHUNK_SIZE: int = 1024 * 1024  # 1 MB chunked zeroing

# First bytes of a saved filter. Change them whenever operand_key or the way it
# is combined with the context changes: bits set for old keys mean nothing for
# new ones and would only make new instructions look like duplicates.
_FILE_MAGIC: bytes = b"DFBLOOM2"


# =============================================================================
# Helper functions
# =============================================================================

def _fnv1a_hash(s: str) -> int:
    """FNV-1a string hash, returns 64-bit integer"""
    h = _FNV_OFFSET
    for byte in s.encode('utf-8'):
        h ^= byte
        h = (h * _FNV_PRIME) & _MASK_64
    return h


def operand_key(literals: Iterable[str], values: Iterable[int]) -> int:
    """
    64-bit key for the inputs of one instruction

    Two instructions with the same opcode get the same key only if every input
    is the same. The key has to be a hash of all of them: XORing the values
    maps different operands to one key (2 and 0, 0 and 1), and leaving out an
    input makes instructions that differ only there look like duplicates.

    Python's hash() is no option, because its result changes from process to
    process while the Bloom Filter is shared by the workers and kept on disk.

    Args:
        literals: Operands in the instruction text (immediate, offset, CSR name, ...)
        values: Values the instruction reads (registers, CSR, memory), in operand order

    Returns:
        64-bit integer
    """
    data = repr((tuple(literals), tuple(values))).encode()
    return int.from_bytes(hashlib.blake2b(data, digest_size=8).digest(), "little")


# =============================================================================
# Core class
# =============================================================================

class XORCache:
    """
    Shared memory-based Bloom Filter deduplicator

    Bloom Filter characteristics:
    - False positives: May occur (judged duplicate but actually not) → Some regeneration
    - False negatives: Never occur (judged unique is definitely unique) → Guarantees diversity

    Deduplication granularity:
    - Each (opcode, key) combination is independently checked
    - Different opcodes are naturally non-duplicate: add:100 and sub:100 both accepted
    - Same opcode checks the key: add:100 and add:100 judged as duplicate
    """

    def __init__(
        self,
        size_mb: float = _DEFAULT_SIZE_MB,
        num_hashes: int = _DEFAULT_NUM_HASHES,
        name: Optional[str] = None
    ):
        """
        Initialize XOR cache

        Args:
            size_mb: Bloom Filter size in MB, default 1MB
            num_hashes: Number of hash functions, default 7
            name: Shared memory name, auto-generated by default
        """
        self._size_bits = int(size_mb * 8_000_000)
        self._size_bytes = (self._size_bits + 7) // 8
        self._num_hashes = num_hashes
        self._name = name or f"xor_bloom_{os.getpid()}"

        self._shm: Optional[shared_memory.SharedMemory] = None
        self._buffer: Optional[memoryview] = None
        self._is_owner = False

        # Opcode hash cache to avoid repeated computation
        self._opcode_cache: Dict[str, int] = {}

    @classmethod
    def create_for_workload(
        cls,
        num_seeds: int,
        instrs_per_seed: int,
        false_positive_rate: float = 0.001,
        safety_factor: float = 1.5,
        name: Optional[str] = None
    ) -> 'XORCache':
        """
        Create optimally-sized cache based on workload

        Uses Bloom Filter optimal parameter formulas:
        - Size (bits): m = -n * ln(p) / (ln(2))^2
        - Number of hashes: k = (m/n) * ln(2)

        Args:
            num_seeds: Number of seed files
            instrs_per_seed: Number of instructions per seed
            false_positive_rate: Target false positive rate, default 1%
            safety_factor: Safety multiplier, default 1.5x
            name: Shared memory name

        Returns:
            Configured XORCache instance
        """
        expected_elements = int(num_seeds * instrs_per_seed * safety_factor)
        if expected_elements <= 0:
            expected_elements = 10000

        # Calculate optimal size
        ln2_squared = math.log(2) ** 2
        bits_needed = -expected_elements * math.log(false_positive_rate) / ln2_squared
        size_bits = max(_MIN_SIZE_BITS, min(int(bits_needed), _MAX_SIZE_BITS))

        # Calculate optimal number of hashes
        optimal_k = (size_bits / expected_elements) * math.log(2)
        num_hashes = max(3, min(int(optimal_k + 0.5), 10))

        # Create instance
        instance = cls.__new__(cls)
        instance._size_bits = size_bits
        instance._size_bytes = (size_bits + 7) // 8
        instance._num_hashes = num_hashes
        instance._name = name or f"xor_bloom_{os.getpid()}"
        instance._shm = None
        instance._buffer = None
        instance._is_owner = False
        instance._opcode_cache = {}

        return instance

    # -------------------------------------------------------------------------
    # Core API
    # -------------------------------------------------------------------------

    def check_and_add(self, opcode: str, xor_value: int) -> bool:
        """
        Check if (opcode, xor_value) is unique, add if unique

        Args:
            opcode: Instruction opcode (e.g. "add", "sub")
            xor_value: Key of the instruction's inputs (operand_key)

        Returns:
            True: New combination, added
            False: Possible duplicate (false positive or true duplicate)
        """
        if self._buffer is None:
            return True  # Not initialized, allow all

        positions = self._hash_positions(opcode, xor_value)

        # Check if all bits are already set
        for pos in positions:
            byte_idx = pos // 8
            bit_idx = pos % 8
            if not (self._buffer[byte_idx] & (1 << bit_idx)):
                # At least one bit is 0, definitely new
                self._set_bits(positions)
                return True

        # All bits are 1, may exist
        return False

    # -------------------------------------------------------------------------
    # Serialization/Deserialization (multi-process support)
    # -------------------------------------------------------------------------

    def get_state_for_worker(self) -> Dict[str, Any]:
        """
        Get serializable state for passing to worker process

        Returns:
            Dictionary containing information needed to reconstruct instance
        """
        return {
            'name': self._name,
            'size_bits': self._size_bits,
            'size_bytes': self._size_bytes,
            'num_hashes': self._num_hashes,
            'shm_name': self._shm.name if self._shm else self._name,
        }

    @classmethod
    def from_worker_state(cls, state: Dict[str, Any]) -> 'XORCache':
        """
        Restore instance from serialized state (called by worker process)

        Args:
            state: State dictionary returned by get_state_for_worker()

        Returns:
            XORCache instance attached to shared memory
        """
        instance = cls.__new__(cls)
        instance._name = state['name']
        instance._size_bits = state['size_bits']
        instance._size_bytes = state['size_bytes']
        instance._num_hashes = state['num_hashes']
        instance._opcode_cache = {}
        instance._is_owner = False

        # Attach to existing shared memory
        instance._shm = shared_memory.SharedMemory(name=state['shm_name'])
        instance._buffer = memoryview(instance._shm.buf)

        return instance

    # -------------------------------------------------------------------------
    # Persistence
    # -------------------------------------------------------------------------

    def save(self, filepath: str) -> None:
        """
        Save Bloom Filter to file

        For incremental fuzzing, maintains deduplication state across runs
        Note: Only supports restoring cache of same size

        Args:
            filepath: Save path
        """
        if self._buffer is None:
            raise RuntimeError("Cache not initialized, cannot save")

        with open(filepath, 'wb') as f:
            # Write metadata
            import struct
            header = struct.pack('<QII',
                                 self._size_bits,
                                 self._size_bytes,
                                 self._num_hashes)
            f.write(_FILE_MAGIC)
            f.write(header)
            # Write bitmap data
            f.write(bytes(self._buffer))

    def load(self, filepath: str) -> None:
        """
        Load Bloom Filter from file

        Note:
        - Overwrites current bitmap data
        - Requires file size to match current instance size
        - Raises ValueError if size mismatch
        - Ignores a file whose keys were computed by an older version

        Args:
            filepath: File path
        """
        if self._buffer is None:
            raise RuntimeError("Cache not initialized, cannot load")

        if not os.path.exists(filepath):
            return

        with open(filepath, 'rb') as f:
            import struct
            if f.read(len(_FILE_MAGIC)) != _FILE_MAGIC:
                print(f"# {filepath} comes from a version with other keys, starting with an empty XOR cache")
                return
            header = f.read(16)
            size_bits, size_bytes, num_hashes = struct.unpack('<QII', header)

            # Verify compatibility
            if size_bytes != self._size_bytes:
                raise ValueError(
                    f"Size mismatch: file has {size_bytes} bytes, "
                    f"cache has {self._size_bytes} bytes"
                )

            # Load bitmap data
            data = f.read(self._size_bytes)
            self._buffer[:len(data)] = data

    # -------------------------------------------------------------------------
    # Lifecycle management
    # -------------------------------------------------------------------------

    def create(self) -> None:
        """
        Create shared memory region (only called by master process)

        Allocates shared memory and initializes all bits to 0
        Worker processes should use from_worker_state() instead
        """
        # Clean up potentially existing shared memory with same name
        try:
            existing = shared_memory.SharedMemory(name=self._name)
            existing.close()
            existing.unlink()
        except FileNotFoundError:
            pass

        self._shm = shared_memory.SharedMemory(
            name=self._name,
            create=True,
            size=self._size_bytes
        )
        self._buffer = memoryview(self._shm.buf)
        self._is_owner = True

        # Efficient chunked zeroing
        self._zero_memory()

    def cleanup(self) -> None:
        """
        Clean up shared memory resources (only owner should call)

        Releases shared memory, worker processes should not call this method
        """
        try:
            if self._buffer:
                self._buffer.release()
                self._buffer = None
            if self._shm:
                self._shm.close()
                if self._is_owner:
                    self._shm.unlink()
                self._shm = None
        except Exception:
            pass

    def close(self) -> None:
        """Alias of cleanup(), maintains backward compatibility"""
        self.cleanup()

    def __enter__(self) -> 'XORCache':
        """Context manager entry"""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        """Context manager exit, ensures resource cleanup"""
        self.cleanup()
        return False

    def __del__(self):
        """Close shared memory connection on destruction"""
        try:
            if self._shm:
                self._shm.close()
        except Exception:
            pass

    # -------------------------------------------------------------------------
    # Internal methods
    # -------------------------------------------------------------------------

    def _get_opcode_hash(self, opcode: str) -> int:
        """Get cached hash value of opcode"""
        if opcode not in self._opcode_cache:
            self._opcode_cache[opcode] = _fnv1a_hash(opcode)
        return self._opcode_cache[opcode]

    def _hash_positions(self, opcode: str, value: int) -> list:
        """
        Calculate k positions in bitmap for (opcode, value)

        Uses double hashing trick: only compute h1, h2, generate k positions via linear combination
        """
        # Get cached opcode hash
        opcode_hash = self._get_opcode_hash(opcode)

        # Mix opcode and value
        combined = opcode_hash ^ ((value * _HASH_MUL_1) & _MASK_64)

        # Generate h1 (SplitMix64 style)
        h1 = combined
        h1 = ((h1 ^ (h1 >> 33)) * _HASH_MUL_3) & _MASK_64
        h1 = ((h1 ^ (h1 >> 29)) * _HASH_MUL_4) & _MASK_64
        h1 = (h1 ^ (h1 >> 32)) & _MASK_64

        # Generate h2
        h2 = combined
        h2 = ((h2 ^ (h2 >> 31)) * _HASH_MUL_2) & _MASK_64
        h2 = ((h2 ^ (h2 >> 27)) * _HASH_MUL_1) & _MASK_64
        h2 = (h2 ^ (h2 >> 33)) & _MASK_64

        # Double hashing formula: pos[i] = (h1 + i * h2) mod m
        return [(h1 + i * h2) % self._size_bits for i in range(self._num_hashes)]

    def _set_bits(self, positions: list) -> None:
        """Set all bits at specified positions"""
        for pos in positions:
            byte_idx = pos // 8
            bit_idx = pos % 8
            self._buffer[byte_idx] |= (1 << bit_idx)

    def _zero_memory(self) -> None:
        """Efficiently zero shared memory in chunks"""
        zeros = b'\x00' * min(_CHUNK_SIZE, self._size_bytes)
        for i in range(0, self._size_bytes, _CHUNK_SIZE):
            end = min(i + _CHUNK_SIZE, self._size_bytes)
            self._shm.buf[i:end] = zeros[:end - i]

    # -------------------------------------------------------------------------
    # Property accessors
    # -------------------------------------------------------------------------

    @property
    def name(self) -> str:
        """Shared memory name"""
        return self._name

    @property
    def is_owner(self) -> bool:
        """Whether this is the owner (creator)"""
        return self._is_owner

    @property
    def size_bits(self) -> int:
        """Bloom Filter size in bits"""
        return self._size_bits

    @property
    def size_kb(self) -> float:
        """Bloom Filter size in KB"""
        return self._size_bytes / 1024

    @property
    def size_mb(self) -> float:
        """Bloom Filter size in MB"""
        return self._size_bytes / 1024 / 1024

    @property
    def num_hashes(self) -> int:
        """Number of hash functions"""
        return self._num_hashes
