#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Compare native SP11 pen position and digital helpers with a local Windows DLL.

This uses synthetic data and the SHA-256-pinned ARM64 DLL. Optional dependencies
are pefile and unicorn. No capture or physical pen is needed.
"""
from __future__ import annotations

import argparse
from itertools import product
import math
from pathlib import Path
import random
import struct
import sys
from typing import Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import pen_hasta_prototype as hp
from tools.check_pen_pressure_oracle import (
    BANK, CONFIG, RESULT, SCRATCH, STATE, WINDOW, WindowsPenOracle, compare,
)

POSITION_FRAME = SCRATCH + 0x5800
POSITION_CONFIG = SCRATCH + 0x6800
POSITION_BASELINES = SCRATCH + 0xA000


def bits(value: int, width: int) -> bytes:
    return bytes((value >> shift) & 1 for shift in range(width - 1, -1, -1))


def initialize_panel_position_geometry(oracle: WindowsPenOracle, project_config: bytes, state: int) -> None:
    """Run the native panel selector and geometry initializer with an initialized TLS slot."""
    cpu, reg = oracle.cpu, oracle.reg
    project = SCRATCH + 0x3000
    thread_environment, tls_vector, tls_slot = (SCRATCH + offset for offset in (0x1100, 0x1200, 0x1300))
    cpu.mem_write(project, project_config)
    cpu.mem_write(oracle.base + 0x909648, struct.pack("<Q", project))
    tls_index, = struct.unpack("<I", cpu.mem_read(oracle.base + 0x9160B8, 4))
    cpu.reg_write(reg.UC_ARM64_REG_X18, thread_environment)
    cpu.mem_write(thread_environment + 88, struct.pack("<Q", tls_vector))
    cpu.mem_write(tls_vector + tls_index * 8, struct.pack("<Q", tls_slot))
    cpu.reg_write(reg.UC_ARM64_REG_X19, state)
    cpu.reg_write(reg.UC_ARM64_REG_X21, oracle.base + 0x909000)
    before_geometry_init = oracle.base + 0x6D190
    cpu.emu_start(oracle.base + 0x6D158, before_geometry_init, count=60)
    if cpu.reg_read(reg.UC_ARM64_REG_PC) != before_geometry_init:
        raise RuntimeError("DLL routine did not select the panel geometry")
    oracle.call(0x6C6A0, state)


class WindowsSignalOracle(WindowsPenOracle):
    def __init__(self, dll: Path, ucrt: Path | None = None):
        from unicorn import UC_HOOK_CODE

        super().__init__(dll)
        self.ucrt_pow_entry = self.map_ucrt_pow(ucrt) if ucrt is not None else None
        pow_thunk = self.base + 0x7EB1D0
        self.cpu.hook_add(UC_HOOK_CODE, self.ucrt_pow, begin=pow_thunk, end=pow_thunk)
        before_confidence = self.base + 0x240A4
        self.assembled_word = b""
        self.cpu.hook_add(UC_HOOK_CODE, self.read_downlink_word,
                          begin=before_confidence, end=before_confidence)

    def map_ucrt_pow(self, path: Path) -> int:
        import pefile

        image = pefile.PE(str(path))
        if image.FILE_HEADER.Machine != 0xAA64:
            raise ValueError("expected the installed ARM64 ucrtbase.dll")
        exports = getattr(getattr(image, "DIRECTORY_ENTRY_EXPORT", None), "symbols", ())
        export = next((symbol for symbol in exports
                       if symbol.name == b"pow" and not symbol.forwarder), None)
        if export is None:
            raise ValueError("ucrtbase.dll has no local pow implementation")
        base = 0x280000000
        self.cpu.mem_map(base, (image.OPTIONAL_HEADER.SizeOfImage + 4095) & ~4095)
        self.cpu.mem_write(base, image.get_memory_mapped_image(ImageBase=base))
        return base + export.address

    def read_double(self, register: int) -> float:
        return struct.unpack("<d", struct.pack("<Q", self.cpu.reg_read(register)))[0]

    def ucrt_pow(self, cpu, _address, _size, _data):
        if self.ucrt_pow_entry is not None:
            cpu.reg_write(self.reg.UC_ARM64_REG_PC, self.ucrt_pow_entry)
            return
        # The host pow is the default when the local ARM64 runtime is unavailable.
        power = math.pow(self.read_double(self.reg.UC_ARM64_REG_D0),
                         self.read_double(self.reg.UC_ARM64_REG_D1))
        cpu.reg_write(self.reg.UC_ARM64_REG_D0, struct.unpack("<Q", struct.pack("<d", power))[0])
        cpu.reg_write(self.reg.UC_ARM64_REG_PC, cpu.reg_read(self.reg.UC_ARM64_REG_LR))

    def peak(self, real: list[int], imaginary: list[int], start: int, stop: int) -> tuple[int, int]:
        row = struct.pack("<8x18h4x", *real, *imaginary)
        self.cpu.mem_write(WINDOW, row)
        self.call(0x214D0, RESULT, RESULT + 4, WINDOW, start, stop)
        return struct.unpack("<b3xI", self.cpu.mem_read(RESULT, 8))

    def centroid3(self, powers: list[int], center: int, antenna: int, exponent: float) -> float:
        self.cpu.mem_write(WINDOW, struct.pack("<9I", *powers))
        self.cpu.reg_write(self.reg.UC_ARM64_REG_S0, struct.unpack("<I", struct.pack("<f", exponent))[0])
        self.call(0x2A5F8, STATE, WINDOW, antenna, (center - 4) & 0xFF)
        return self.read_double(self.reg.UC_ARM64_REG_D0)

    def standard_tip_centroids(
        self, rows: Sequence[Sequence[int]], centers: Sequence[int], peaks: Sequence[int],
        mode: int,
    ) -> tuple[float, float]:
        # Supply prepared rows at the entry to the native two-axis standard branch.
        stack = SCRATCH + 0x8000
        self.cpu.mem_write(stack + 0x948, struct.pack("<18I", *rows[0], *rows[1]))
        self.cpu.mem_write(stack + 4048, bytes(centers))
        self.cpu.mem_write(STATE + 228, struct.pack("<i", mode))
        self.cpu.reg_write(self.reg.UC_ARM64_REG_X19, STATE)
        self.cpu.reg_write(self.reg.UC_ARM64_REG_W26, peaks[0])
        self.cpu.reg_write(self.reg.UC_ARM64_REG_W27, peaks[1])
        self.cpu.reg_write(self.reg.UC_ARM64_REG_SP, stack)
        after_centroids = self.base + 0x2C45C
        self.cpu.emu_start(self.base + 0x2C3F4, after_centroids, timeout=100000, count=5000)
        if self.cpu.reg_read(self.reg.UC_ARM64_REG_PC) != after_centroids:
            raise RuntimeError("DLL routine did not compute both standard tip centroids")
        return struct.unpack("<2d", self.cpu.mem_read(stack + 3944, 16))

    def position_baselines(
        self, rows: Sequence[hp.PositionBaseline], selectors: Sequence[int],
        peaks: Sequence[int], centers: Sequence[int], anchors: Sequence[int],
        ranges: tuple[int, int, int, int], flipped_banks: tuple[bool, bool],
    ) -> list[hp.PositionBaseline]:
        region, primary_anchors, primary_keeps = SCRATCH + 0x7000, SCRATCH + 0x7010, SCRATCH + 0x7018
        self.cpu.mem_write(region, struct.pack("<4x4B", *ranges))
        self.cpu.mem_write(primary_anchors, bytes(anchors[:2]))
        self.cpu.mem_write(primary_keeps, b"\x01\x01")
        self.cpu.mem_write(STATE + 568, struct.pack("<Q", region))
        self.cpu.mem_write(STATE + 560, struct.pack("<I", 1))
        self.cpu.mem_write(STATE + 2750, bytes((*flipped_banks, False)))
        self.cpu.mem_write(STATE + 3199, b"\x01")
        self.cpu.mem_write(STATE + 3256, b"\x00")
        self.cpu.mem_write(POSITION_FRAME + 65, b"\x01\x01\x01\x01\x00\x00\x00\x00")
        self.cpu.mem_write(POSITION_FRAME + 689, bytes(selectors))
        self.cpu.mem_write(POSITION_BASELINES + 3662, bytes(anchors[2:]))
        self.cpu.mem_write(POSITION_BASELINES + 3672, bytes(centers))
        row_addresses = []
        for axis, (row, frequency, peak) in enumerate(zip(rows, selectors, peaks)):
            bank_offset = 16 if axis % 2 == 0 else 0
            address = POSITION_BASELINES + (bank_offset + frequency) * 48
            row_addresses.append(address)
            self.cpu.mem_write(address, struct.pack("<8x18h4x", *row.real, *row.imaginary))
            self.cpu.mem_write(address + 46, bytes((peak,)))
            self.cpu.mem_write(POSITION_BASELINES + 1856 + axis * 36, struct.pack("<9I", *row.powers))
            self.cpu.mem_write(POSITION_BASELINES + 2000 + axis * 36, struct.pack("<9I", *row.measured_powers))
        self.call(0x32B00, STATE, POSITION_FRAME, POSITION_BASELINES, primary_anchors, primary_keeps,
                  instruction_limit=10000)
        if self.cpu.reg_read(self.reg.UC_ARM64_REG_W0) != 1:
            raise RuntimeError("DLL routine did not select any baseline rows")
        result = []
        for axis, address in enumerate(row_addresses):
            iq = struct.unpack("<18h", self.cpu.mem_read(address + 8, 36))
            powers = struct.unpack("<9I", self.cpu.mem_read(POSITION_BASELINES + 1856 + axis * 36, 36))
            measured = struct.unpack("<9I", self.cpu.mem_read(POSITION_BASELINES + 2000 + axis * 36, 36))
            result.append(hp.PositionBaseline(iq[:9], iq[9:], powers, measured))
        return result

    def ring_positions(
        self, powers: Sequence[Sequence[int]], measured: Sequence[Sequence[int]],
        peaks: Sequence[int], limits: tuple[int, int, int, int], allow_edge: tuple[bool, bool],
        conditioned: Sequence[Sequence[int]] | None = None,
    ) -> tuple[tuple[float, float], tuple[int, int], bool]:
        stack = SCRATCH + 0x8000
        self.cpu.mem_write(STATE + 204, bytes(limits))
        self.cpu.mem_write(STATE + 3200, b"\x00")
        self.cpu.mem_write(STATE + 0x110, struct.pack("<18I", *powers[0], *powers[1]))
        self.cpu.mem_write(STATE + 0x1A0, struct.pack("<18I", *measured[0], *measured[1]))
        peak_bytes = struct.pack("<2b", *peaks)
        self.cpu.mem_write(POSITION_FRAME + 0x440, peak_bytes)
        self.cpu.mem_write(POSITION_FRAME + 0x442, peak_bytes)
        self.cpu.mem_write(STATE + 0x930, struct.pack("<2d", -1.0, -1.0))
        self.cpu.mem_write(stack, struct.pack("<6Q", STATE + 0x258, STATE + 0x25C,
                                             POSITION_FRAME + 0x440, POSITION_FRAME + 0x442, *allow_edge))
        self.cpu.reg_write(self.reg.UC_ARM64_REG_X7, STATE + 0x25A)
        self.call(0x2D408, STATE, STATE + 0x960, STATE + 0x110, STATE + 0x9F0, STATE + 0x1A0,
                  STATE + 0x930, STATE + 0x25E)
        if conditioned is None:
            coordinates = struct.unpack("<2d", self.cpu.mem_read(STATE + 0x930, 16))
            antennas = struct.unpack("<2b", self.cpu.mem_read(STATE + 0x258, 2))
        else:
            self.cpu.mem_write(STATE + 3200, b"\x00")
            self.cpu.mem_write(stack + 0x900, struct.pack("<18I", *conditioned[0], *conditioned[1]))
            self.cpu.mem_write(stack + 0x990, struct.pack("<18I", *measured[0], *measured[1]))
            self.cpu.mem_write(stack + 48, peak_bytes + bytes(allow_edge) + bytes(2) + peak_bytes)
            self.cpu.mem_write(stack + 0xF78, struct.pack("<2d", -1.0, -1.0))
            self.cpu.reg_write(self.reg.UC_ARM64_REG_X19, STATE)
            self.cpu.reg_write(self.reg.UC_ARM64_REG_D10, struct.unpack("<Q", struct.pack("<d", -1.0))[0])
            end = self.base + 0x2C61C
            self.cpu.emu_start(self.base + 0x2C460, end, timeout=100000, count=5000)
            if self.cpu.reg_read(self.reg.UC_ARM64_REG_PC) != end:
                raise RuntimeError("DLL routine did not select both conditioned ring positions")
            coordinates = struct.unpack("<2d", self.cpu.mem_read(stack + 0xF78, 16))
            antennas = struct.unpack("<2b", self.cpu.mem_read(stack + 0xFD4, 2))
        edge_fit = bool(self.cpu.mem_read(STATE + 3200, 1)[0])
        return coordinates, antennas, edge_fit

    def init_pen_position_model(self, config: bytes, model_id: int) -> int:
        self.cpu.mem_write(POSITION_CONFIG, config)
        self.cpu.mem_write(STATE + 256, struct.pack("<Q", POSITION_CONFIG))
        self.cpu.mem_write(POSITION_FRAME + 712, bytes((model_id,)))
        self.cpu.reg_write(self.reg.UC_ARM64_REG_W9, model_id)
        self.cpu.reg_write(self.reg.UC_ARM64_REG_X20, STATE)
        self.cpu.reg_write(self.reg.UC_ARM64_REG_X21, POSITION_FRAME)
        after_model = self.base + 0x2F218
        self.cpu.emu_start(self.base + 0x2F17C, after_model, timeout=100000, count=100)
        if self.cpu.reg_read(self.reg.UC_ARM64_REG_PC) != after_model:
            raise RuntimeError("DLL routine did not select the pen model tuning")
        return struct.unpack("<I", self.cpu.mem_read(STATE, 4))[0]

    def select_position_state(
        self, banks: tuple[hp.PositionEvidence, hp.PositionEvidence], window_state: int,
        receiver_state: int, signal_valid: bool, ring_available: bool, prefer_ring: bool,
    ) -> tuple[tuple[hp.PositionEvidence, hp.PositionEvidence], tuple[int, int, int]]:
        offsets = (65, 69, 67, 71, 73, 75)
        for axis, bank in enumerate(banks):
            fields = (bank.primary_present, bank.primary_rejected, bank.secondary_present,
                      bank.secondary_rejected, bank.refresh_hold, bank.keep_secondary)
            for offset, value in zip(offsets, fields):
                self.cpu.mem_write(POSITION_FRAME + offset + axis, bytes((value,)))
        self.cpu.mem_write(POSITION_FRAME + 688, bytes((window_state,)))
        self.cpu.mem_write(POSITION_FRAME + 1008, bytes((signal_valid,)))
        self.cpu.mem_write(STATE + 256, struct.pack("<Q", POSITION_CONFIG))
        self.cpu.mem_write(STATE + 3199, bytes((ring_available,)))
        self.cpu.mem_write(POSITION_CONFIG + 1249, bytes((prefer_ring,)))
        self.call(0x34608, STATE, POSITION_FRAME)

        for register, value in (
            (self.reg.UC_ARM64_REG_W10, receiver_state), (self.reg.UC_ARM64_REG_W11, 4),
            (self.reg.UC_ARM64_REG_W19, 1), (self.reg.UC_ARM64_REG_X20, STATE),
            (self.reg.UC_ARM64_REG_X21, POSITION_FRAME), (self.reg.UC_ARM64_REG_X22, STATE + 228),
        ):
            self.cpu.reg_write(register, value)
        after_state = self.base + (0x2F65C if signal_valid and receiver_state in (0, 1, 2, 5) else 0x2F5F8)
        self.cpu.emu_start(self.base + 0x2F538, after_state, timeout=100000, count=100)
        if self.cpu.reg_read(self.reg.UC_ARM64_REG_PC) != after_state:
            raise RuntimeError("DLL routine did not classify the position state")
        state0, state1, mode = struct.unpack("<2B2xI", self.cpu.mem_read(STATE + 224, 8))
        evidence = [hp.PositionEvidence(*(bool(self.cpu.mem_read(POSITION_FRAME + offset + axis, 1)[0])
                                          for offset in offsets)) for axis in range(2)]
        return (evidence[0], evidence[1]), (mode, state0, state1)

    def scale_panel_position(self, centroid: float, axis: int, scale: float) -> int:
        self.cpu.mem_write(STATE + 248, struct.pack("<Q", CONFIG))
        self.cpu.mem_write(STATE + 560, struct.pack("<I", 1))
        self.cpu.mem_write(CONFIG + 96 + 4 * axis, struct.pack("<f", scale))
        self.cpu.reg_write(self.reg.UC_ARM64_REG_D0, struct.unpack("<Q", struct.pack("<d", centroid))[0])
        self.call(0x2E1C8, STATE, axis, 1, WINDOW, 0)
        return hp.signed_32(self.cpu.reg_read(self.reg.UC_ARM64_REG_W0))

    def init_panel_position_scales(self, project_config: bytes) -> tuple[float, float]:
        initialize_panel_position_geometry(self, project_config, STATE)
        return struct.unpack("<2f", self.cpu.mem_read(STATE + 464, 8))

    def centroid_ring(self, amplitudes: list[float], center: int, antenna: int) -> float:
        self.cpu.mem_write(WINDOW, struct.pack("<9d", *amplitudes))
        self.call(0x2A708, STATE, WINDOW, center, antenna)
        return self.read_double(self.reg.UC_ARM64_REG_D0)

    def centroid_hover(self, powers: list[int], antenna: int) -> tuple[float, float]:
        self.cpu.mem_write(STATE + 0x160, struct.pack("<5I16x5I", *powers[:5], *powers[4:]))
        self.cpu.mem_write(WINDOW, bytes((antenna, antenna + 1)))
        self.cpu.mem_write(CONFIG + 6, b"\x01")
        self.call(0x2A900, STATE, RESULT, WINDOW, 0, 1, 5, CONFIG)
        return struct.unpack("<2d", self.cpu.mem_read(RESULT, 16))

    def hamming(self, word: bytes) -> bool:
        self.cpu.mem_write(STATE, bytes(80) + word)
        self.call(0x217F0, STATE, RESULT)
        return self.cpu.reg_read(self.reg.UC_ARM64_REG_X0) == 1

    def crc4(self, packet: bytes) -> bool:
        self.cpu.mem_write(RESULT, packet)
        self.call(0x21678, STATE, RESULT)
        return self.cpu.reg_read(self.reg.UC_ARM64_REG_X0) == 1

    def buttons(self, payload: bytes, cycle: int) -> tuple[int, int]:
        self.cpu.mem_write(STATE + 160, payload)
        self.call(0x22170, STATE, WINDOW, cycle, BANK)
        return struct.unpack("<II", self.cpu.mem_read(WINDOW, 8))

    def read_downlink_word(self, cpu, _address, _size, _data):
        # Validation can clear the assembled word before the original call returns.
        self.assembled_word = bytes(cpu.mem_read(STATE + 80, 16))

    def downlink_pair(
        self, windows: list[tuple[list[int], list[int]]], one_power: int, zero_power: int
    ) -> tuple[bytes, int, int, str]:
        self.cpu.mem_write(STATE, bytes(512))
        self.cpu.mem_write(STATE + 208, struct.pack("<Q", CONFIG))
        self.cpu.mem_write(CONFIG, struct.pack("<HH60x", one_power, zero_power))
        self.assembled_word = b""
        for kind, (bits, strengths) in enumerate(windows, start=6):
            self.cpu.mem_write(WINDOW, struct.pack("<8i8B", *strengths, *bits))
            self.cpu.mem_write(WINDOW + 0x100, struct.pack(
                "<QQBBBxIB7x", WINDOW, WINDOW + 32, 8, kind, 1, 100, 0,
            ))
            self.cpu.mem_write(BANK, bytes(64))
            self.call(0x23E08, STATE, BANK, WINDOW + 0x100)
        weak, upper_weak = self.cpu.mem_read(STATE + 195, 2)
        full_checks, = struct.unpack("<I", self.cpu.mem_read(STATE + 12, 4))
        validity = "invalid"
        if self.cpu.mem_read(BANK + 34, 1)[0]:
            validity = "full" if full_checks else "upper"
        return self.assembled_word, weak, upper_weak, validity

    def pen_id(self, kind: int, payload: bytes, cycle: int) -> int | None:
        if kind == 0x06:
            self.buttons(payload, cycle)
            return None
        self.cpu.mem_write(STATE + 160, payload)
        self.cpu.mem_write(BANK, bytes(64))
        self.call(0x222F8, STATE, kind, cycle, BANK)
        value, valid = struct.unpack("<IB", self.cpu.mem_read(BANK + 28, 5))
        return value if valid else None


def check_position(oracle: WindowsSignalOracle, rng: random.Random) -> None:
    def check_centroid(label: str, actual: float, expected: float, case: int) -> None:
        if not math.isclose(actual, expected, abs_tol=2e-12, rel_tol=1e-12):
            compare(label, actual, expected, (case,))

    for case in range(2000):
        powers = [rng.randrange(2**32) for _ in range(9)] if case % 20 else [123] * 9
        center, antenna = rng.randrange(9), rng.randrange(100)
        exponent = (1.0, 1.25, 2.0, 2.5, 3.0)[case % 5]
        amplitudes = [math.sqrt(power) for power in powers]
        check_centroid("tip centroid", oracle.centroid3(powers, center, antenna, exponent),
                       hp.centroid_3pt_power(powers, center, antenna, exponent), case)
        check_centroid("ring centroid", oracle.centroid_ring(amplitudes, center, antenna),
                       hp.centroid_5pt_ring_sq(amplitudes, center, antenna), case)
        for axis, actual in enumerate(oracle.centroid_hover(powers, antenna)):
            # The prototype uses one invalid sentinel for all position helpers.
            check_centroid("hover centroid", -1.0 if math.isnan(actual) else actual,
                           hp.centroid_5pt_sqrt_hover(powers, 2 + 4 * axis, antenna + axis), case)

    components = [[0] * 9, [-32768] * 9, [32767] * 9, list(range(-4, 5))]
    components += [[rng.randint(-32768, 32767) for _ in range(9)] for _ in range(96)]
    for real, imaginary in zip(components, reversed(components)):
        for start in range(10):
            for stop in range(start, 10):
                compare("DFT peak", oracle.peak(real, imaginary, start, stop),
                        hp.find_dft_peak(real, imaginary, start, stop), (real, imaginary, start, stop))
    print("Position: 8,000 centroid and 5,500 complex peak cases matched")


def compare_ring_position(
    oracle: WindowsSignalOracle, powers: Sequence[Sequence[int]], measured: Sequence[Sequence[int]],
    peaks: Sequence[int], bounds: tuple[int, int, int, int], edge: tuple[bool, bool],
    case: int, conditioned: Sequence[Sequence[int]] | None = None,
) -> tuple[hp.RingPosition, hp.RingPosition]:
    native, antennas, edge_fit = oracle.ring_positions(powers, measured, peaks, bounds, edge, conditioned)
    search = powers if conditioned is None else conditioned
    expected = [hp.estimate_ring_position(
        search[bank], [math.sqrt(p) for p in powers[bank]], [math.sqrt(p) for p in measured[bank]],
        peaks[bank], (bounds[2 * bank], bounds[2 * bank + 1]), allow_edge_fit=any(edge),
    ) for bank in range(2)]
    inputs = (case, peaks, bounds, edge, conditioned is not None)
    compare("ring center antennas", antennas, tuple(position.antenna for position in expected), inputs)
    compare("ring edge fit", edge_fit, any(position.measured_fit for position in expected), inputs)
    for bank, position in enumerate(expected):
        if not math.isclose(native[bank], position.centroid, abs_tol=2e-12, rel_tol=1e-12):
            compare("ring centroid after center selection", native[bank], position.centroid, (*inputs, bank))
    return expected[0], expected[1]


def check_ring_position(oracle: WindowsSignalOracle, rng: random.Random) -> None:
    for case in range(1024):
        ranges = (case % 5, 67 - case % 6, case % 4, 45 - case % 5)
        peaks = [rng.choice((low, high, rng.randint(low, high)))
                 for low, high in ((ranges[0], ranges[1]), (ranges[2], ranges[3]))]
        edge = bool(case & 1), bool(case & 2)
        rows = [[rng.randrange(2**32) for _ in range(9)] for _ in range(4)]
        if case % 16 == 0:
            rows[0] = [case] * 9
        if case % 7 == 0:
            rows[3] = [0] * 9
        measured = [[power if ranges[2 * bank] <= peaks[bank] + i - 4 <= ranges[2 * bank + 1] else 0
                     for i, power in enumerate(rows[bank])] for bank in range(2)]
        compare_ring_position(oracle, rows[:2], measured, peaks, ranges, edge, case)
        compare_ring_position(oracle, rows[:2], measured, peaks, ranges, edge, case, rows[2:])
    print("Ring position: 1,024 initial and 1,024 conditioned two-bank cases matched")


def check_provisional_ring_position(oracle: WindowsSignalOracle) -> None:
    """Compare the two-bank estimate that runs before the conditioned fit."""
    cpu = oracle.cpu
    raw_banks = SCRATCH + 0x9000
    rng = random.Random(0x2B9C8)
    accepted = 0
    for case in range(2048):
        rows = tuple([rng.getrandbits(32) for _ in range(9)] for _ in range(2))
        if case % 7 == 0:
            rows[case % 2][2:7] = [rng.randrange(2**32)] * 5
        elif case % 11 == 0:
            for row in rows:
                row[2:7] = [65535**2, 65535**2 - 1, 65536**2 - 1, 0, 1]
        first = tuple(rng.randint(-128, 127) for _ in range(2))
        selectors = (2 + case % 5, 9 + case % 5)
        cpu.mem_write(POSITION_FRAME + 689, bytes(selectors))
        for bank, start in enumerate(first):
            offset = (1 - bank) * 0x300 + 48 * selectors[bank] + 44
            cpu.mem_write(raw_banks + offset, struct.pack("<b", start))
        cpu.mem_write(STATE + 344, struct.pack("<18I", *rows[0], *rows[1]))
        cpu.mem_write(STATE + 224, bytes((2, 2)))
        cpu.mem_write(RESULT, bytes(8))
        oracle.call(0x2B9C8, STATE, POSITION_FRAME, RESULT, RESULT + 4, raw_banks)
        expected = hp.estimate_provisional_ring_position(rows, first)
        states = (6, 6) if expected is None else (2, 2)
        compare("provisional ring states", tuple(cpu.mem_read(STATE + 224, 2)), states, (case,))
        compare("provisional ring coordinates", struct.unpack("<2f", cpu.mem_read(RESULT, 8)),
                expected if expected is not None else (0.0, 0.0), (case,))
        accepted += expected is not None
    if not 0 < accepted < 2048:
        raise ValueError("provisional ring fixtures must accept and reject rows")
    print("Provisional ring position: 2,048 prepared two-bank cases matched")


def check_position_tracking(oracle: WindowsSignalOracle, rng: random.Random) -> None:
    valid = hp.PositionEvidence(primary_present=True)
    missing = hp.PositionEvidence()
    for receiver in range(256):
        for signal, ring, prefer, bank0, bank1 in product((False, True), repeat=5):
            banks = (valid if bank0 else missing, valid if bank1 else missing)
            effective, states = oracle.select_position_state(banks, 0, receiver, signal, ring, prefer)
            cases = (receiver, signal, ring, prefer, bank0, bank1)
            compare("unheld position evidence", effective, banks, cases)
            compare("position state", states, hp.select_position_mode(receiver, signal, ring, prefer, banks), cases)
    print("Position mode: all 8,192 prepared state combinations matched")

    tracking = hp.PositionTracking()
    oracle.cpu.mem_write(STATE + 2344, bytes(2))
    for case in range(4096):
        if case % 64 == 0:
            banks = (valid, hp.PositionEvidence(refresh_hold=True))
        elif case % 64 < 35:
            banks = (missing, missing)
        else:
            banks = (hp.PositionEvidence(*(bool(rng.getrandbits(1)) for _ in range(6))),
                     hp.PositionEvidence(*(bool(rng.getrandbits(1)) for _ in range(6))))
        window = (1, 1, 2, 0)[case % 4]
        receiver = rng.randrange(7)
        signal, ring, prefer = (bool(rng.getrandbits(1)) for _ in range(3))
        adjusted = tracking.update(banks, window)
        actual, states = oracle.select_position_state(banks, window, receiver, signal, ring, prefer)
        compare("position evidence carry", actual, adjusted, (case,))
        compare("position hold counters", tuple(oracle.cpu.mem_read(STATE + 2344, 2)), tracking.hold, (case,))
        compare("position modes after carry", states,
                hp.select_position_mode(receiver, signal, ring, prefer, adjusted), (case,))
    print("Position evidence carry: both hold counters, evidence, and states matched on 4,096 sequential frames")


def check_digital(oracle: WindowsSignalOracle, rng: random.Random) -> None:
    accepted = 0
    for value in range(2**16):
        word = bits(value, 16)
        expected = hp.verify_hamming16_11_odd(word, require_overall=False)
        compare("Hamming", oracle.hamming(word), expected, (hex(value),))
        accepted += expected
    print(f"Hamming: all 65,536 words matched ({accepted:,} accepted)")

    for value in (0, 1, 0xFFFFFFFF, *(rng.getrandbits(32) for _ in range(125))):
        for prefix in range(16):
            packet = bits(prefix, 4) + bits(value, 32)
            compare("CRC-4", oracle.crc4(packet), hp.check_crc4_itut(packet), (prefix, value))

    for value in range(64):
        payload = bits(value, 6)
        expected = hp.decode_buttons_payload(payload)
        state, button = oracle.buttons(payload, 100)
        compare("buttons", (state == 1, button == 2, button == 3),
                (expected["none"], expected["barrel"], expected["eraser"]), (value,))
    print("Digital payloads: 2,048 CRC-4 and 64 button cases matched")


def check_pen_id(oracle: WindowsSignalOracle, rng: random.Random) -> None:
    marker = 0x17, bytes([1] * 6)
    button = 0x06, bytes(6)
    sequences = 0
    for value in (0, 0xFFFFFFFF, *(rng.getrandbits(32) for _ in range(62))):
        data = bits(value, 32)
        packet = bytes(hp.compute_crc4_itut(data)) + data
        chunks = [(0x16, packet[index:index + 6]) for index in range(0, 36, 6)]
        bad_crc = [(0x16, bytes([packet[0] ^ 1]) + packet[1:6]), *chunks[1:]]
        cases = [(chunks, None), ([marker, *bad_crc], None),
                 ([marker, marker, *chunks], None), ([marker, *chunks[:2], None, *chunks[2:]], None),
                 ([marker, *chunks[:2], button, *chunks[2:]], value)]
        for pivot in range(6):
            cases.append((chunks[6 - pivot:] + [marker] + chunks[:6 - pivot], value))
        for events, expected in cases:
            oracle.cpu.mem_write(STATE, bytes(512))
            assembler = hp.PenIdAssembler()
            for index, event in enumerate(events):
                if event is None:  # Leave a gap in the transport cycle counter.
                    continue
                cycle = (0xFFFFFFFC + index) & 0xFFFFFFFF
                kind, payload = event
                native = oracle.pen_id(kind, payload, cycle)
                inputs = (value, sequences, cycle)
                compare("pen ID", native, assembler.feed(kind, payload, cycle), inputs)
                compare("pen ID fixture", native, expected if index == len(events) - 1 else None, inputs)
            sequences += 1
    print(f"Pen ID: {sequences} sequences matched")


def check_downlink_pairs(oracle: WindowsSignalOracle, rng: random.Random) -> None:
    for case in range(2048):
        word = hp.encode_hamming16_11_odd(0x06, bits(case % 64, 6))
        if case % 3:
            word[case % 11] ^= 1
        one_power, zero_power = (rng.randrange(65536) for _ in range(2))
        weak_start = rng.randrange(9)
        strengths = []
        for index, bit in enumerate(word):
            minimum = math.isqrt(one_power if bit else zero_power)
            if index < weak_start or case % 2:
                minimum += rng.choice((-1, 0, 1))
            strengths.append(minimum * rng.choice((-1, 1)))
        if case % 64 == 0:
            strengths[case % 16] = -(2**31)

        windows = [([word[i] for i in indices], [strengths[i] for i in indices])
                   for indices in ((15, 14, 13, 12, 7, 6, 5, 4), (11, 10, 9, 8, 3, 2, 1, 0))]
        assembled = hp.deinterleave_downlink_windows(windows[0][0], windows[1][0])
        weak, upper_weak = hp.count_weak_downlink_bits(assembled, strengths, one_power, zero_power)
        validity = hp.classify_downlink_word(assembled, strengths, one_power, zero_power)
        native = oracle.downlink_pair(windows, one_power, zero_power)
        compare("downlink assembly, confidence and button dispatch", native,
                (bytes(assembled), weak, upper_weak, validity), (case, word, strengths))
    print("Downlink: 2,048 paired windows matched through button dispatch")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dll", type=Path)
    parser.add_argument("--ucrt", type=Path, help="local ARM64 Windows ucrtbase.dll for the pow import")
    args = parser.parse_args()
    try:
        oracle = WindowsSignalOracle(args.dll, args.ucrt)
        rng = random.Random(0x0C83)
        check_position(oracle, rng)
        check_ring_position(oracle, rng)
        check_provisional_ring_position(oracle)
        check_position_tracking(oracle, rng)
        check_digital(oracle, rng)
        check_pen_id(oracle, rng)
        check_downlink_pairs(oracle, rng)
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
