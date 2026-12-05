#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Compare the pen report formatter against the exact Windows processor."""
from __future__ import annotations

import argparse
from dataclasses import replace
from itertools import product
import math
from pathlib import Path
import random
import struct
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.check_pen_pressure_oracle import BANK, CONFIG, SCRATCH, STATE, STOP, TEMP, WINDOW, WindowsPenOracle, compare
from tools.check_pen_signal_oracle import WindowsSignalOracle, initialize_panel_position_geometry
from tools.pen_hasta_prototype import (
    PEN_MODEL_GEOMETRY, SP11_PITCH_X_MM, SP11_PITCH_Y_MM, PenReceiverSample, PenReport, PreparedPenSample,
    RingPosition, calculate_standard_polar_tilt_azimuth, pen_model_class, prepare_pen_report,
    prepare_pen_sample, scale_pen_antenna_centroid, standard_tilt_from_ring,
)
from tools.read_pen_tuning import (
    position_panel_geometry, position_report_geometry, read_pen_lifecycle_timing, read_pen_motion_tuning,
    read_position_panel_config, read_position_receiver_config, standard_tilt_margins,
)


class WindowsReportOracle(WindowsPenOracle):
    def __init__(self, dll: Path, ucrt: Path | None = None):
        from unicorn import UC_HOOK_CODE

        super().__init__(dll)
        names = ("tan", "cos", "sin", "atan", "asin", "pow")
        self.ucrt_math = self.map_ucrt_exports(ucrt, names) if ucrt is not None else {}
        for rva, function in ((0x7EB2C0, math.tan), (0x7EB224, math.cos),
                              (0x7EB218, math.sin), (0x7EB2B4, math.atan),
                              (0x7EB200, math.asin), (0x7EB1D0, math.pow), (0x5F480, None)):
            self.cpu.hook_add(UC_HOOK_CODE, self.platform_call, user_data=function,
                              begin=self.base + rva, end=self.base + rva)
        centroid = self.base + 0x2A7F8
        self.use_native_project = False
        self.use_prepared_centroids = False
        self.cpu.hook_add(UC_HOOK_CODE, self.use_supplied_centroids, begin=centroid, end=centroid)
        self.capture_lifecycle = False
        self.lifecycle_motion: bool | None = None
        for rva in (0x11B58, 0x12B68, 0x12D0C, 0x12D1C):
            target = self.base + rva
            self.cpu.hook_add(UC_HOOK_CODE, self.lifecycle_boundary, begin=target, end=target)

    def lifecycle_boundary(self, cpu, address, _size, _data):
        if not self.capture_lifecycle:
            return
        reg = self.reg
        if address == self.base + 0x11B58:
            if self.lifecycle_motion is not None:
                cpu.reg_write(reg.UC_ARM64_REG_W0, self.lifecycle_motion)
                cpu.reg_write(reg.UC_ARM64_REG_PC, cpu.reg_read(reg.UC_ARM64_REG_LR))
        else:
            cpu.reg_write(reg.UC_ARM64_REG_PC, STOP)

    def lifecycle_update(
        self, phase: int, loss: int, suspension: int, timing: tuple[int, ...],
        mode: int, proximity_mode: int, role: int, frame_kind: int, position: int,
        qualifier: int, alternate: bool, proximity: bool, restrict: bool, motion: bool | None,
        *, state: bytearray | None = None, xy: tuple[int, int] = (0, 0),
        adjustment: tuple[int, int] = (0, 0),
    ) -> tuple[int, int, int, bool]:
        """Run native proximity gating and phase transitions through output preparation."""
        lifecycle = bytearray(72) if state is None else state
        struct.pack_into("<QII12xI", lifecycle, 8, CONFIG, loss, suspension, phase)
        self.cpu.mem_write(STATE, bytes(lifecycle))
        self.cpu.mem_write(CONFIG + 32, bytes(timing))
        prepared = bytearray(176)
        struct.pack_into("<ii", prepared, 84, *xy)
        struct.pack_into("<ii", prepared, 100, *adjustment)
        prepared[112:114] = bytes((role, frame_kind))
        struct.pack_into("<I", prepared, 116, mode)
        prepared[125:127] = bytes((qualifier, position))
        prepared[147:149] = bytes((proximity, alternate))
        prepared[160] = restrict
        struct.pack_into("<I", prepared, 164, proximity_mode)
        self.cpu.mem_write(WINDOW, bytes(prepared))
        self.lifecycle_motion = motion
        self.capture_lifecycle = True
        try:
            self.call(0x12980, STATE, BANK, WINDOW, TEMP)
        finally:
            self.capture_lifecycle = False
            self.lifecycle_motion = None
        lifecycle[:] = self.cpu.mem_read(STATE, len(lifecycle))
        losses, suspensions, next_phase = struct.unpack_from("<II12xI", lifecycle, 16)
        present = bool(self.cpu.reg_read(self.reg.UC_ARM64_REG_W23) & 1)
        return next_phase, losses, suspensions, present

    def lifecycle_config(self, panel: bytes) -> bytes:
        """Trace the installed project into the lifecycle initializer."""
        project = SCRATCH + 0x6000
        reg = self.reg
        self.cpu.mem_write(project, panel)
        self.cpu.reg_write(reg.UC_ARM64_REG_X19, STATE)
        self.cpu.reg_write(reg.UC_ARM64_REG_X20, project)
        before_call = self.base + 0x6C544
        self.cpu.emu_start(self.base + 0x6C514, before_call, count=20)
        if self.cpu.reg_read(reg.UC_ARM64_REG_PC) != before_call:
            raise RuntimeError("Windows receiver did not select the lifecycle configuration")
        source = self.cpu.reg_read(reg.UC_ARM64_REG_X3)
        self.call(0x11A38, STATE, WINDOW, source)
        pointer, = struct.unpack("<Q", self.cpu.mem_read(STATE + 8, 8))
        return bytes(self.cpu.mem_read(pointer, 48))

    def lifecycle_timing(self, panel: bytes) -> tuple[int, ...]:
        return tuple(self.lifecycle_config(panel)[32:37])

    def lifecycle_motion_tuning(self, panel: bytes) -> tuple[int, int, int]:
        return struct.unpack_from("<HHI", self.lifecycle_config(panel), 40)

    def use_supplied_centroids(self, cpu, _address, _size, _data):
        # The synthetic fixture supplies already computed tip and ring centroids.
        if self.use_prepared_centroids:
            cpu.reg_write(self.reg.UC_ARM64_REG_PC, cpu.reg_read(self.reg.UC_ARM64_REG_LR))

    def platform_call(self, cpu, _address, _size, function):
        # Supply the UCRT math imports and the pointer normally held in TLS.
        if function is None:
            if self.use_native_project:
                return
            cpu.reg_write(self.reg.UC_ARM64_REG_X0, CONFIG)
        else:
            native = self.ucrt_math.get(function.__name__)
            if native is not None:
                cpu.reg_write(self.reg.UC_ARM64_REG_PC, native)
                return
            register = self.reg.UC_ARM64_REG_D0
            value, = struct.unpack("<d", struct.pack("<Q", cpu.reg_read(register)))
            if function is math.pow:
                exponent, = struct.unpack("<d", struct.pack("<Q", cpu.reg_read(self.reg.UC_ARM64_REG_D1)))
                output = function(value, exponent)
            else:
                output = function(value)
            encoded, = struct.unpack("<Q", struct.pack("<d", output))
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

    def prepare_sample(
        self, sample: PenReceiverSample, previous: PreparedPenSample, report_mode: int,
    ) -> PreparedPenSample:
        self.cpu.mem_write(STATE + 8, struct.pack("<H2B2I3H2x", previous.scan_time, previous.flags,
                                                  previous.status, *previous.coordinates,
                                                  previous.pressure, *previous.polar_tilt))
        source = bytearray(184)
        struct.pack_into("<2i", source, 0, *sample.coordinates)
        struct.pack_into("<H", source, 32, sample.scan_time)
        struct.pack_into("<3H", source, 132, *sample.polar_tilt, sample.pressure)
        struct.pack_into("<IBB2xI", source, 148, sample.button, sample.contact_state, sample.status,
                         sample.sample_kind)
        struct.pack_into("<I", source, 180, sample.eraser_switch)
        self.cpu.mem_write(WINDOW, bytes(source))
        self.cpu.mem_write(BANK, bytes(20))
        self.call(0xF610, STATE, report_mode, BANK, WINDOW)
        scan, flags, status, x, y, pressure, tilt, azimuth = struct.unpack(
            "<H2B2I3H", self.cpu.mem_read(BANK, 18),
        )
        return PreparedPenSample((x, y), pressure, (tilt, azimuth), scan, flags, status)

    def polar_angles(self, dx: float, dy: float, model: int, flip_x: bool, flip_y: bool,
                     pitch: tuple[float, float] = (SP11_PITCH_X_MM, SP11_PITCH_Y_MM)) -> tuple[int, int]:
        panel_tuning = SCRATCH + 0x6000
        self.cpu.mem_write(panel_tuning + 1228, struct.pack("<ff", 1.0, 1.0))
        self.cpu.mem_write(STATE + 16, struct.pack("<f", PEN_MODEL_GEOMETRY[pen_model_class(model)][0]))
        self.cpu.mem_write(STATE + 204, bytes((0, 68, 0, 46)))
        self.cpu.mem_write(STATE + 248, struct.pack("<QQ", CONFIG, panel_tuning))
        self.cpu.mem_write(STATE + 604, bytes(2))
        self.cpu.mem_write(STATE + 2352, struct.pack("<dd", 20.0 + dx, 20.0 + dy))
        self.cpu.mem_write(STATE + 2750, bytes((flip_x, flip_y)))
        self.cpu.mem_write(CONFIG + 88, struct.pack("<2f", *pitch))
        self.cpu.mem_write(WINDOW, bytes(2))
        self.cpu.mem_write(BANK + 96, b"\xff" * 4)
        encoded, = struct.unpack("<Q", struct.pack("<d", 20.0))
        self.cpu.reg_write(self.reg.UC_ARM64_REG_D0, encoded)
        self.cpu.reg_write(self.reg.UC_ARM64_REG_D1, encoded)
        self.use_prepared_centroids = True
        try:
            self.call(0x2D650, STATE, BANK, WINDOW)
        finally:
            self.use_prepared_centroids = False
        return struct.unpack("<2H", self.cpu.mem_read(BANK + 96, 4))

    def tilt_from_ring(
        self, tip: tuple[float, float], rings: tuple[RingPosition, RingPosition],
        powers: tuple[list[int], list[int]], ranges: tuple[tuple[int, int], tuple[int, int]],
        receiver_config: bytes, pitch: tuple[float, float], model: int, flip_x: bool, flip_y: bool,
    ) -> tuple[int, int]:
        panel_tuning = SCRATCH + 0x6000
        self.cpu.mem_write(panel_tuning, receiver_config)
        self.cpu.mem_write(STATE + 248, struct.pack("<QQ", CONFIG, panel_tuning))
        self.cpu.mem_write(STATE + 16, struct.pack("<f", PEN_MODEL_GEOMETRY[pen_model_class(model)][0]))
        self.cpu.mem_write(STATE + 204, bytes((*ranges[0], *ranges[1])))
        shifts = tuple(ring.center - 4 for ring in rings)
        self.cpu.mem_write(STATE + 604, struct.pack("<2b", *shifts))
        self.cpu.mem_write(WINDOW, struct.pack("<2b", *(ring.antenna - shift for ring, shift in zip(rings, shifts))))
        self.cpu.mem_write(STATE + 0x110, struct.pack("<18I", *powers[0], *powers[1]))
        self.cpu.mem_write(STATE + 0x960, struct.pack("<18d", *(math.sqrt(p) for row in powers for p in row)))
        self.cpu.mem_write(STATE + 2352, struct.pack("<2d", -1.0, -1.0))
        self.cpu.mem_write(STATE + 2750, bytes((flip_x, flip_y)))
        self.cpu.mem_write(CONFIG + 88, struct.pack("<2f", *pitch))
        self.cpu.mem_write(BANK + 96, b"\xff" * 4)
        for register, value in zip((self.reg.UC_ARM64_REG_D0, self.reg.UC_ARM64_REG_D1), tip):
            self.cpu.reg_write(register, struct.unpack("<Q", struct.pack("<d", value))[0])
        self.call(0x2D650, STATE, BANK, WINDOW)
        return struct.unpack("<2H", self.cpu.mem_read(BANK + 96, 4))


def check_prepared_sample_reports(oracle: WindowsReportOracle) -> None:
    rng = random.Random(0x0C83)
    flags = set()
    previous = PreparedPenSample((12, 24), 96, (152, 542), 65534, 3, 1)
    cases = product(range(6), range(4), range(5), (0, 1, 2), range(4))
    for case, (kind, contact, button, erase, mode) in enumerate(cases):
        axes = (rng.randrange(-1200, 16000), rng.randrange(-900, 12000))
        tilt = (0xFFFF if case % 7 == 0 else rng.randrange(9000), rng.randrange(36000))
        sample = PenReceiverSample(axes, rng.randrange(65536), tilt, rng.randrange(65536),
                                   kind, contact, button, erase, rng.randrange(256))
        native = oracle.prepare_sample(sample, previous, mode)
        expected = prepare_pen_sample(sample, previous, mode)
        compare("prepared pen report input", native, expected, (case, sample, mode))
        native_report, scan = oracle.report(native.coordinates, native.pressure, native.polar_tilt,
                                            native.flags, native.scan_time, previous.scan_time,
                                            swap_tilt_axes=False, orientation=None, axis_maxima=(0, 0))
        report = prepare_pen_report(expected.coordinates, expected.pressure, expected.polar_tilt,
                                    expected.flags, expected.scan_time, previous.scan_time)
        compare("assembled pen report", (native_report, scan), (report, report.next_scan_time), (case, sample, mode))
        flags.add(native.flags)
        previous = expected
    compare("prepared flag combinations", flags, {0, 1, 3, 5, 7, 9, 17, 25}, ())
    print("Windows prepared pen samples and formatted reports: 1,440 cases matched")


def check_report(oracle: WindowsReportOracle) -> None:
    rng = random.Random(0x0C83)
    cardinal_rounding_differences = 0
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
        actual, saved = oracle.report(*fixtures, **axes)
        if (oracle.ucrt_math and azimuth in (0, 9000, 18000, 27000)
                and saved == candidate.next_scan_time
                and replace(actual, x_tilt=candidate.x_tilt, y_tilt=candidate.y_tilt) == candidate
                and max(abs(actual.x_tilt - candidate.x_tilt), abs(actual.y_tilt - candidate.y_tilt)) == 1):
            cardinal_rounding_differences += 1
        else:
            compare("pen report fields and saved scan time", (actual, saved),
                    (candidate, candidate.next_scan_time), (case, fixtures, axes))
    print(f"Windows pen report formatting: {20000 - cardinal_rounding_differences:,} exact; "
          f"{cardinal_rounding_differences:,} cardinal Cartesian differences of one centidegree")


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


def check_tilt_from_ring(oracle: WindowsReportOracle, signal: WindowsSignalOracle, dll: Path) -> None:
    receiver = read_position_receiver_config(dll)
    panel = read_position_panel_config(dll)
    geometry = position_panel_geometry(panel)
    signal.init_panel_position_scales(panel)
    pitch = tuple(scale / 100 for scale in geometry.scales())
    native_pitch = struct.unpack("<2f", signal.cpu.mem_read(STATE + 456, 8))
    compare("installed tilt antenna pitches", struct.pack("<2f", *native_pitch), struct.pack("<2f", *pitch), ())
    margins = standard_tilt_margins(receiver)
    for model in (0, 8, 0x10, 0x13):
        signal.init_pen_position_model(receiver, model)
        compare("installed model inverse pen length", bytes(signal.cpu.mem_read(STATE + 16, 4)),
                struct.pack("<f", PEN_MODEL_GEOMETRY[pen_model_class(model)][0]), (model,))
    rng = random.Random(0x0C83)
    accepted = 0
    for case in range(4096):
        limits = ((2, geometry.antenna_counts[0] - 4), (3, geometry.antenna_counts[1] - 5))
        ring0, ring1 = (RingPosition(rng.randrange(1, 8),
                                     rng.choice((low, low + 1, high - 1, high, rng.randint(low, high))),
                                     -1.0, False) for low, high in limits)
        rings = (ring0, ring1)
        tip = tuple(ring.antenna + rng.randrange(-512, 513) / 256.0 for ring in rings)
        powers = ([rng.randrange(2**32) for _ in range(9)], [rng.randrange(2**32) for _ in range(9)])
        model = (0, 8, 0x10, 0x13)[case % 4]
        flip_x, flip_y = bool(case & 4), bool(case & 8)
        native = oracle.tilt_from_ring(tip, rings, powers, limits, receiver, native_pitch, model, flip_x, flip_y)
        expected = standard_tilt_from_ring(tip, rings, powers, limits, margins, pitch, model,
                                           flip_x=flip_x, flip_y=flip_y)
        compare("tilt from ring refit and margins", native, expected, (case, tip, rings, model))
        accepted += native[0] != 0xFFFF
    if not 0 < accepted < 4096:
        raise ValueError("ring tilt fixtures must include both accepted and rejected angles")
    print(f"Windows tilt from ring refit and margins: 4,096 cases matched ({accepted:,} accepted)")


def check_installed_panel_report(oracle: WindowsReportOracle, signal: WindowsSignalOracle, dll: Path) -> None:
    """Follow prepared centroids through scaling and the installed single-panel host report path."""
    project = read_position_panel_config(dll)
    panel = position_panel_geometry(project)
    geometry = position_report_geometry(project)
    cpu, reg = oracle.cpu, oracle.reg
    manager, host_context = SCRATCH + 0xA000, SCRATCH + 0x2600
    initialize_panel_position_geometry(oracle, project, manager)
    oracle.use_native_project = True
    oracle.call(0x5F480)
    config_address, = struct.unpack("<Q", cpu.mem_read(cpu.reg_read(reg.UC_ARM64_REG_X0), 8))
    axes = struct.unpack("<2I", cpu.mem_read(manager + 368, 8))
    pointers = struct.unpack("<3Q", cpu.mem_read(manager + 480, 24))
    flips = tuple(cpu.mem_read(pointer, 1)[0] == 1 for pointer in pointers)
    swap_tilt = cpu.mem_read(config_address + 72, 1)[0] == 1
    compare("installed native pen axis maxima", axes, geometry.axis_maxima, ())
    compare("installed native pen coordinate orientation", flips, geometry.orientation, ())
    compare("installed native pen tilt orientation", swap_tilt, geometry.swap_tilt_axes, ())
    scales = struct.unpack("<2f", cpu.mem_read(manager + 464, 8))
    compare("installed native centroid scales", scales, panel.scales(), ())

    cpu.mem_write(manager + 13128, struct.pack("<Q", host_context))
    cpu.mem_write(manager + 1166, b"\x01")
    rng = random.Random(0x6FD50)
    previous = 0
    for case in range(1024):
        centroids = tuple(rng.choice((0.0, count - 1.0, rng.uniform(0, count - 1)))
                          for count in panel.antenna_counts)
        native_coordinates = tuple(signal.scale_panel_position(value, bank, scales[bank])
                                   for bank, value in enumerate(centroids))
        coordinates = tuple(scale_pen_antenna_centroid(value, scale) for value, scale in zip(centroids, scales))
        compare("panel report coordinate scaling", native_coordinates, coordinates, (case, centroids))
        polar = (rng.choice((0, 8999, 0xFFFF, rng.randrange(9000))),
                 rng.choice((0, 9000, 18000, 27000, 0xFFFF, rng.randrange(36001))))
        flags = rng.choice((0, 1, 3, 5, 7, 9, 17, 25))
        pressure = rng.choice((0, 4095, 4096, 65535, rng.randrange(4096)))
        scan = (previous + rng.choice((-150, -1, 0, 1, rng.randrange(65536)))) & 0xFFFF
        cpu.mem_write(manager + 876, struct.pack("<HBBII3H2x", scan, flags, 0, *native_coordinates,
                                                 pressure, *polar))
        oracle.call(0x6FD50, manager, instruction_limit=10000)
        native = PenReport(*struct.unpack("<xB2xIIHhhH", cpu.mem_read(manager + 4, 20)))
        expected = prepare_pen_report(coordinates, pressure, polar, flags, scan, previous,
                                      swap_tilt_axes=geometry.swap_tilt_axes, orientation=geometry.orientation,
                                      axis_maxima=geometry.axis_maxima)
        compare("installed host pen path", native, expected, (case, centroids, polar))
        previous = expected.next_scan_time
        saved, = struct.unpack("<I", cpu.mem_read(oracle.base + 0x915DD4, 4))
        compare("installed host scan time state", saved, previous, (case,))
    print("Installed OLED panel orientation and host path: 1,024 centroid-to-report cases matched")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dll", type=Path)
    parser.add_argument("--ucrt", type=Path, help="local ARM64 Windows ucrtbase.dll for math imports")
    args = parser.parse_args()
    try:
        oracle = WindowsReportOracle(args.dll, args.ucrt)
        compare("installed lifecycle timing", oracle.lifecycle_timing(read_position_panel_config(args.dll)),
                read_pen_lifecycle_timing(args.dll), ())
        compare("installed lifecycle motion tuning", oracle.lifecycle_motion_tuning(read_position_panel_config(args.dll)),
                read_pen_motion_tuning(args.dll), ())
        check_prepared_sample_reports(oracle)
        check_report(oracle)
        check_polar_angles(oracle)
        signal = WindowsSignalOracle(args.dll, args.ucrt)
        check_tilt_from_ring(oracle, signal, args.dll)
        check_installed_panel_report(WindowsReportOracle(args.dll, args.ucrt), signal, args.dll)
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
