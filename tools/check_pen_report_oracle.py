#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Compare the pen report formatter against the exact Windows processor."""
from __future__ import annotations

import argparse
import math
from pathlib import Path
import random
import struct
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.check_pen_pressure_oracle import BANK, CONFIG, STATE, TEMP, WINDOW, WindowsPenOracle, compare
from tools.pen_hasta_prototype import PenReport, prepare_pen_report


class WindowsReportOracle(WindowsPenOracle):
    def __init__(self, dll: Path):
        from unicorn import UC_HOOK_CODE

        super().__init__(dll)
        for rva, function in ((0x7EB2C0, math.tan), (0x7EB224, math.cos),
                              (0x7EB218, math.sin), (0x7EB2B4, math.atan), (0x5F480, None)):
            self.cpu.hook_add(UC_HOOK_CODE, self.platform_call, user_data=function,
                              begin=self.base + rva, end=self.base + rva)

    def platform_call(self, cpu, _address, _size, function):
        # Supply the UCRT math imports and the pointer normally held in TLS.
        if function is None:
            cpu.reg_write(self.reg.UC_ARM64_REG_X0, CONFIG)
        else:
            register = self.reg.UC_ARM64_REG_D0
            value, = struct.unpack("<d", struct.pack("<Q", cpu.reg_read(register)))
            encoded, = struct.unpack("<Q", struct.pack("<d", function(value)))
            cpu.reg_write(register, encoded)
        cpu.reg_write(self.reg.UC_ARM64_REG_PC, cpu.reg_read(self.reg.UC_ARM64_REG_LR))

    def report(self, coordinates: tuple[int, int], pressure: int, polar_tilt: tuple[int, int],
               flags: int, scan: int, previous: int, *, swap_tilt_axes: bool,
               orientation: tuple[bool, bool, bool] | None,
               axis_maxima: tuple[int, int]) -> tuple[PenReport, int]:
        last_scan_time = self.base + 0x915DD4
        self.cpu.mem_write(last_scan_time, struct.pack("<I", previous))
        self.cpu.mem_write(CONFIG, struct.pack("<Q", TEMP))
        self.cpu.mem_write(TEMP + 72, bytes((swap_tilt_axes,)))
        self.cpu.mem_write(TEMP + 0x100, bytes(orientation or (0, 0, 0)))
        self.cpu.mem_write(STATE + 368, struct.pack("<II", *axis_maxima))
        self.cpu.mem_write(STATE + 480, struct.pack("<3Q", TEMP + 0x100, TEMP + 0x101, TEMP + 0x102))
        self.cpu.mem_write(WINDOW, struct.pack("<2xBxIIHHH", flags, *coordinates, pressure, *polar_tilt))
        self.cpu.mem_write(BANK, bytes(64))
        self.call(0x6E498, STATE, WINDOW, BANK, scan, int(orientation is not None))
        fields = struct.unpack("<xB2xIIHhhH", self.cpu.mem_read(BANK, 20))
        saved, = struct.unpack("<I", self.cpu.mem_read(last_scan_time, 4))
        return PenReport(*fields), saved


def check_report(oracle: WindowsReportOracle) -> None:
    rng = random.Random(0x0C83)
    for case in range(20000):
        flip_x, flip_y, swap = (bool(rng.getrandbits(1)) for _ in range(3))
        axes = dict(swap_tilt_axes=bool(rng.getrandbits(1)),
                    orientation=(flip_x, flip_y, swap) if case % 3 else None,
                    axis_maxima=(9600, 7200))
        prev = rng.choice((0, 65535, rng.randrange(65536)))
        scan = (prev + rng.choice((-151, -150, -149, -1, 0, 1, rng.randrange(65536)))) & 65535
        tilt = rng.choice((0, 8999, 9000, 65535, rng.randrange(9000), rng.randrange(65536)))
        azimuth = rng.choice((0, 9000, 18000, 27000, 35999, 65535, rng.randrange(36000)))
        coords = (rng.randrange(16000), rng.randrange(12000))
        pressure = rng.choice((0, 4095, 4096, 65535, rng.randrange(4096)))
        fixtures = (coords, pressure, (tilt, azimuth), rng.choice((0, 1, 2, 7)), scan, prev)
        candidate = prepare_pen_report(*fixtures, **axes)
        compare("pen report fields and saved scan time", oracle.report(*fixtures, **axes),
                (candidate, candidate.next_scan_time), (case, fixtures, axes))
    print("Windows pen report formatting: 20,000 cases matched")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dll", type=Path)
    args = parser.parse_args()
    try:
        check_report(WindowsReportOracle(args.dll))
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
