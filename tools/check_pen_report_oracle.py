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

from tools.check_pen_pressure_oracle import BANK, CONFIG, SCRATCH, STATE, TEMP, WINDOW, WindowsPenOracle, compare
from tools.pen_hasta_prototype import (
    PEN_MODEL_GEOMETRY, SP11_PITCH_X_MM, SP11_PITCH_Y_MM, PenReport,
    calculate_standard_polar_tilt_azimuth, pen_model_class, prepare_pen_report,
)


class WindowsReportOracle(WindowsPenOracle):
    def __init__(self, dll: Path):
        from unicorn import UC_HOOK_CODE

        super().__init__(dll)
        for rva, function in ((0x7EB2C0, math.tan), (0x7EB224, math.cos),
                              (0x7EB218, math.sin), (0x7EB2B4, math.atan),
                              (0x7EB200, math.asin), (0x5F480, None)):
            self.cpu.hook_add(UC_HOOK_CODE, self.platform_call, user_data=function,
                              begin=self.base + rva, end=self.base + rva)
        centroid = self.base + 0x2A7F8
        self.cpu.hook_add(UC_HOOK_CODE, self.use_supplied_centroids, begin=centroid, end=centroid)

    def use_supplied_centroids(self, cpu, _address, _size, _data):
        # The synthetic fixture supplies already computed tip and ring centroids.
        cpu.reg_write(self.reg.UC_ARM64_REG_PC, cpu.reg_read(self.reg.UC_ARM64_REG_LR))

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

    def polar_angles(self, dx: float, dy: float, model: int, flip_x: bool, flip_y: bool) -> tuple[int, int]:
        panel_tuning = SCRATCH + 0x6000
        self.cpu.mem_write(panel_tuning + 1228, struct.pack("<ff", 1.0, 1.0))
        self.cpu.mem_write(STATE + 16, struct.pack("<f", PEN_MODEL_GEOMETRY[pen_model_class(model)][0]))
        self.cpu.mem_write(STATE + 204, bytes((0, 68, 0, 46)))
        self.cpu.mem_write(STATE + 248, struct.pack("<QQ", CONFIG, panel_tuning))
        self.cpu.mem_write(STATE + 604, bytes(2))
        self.cpu.mem_write(STATE + 2352, struct.pack("<dd", 20.0 + dx, 20.0 + dy))
        self.cpu.mem_write(STATE + 2750, bytes((flip_x, flip_y)))
        self.cpu.mem_write(CONFIG + 88, struct.pack("<ff", SP11_PITCH_X_MM, SP11_PITCH_Y_MM))
        self.cpu.mem_write(WINDOW, bytes(2))
        self.cpu.mem_write(BANK + 96, b"\xff" * 4)
        encoded, = struct.unpack("<Q", struct.pack("<d", 20.0))
        self.cpu.reg_write(self.reg.UC_ARM64_REG_D0, encoded)
        self.cpu.reg_write(self.reg.UC_ARM64_REG_D1, encoded)
        self.call(0x2D650, STATE, BANK, WINDOW)
        return struct.unpack("<2H", self.cpu.mem_read(BANK + 96, 4))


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


def check_polar_angles(oracle: WindowsReportOracle) -> None:
    rng = random.Random(0x0C83)
    for case in range(8192):
        dx, dy = (rng.choice((0.0, rng.randrange(-12288, 12289) / 4096.0)) for _ in range(2))
        model = (0, 0x08, 0x10, 0x13)[case % 4]
        flip_x, flip_y = bool(case & 4), bool(case & 8)
        compare("standard polar angles", oracle.polar_angles(dx, dy, model, flip_x, flip_y),
                calculate_standard_polar_tilt_azimuth(dx, dy, model, flip_x=flip_x, flip_y=flip_y),
                (case, dx, dy, model, flip_x, flip_y))
    print("Windows standard polar angles: 8,192 cases matched")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dll", type=Path)
    args = parser.parse_args()
    try:
        oracle = WindowsReportOracle(args.dll)
        check_report(oracle)
        check_polar_angles(oracle)
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
