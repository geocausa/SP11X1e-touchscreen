#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Compare the offline SP11 pressure prototype with the exact local ARM64 DLL.

Optional dependencies: pefile and unicorn. Run with an operator-supplied
TouchPenProcessor0C83.dll v26.6.139.0. All inputs to its routines are synthetic.
"""
from __future__ import annotations

import argparse
from hashlib import sha256
from pathlib import Path
import random
import struct
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.pen_hasta_prototype import (
    apply_pressure_curve, calculate_coarse_pressure_index, combine_hybrid_pressure_10bit,
    pressure_symbol_confidence, scale_pressure_internal,
)

DLL_SHA256 = "615a28136f14678298dcd9f009c9295456a9e7ce878717b58d371d343b4c7132"
SCRATCH = 0x40000000
STOP = SCRATCH + 0x1000
STATE = SCRATCH
RESULT = SCRATCH + 0x100
WINDOW = SCRATCH + 0x400
BANK = SCRATCH + 0x800
CONFIG = SCRATCH + 0x5000
DIAGNOSTICS = SCRATCH + 0x2000
TEMP = SCRATCH + 0x3000

# Entry points and internal fields are specific to the SHA-256 above.
CURVE = 0x34CC8
SCALE_PRESSURE = 0x34F60
COARSE_FROM_WINDOW = 0x35710
HYBRID = 0x35498


def f32(value: float) -> float:
    return struct.unpack("<f", struct.pack("<f", value))[0]


class WindowsPenOracle:
    def __init__(self, dll: Path):
        import pefile
        from unicorn import Uc, UC_ARCH_ARM64, UC_MODE_ARM
        from unicorn import arm64_const

        image = dll.read_bytes()
        if sha256(image).hexdigest() != DLL_SHA256:
            raise ValueError("expected the reviewed TouchPenProcessor0C83.dll v26.6.139.0")
        pe = pefile.PE(data=image, fast_load=True)
        self.base = pe.OPTIONAL_HEADER.ImageBase
        self.reg = arm64_const
        self.cpu = Uc(UC_ARCH_ARM64, UC_MODE_ARM)
        self.cpu.mem_map(self.base, (pe.OPTIONAL_HEADER.SizeOfImage + 4095) & ~4095)
        self.cpu.mem_write(self.base, pe.get_memory_mapped_image())
        self.cpu.mem_map(SCRATCH, 0x10000)
        # A zero logging level avoids entering Windows-only ETW callbacks.
        self.cpu.mem_write(self.base + 0x7FDE88, struct.pack("<Q", DIAGNOSTICS))

    def map_ucrt_exports(self, path: Path, names: tuple[str, ...]) -> dict[str, int]:
        import pefile

        image = pefile.PE(str(path))
        if image.FILE_HEADER.Machine != 0xAA64:
            raise ValueError("expected the installed ARM64 ucrtbase.dll")
        exports = getattr(getattr(image, "DIRECTORY_ENTRY_EXPORT", None), "symbols", ())
        base = 0x280000000
        desired = {name.encode("ascii"): name for name in names}
        addresses = {desired[symbol.name]: base + symbol.address for symbol in exports
                     if symbol.name in desired and not symbol.forwarder}
        if set(addresses) != set(names):
            raise ValueError("ucrtbase.dll is missing one or more requested math exports")
        self.cpu.mem_map(base, (image.OPTIONAL_HEADER.SizeOfImage + 4095) & ~4095)
        self.cpu.mem_write(base, image.get_memory_mapped_image(ImageBase=base))
        return addresses

    def call(self, rva: int, *args: int, instruction_limit: int = 5000) -> None:
        registers = (self.reg.UC_ARM64_REG_X0, self.reg.UC_ARM64_REG_X1,
                     self.reg.UC_ARM64_REG_X2, self.reg.UC_ARM64_REG_X3,
                     self.reg.UC_ARM64_REG_X4, self.reg.UC_ARM64_REG_X5,
                     self.reg.UC_ARM64_REG_X6)
        for register, value in zip(registers, args):
            self.cpu.reg_write(register, value)
        self.cpu.reg_write(self.reg.UC_ARM64_REG_LR, STOP)
        self.cpu.reg_write(self.reg.UC_ARM64_REG_SP, SCRATCH + 0x8000)
        self.cpu.emu_start(self.base + rva, STOP, timeout=100000, count=instruction_limit)
        if self.cpu.reg_read(self.reg.UC_ARM64_REG_PC) != STOP:
            raise RuntimeError(f"DLL routine {rva:#x} failed to return")

    def coarse(self, powers: list[int], mask: int, previous: int, bank: int) -> int:
        state = bytearray(80)
        struct.pack_into("<H", state, 52 + 2 * bank, previous)
        struct.pack_into("<Q", state, 64, CONFIG)
        self.cpu.mem_write(STATE, bytes(state))
        self.cpu.mem_write(TEMP, bytes(8))
        self.cpu.mem_write(RESULT, bytes(8))
        self.cpu.mem_write(WINDOW + 52 + 4 * bank, struct.pack("<I", mask))
        self.cpu.mem_write(CONFIG, struct.pack("<4xBB", 0, 5))
        self.cpu.mem_write(BANK, b"".join(struct.pack("<4xI40x", p) for p in powers))
        self.call(COARSE_FROM_WINDOW, STATE, TEMP, WINDOW, BANK, RESULT, bank)
        return struct.unpack("<H", self.cpu.mem_read(RESULT, 2))[0]

    def hybrid(self, coarse: int, bits: list[int], valid: list[bool], digital: bool) -> int:
        return self.refine_correlations(coarse, bits, [10 if flag else 4 for flag in valid], 16.0, digital)

    def refine_correlations(self, coarse: int, bits: list[int], strengths: list[int],
                            threshold: float, digital: bool, *, window_present: bool = True) -> int:
        self.cpu.mem_write(STATE + 64, struct.pack("<Q", CONFIG))
        self.cpu.mem_write(CONFIG, struct.pack("<f", threshold))
        self.cpu.mem_write(RESULT, struct.pack("<H6x", coarse))
        window = bytearray(800)
        struct.pack_into("<6i", window, 672, *strengths)
        window[704:710] = bytes(bits)
        window[774] = digital
        window[776] = window_present
        self.cpu.mem_write(WINDOW, bytes(window))
        self.call(HYBRID, STATE, RESULT, WINDOW)
        return struct.unpack("<H", self.cpu.mem_read(RESULT, 2))[0]

    def curve(self, pressure: int, coefficients: tuple[int, ...]) -> float:
        self.cpu.mem_write(STATE, struct.pack("<Ihhhh", *coefficients))
        self.cpu.reg_write(self.reg.UC_ARM64_REG_S0,
                           struct.unpack("<I", struct.pack("<f", pressure))[0])
        self.call(CURVE, STATE)
        bits = self.cpu.reg_read(self.reg.UC_ARM64_REG_S0)
        return struct.unpack("<f", struct.pack("<I", bits))[0]


    def factory_curve(self) -> tuple[tuple[float, ...], tuple[float, ...]]:
        high = struct.unpack("<5d", self.cpu.mem_read(self.base + 0x34BA0, 40))
        low = struct.unpack("<5d", self.cpu.mem_read(self.base + 0x34BC8, 40))
        return (low[1], low[0], *low[2:]), (high[1], -high[0], high[2], -high[3], high[4])

    def internal_scaled(self, pressure: int, coefficients: tuple[int, ...]) -> int:
        self.cpu.mem_write(STATE + 28, struct.pack("<Ihhhh", *coefficients))
        self.cpu.mem_write(RESULT, struct.pack("<H", pressure))
        if pressure != 0xFFFF:
            self.call(SCALE_PRESSURE, STATE, RESULT)
        native, = struct.unpack("<H", self.cpu.mem_read(RESULT, 2))
        return 0xFFFF if native == 0xFFFF else min(4096, native)


def bit_pattern(value: int) -> list[int]:
    return [(value >> shift) & 1 for shift in range(5, -1, -1)]


def compare(label: str, actual: object, expected: object, inputs: tuple) -> None:
    if actual != expected:
        raise ValueError(f"{label} mismatch for {inputs}: Windows={actual}, prototype={expected}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dll", type=Path)
    args = parser.parse_args()
    try:
        oracle = WindowsPenOracle(args.dll)
        random_source = random.Random(0x0C83)
        windows = [
            [0] * 6, [1] * 6, [0, 150, 0, 240, 0, 0],
            [1719956368, 3361096348, 1911287632, 1401883489, 1790695720, 2808115266],
            [1824080103, 1342036889, 3671979969, 3707617600, 338814949, 2958152468],
            [613930472, 3673590707, 635222754, 1246563169, 1836303941, 1991820600],
        ]
        for limit in (4, 256, 2**16, 2**32):
            windows.extend([random_source.randrange(limit) for _ in range(6)] for _ in range(64))
        for i, powers in enumerate(windows):
            for mask in range(64):
                for bank, previous in enumerate((0, i % 257)):
                    compare("frequency pressure", oracle.coarse(powers, mask, previous, bank),
                            calculate_coarse_pressure_index(powers, mask, previous_index=previous),
                            (powers, mask, previous, bank))
        print(f"Frequency pressure: {len(windows) * 64 * 2} cases matched")

        coarse_values = (0, 1, 7, 8, 15, 16, 31, 32, 127, 128, 247, 254, 255, 256)
        for digital, values in ((False, coarse_values), (True, (0,))):
            for coarse in values:
                for word in range(64):
                    bits = bit_pattern(word)
                    for confidence in range(64):
                        valid = [bool(bit) for bit in bit_pattern(confidence)]
                        compare("digital pressure", oracle.hybrid(coarse, bits, valid, digital),
                                combine_hybrid_pressure_10bit(coarse, bits, valid, digital),
                                (coarse, bits, valid, digital))
        print(f"Hybrid and digital pressure: {(len(coarse_values) + 1) * 64**2} cases matched")

        for case in range(1024):
            strengths = [random_source.choice((-2**31, -16777217, -4, 0, 5, 16777217)) for _ in range(6)]
            square, = struct.unpack("<I", struct.pack("<f", abs(strengths[0]) ** 2))
            threshold, = struct.unpack("<f", struct.pack("<I", max(0, square + case % 5 - 2)))
            digital, present = bool(case & 1), bool(case & 2)
            coarse = 0 if digital else coarse_values[case % len(coarse_values)]
            word = bit_pattern(case % 64)
            valid = pressure_symbol_confidence(strengths, threshold)
            compare("pressure confidence at rounding boundaries",
                    oracle.refine_correlations(coarse, word, strengths, threshold, digital, window_present=present),
                    combine_hybrid_pressure_10bit(coarse, word, valid, digital, digital_window_present=present),
                    (case,))
        print("Pressure confidence: 1,024 rounding boundary cases matched")

        coefficients = ((0, 1, 0, 0, 1), (1, 3, -2, 0, 1), (2, 1, 0, 0, 7),
                        (2, 1, -90, 0, 4), (2, 3, 7, 1, 1), (2, 1, 0, 0, 0))
        for curve in coefficients:
            for pressure in range(1025):
                compare("pressure curve", oracle.curve(pressure, curve),
                        f32(apply_pressure_curve(pressure, *curve)), (pressure, curve))
        print(f"Pressure curve: {len(coefficients) * 1025} cases matched")

        factory = oracle.factory_curve()
        raw_values = (*range(1052), 0xFFFF)
        for curve in coefficients:
            for pressure in raw_values:
                compare("internal scaling", oracle.internal_scaled(pressure, curve),
                        scale_pressure_internal(pressure, curve, factory_curve=factory),
                        (pressure, curve))
        print(f"Internal pressure scaling: {len(coefficients) * len(raw_values)} cases matched")
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
