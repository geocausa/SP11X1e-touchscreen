#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Compare native SP11 pen position and digital helpers with a local Windows DLL.

This uses synthetic data and the SHA-256-pinned ARM64 DLL. Optional dependencies
are pefile and unicorn. No capture or physical pen is needed.
"""
from __future__ import annotations

import argparse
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


def bits(value: int, width: int) -> bytes:
    return bytes((value >> shift) & 1 for shift in range(width - 1, -1, -1))


class WindowsSignalOracle(WindowsPenOracle):
    def __init__(self, dll: Path):
        from unicorn import UC_HOOK_CODE

        super().__init__(dll)
        pow_thunk = self.base + 0x7EB1D0
        self.cpu.hook_add(UC_HOOK_CODE, self.ucrt_pow, begin=pow_thunk, end=pow_thunk)
        before_confidence = self.base + 0x240A4
        self.assembled_word = b""
        self.cpu.hook_add(UC_HOOK_CODE, self.read_downlink_word,
                          begin=before_confidence, end=before_confidence)

    def read_double(self, register: int) -> float:
        return struct.unpack("<d", struct.pack("<Q", self.cpu.reg_read(register)))[0]

    def ucrt_pow(self, cpu, _address, _size, _data):
        # Supply the external UCRT math call. The DLL executes the centroid itself.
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
        exponents: tuple[tuple[float, float], tuple[float, float]], mode: int,
    ) -> tuple[float, float]:
        # Supply prepared rows at the entry to the native two-axis interior branch.
        stack = SCRATCH + 0x8000
        self.cpu.mem_write(stack + 0x948, struct.pack("<18I", *rows[0], *rows[1]))
        self.cpu.mem_write(stack + 4048, bytes(centers))
        self.cpu.mem_write(STATE + 8, struct.pack("<Q", CONFIG))
        self.cpu.mem_write(STATE + 228, struct.pack("<i", mode))
        self.cpu.mem_write(CONFIG + 280, struct.pack("<4f", *exponents[0], *exponents[1]))
        self.cpu.reg_write(self.reg.UC_ARM64_REG_X19, STATE)
        self.cpu.reg_write(self.reg.UC_ARM64_REG_W26, peaks[0])
        self.cpu.reg_write(self.reg.UC_ARM64_REG_W27, peaks[1])
        self.cpu.reg_write(self.reg.UC_ARM64_REG_SP, stack)
        after_centroids = self.base + 0x2C45C
        self.cpu.emu_start(self.base + 0x2C3F4, after_centroids, timeout=100000, count=5000)
        if self.cpu.reg_read(self.reg.UC_ARM64_REG_PC) != after_centroids:
            raise RuntimeError("DLL routine did not compute both standard tip centroids")
        return struct.unpack("<2d", self.cpu.mem_read(stack + 3944, 16))

    def scale_panel_position(self, centroid: float, axis: int, scale: float) -> int:
        self.cpu.mem_write(STATE + 248, struct.pack("<Q", CONFIG))
        self.cpu.mem_write(STATE + 560, struct.pack("<I", 1))
        self.cpu.mem_write(CONFIG + 96 + 4 * axis, struct.pack("<f", scale))
        self.cpu.reg_write(self.reg.UC_ARM64_REG_D0, struct.unpack("<Q", struct.pack("<d", centroid))[0])
        self.call(0x2E1C8, STATE, axis, 1, WINDOW, 0)
        return hp.signed_32(self.cpu.reg_read(self.reg.UC_ARM64_REG_W0))

    def init_panel_position_scales(self, project_config: bytes) -> tuple[float, float]:
        # Supply the project pointer and an initialized Windows TLS slot.
        project = SCRATCH + 0x3000
        self.cpu.mem_write(project, project_config)
        self.cpu.mem_write(self.base + 0x909648, struct.pack("<Q", project))
        thread_environment = SCRATCH + 0x1100
        tls_vector = SCRATCH + 0x1200
        tls_slot = SCRATCH + 0x1300
        tls_index, = struct.unpack("<I", self.cpu.mem_read(self.base + 0x9160B8, 4))
        self.cpu.reg_write(self.reg.UC_ARM64_REG_X18, thread_environment)
        self.cpu.mem_write(thread_environment + 88, struct.pack("<Q", tls_vector))
        self.cpu.mem_write(tls_vector + tls_index * 8, struct.pack("<Q", tls_slot))

        self.cpu.reg_write(self.reg.UC_ARM64_REG_X19, STATE)
        self.cpu.reg_write(self.reg.UC_ARM64_REG_X21, self.base + 0x909000)
        before_geometry_init = self.base + 0x6D190
        self.cpu.emu_start(self.base + 0x6D158, before_geometry_init, count=60)
        if self.cpu.reg_read(self.reg.UC_ARM64_REG_PC) != before_geometry_init:
            raise RuntimeError("DLL routine did not select the panel geometry")
        self.call(0x6C6A0, STATE)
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
    args = parser.parse_args()
    try:
        oracle = WindowsSignalOracle(args.dll)
        rng = random.Random(0x0C83)
        check_position(oracle, rng)
        check_digital(oracle, rng)
        check_pen_id(oracle, rng)
        check_downlink_pairs(oracle, rng)
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
