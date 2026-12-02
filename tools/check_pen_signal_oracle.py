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

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import pen_hasta_prototype as hp
from tools.check_pen_pressure_oracle import (
    BANK, CONFIG, RESULT, STATE, WINDOW, WindowsPenOracle, compare,
)


def bits(value: int, width: int) -> bytes:
    return bytes((value >> shift) & 1 for shift in range(width - 1, -1, -1))


class WindowsSignalOracle(WindowsPenOracle):
    def __init__(self, dll: Path):
        from unicorn import UC_HOOK_CODE

        super().__init__(dll)
        pow_thunk = self.base + 0x7EB1D0
        self.cpu.hook_add(UC_HOOK_CODE, self.ucrt_pow, begin=pow_thunk, end=pow_thunk)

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
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
