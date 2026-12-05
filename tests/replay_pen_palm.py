# SPDX-License-Identifier: GPL-2.0
"""Verify native pen-aware palm rejection against TouchPenProcessor0C83.dll."""
from __future__ import annotations

import argparse
import ctypes as ct
import math
from pathlib import Path
import random
import struct

from tests.test_pen_ccp_c import KernelPenCcpTests, PalmState, PalmTuning
from tools.check_pen_pressure_oracle import SCRATCH, WindowsPenOracle, compare
from tools.extract_windows_classifier import PROJECT_CONFIG_OFFSET, find_project_blob
from tools.read_pen_tuning import position_panel_geometry, position_report_geometry, read_position_panel_config


def f32_bits(value: float) -> int:
    return struct.unpack("<I", struct.pack("<f", value))[0]


def f32_val(bits: int) -> float:
    return struct.unpack("<f", struct.pack("<I", bits & 0xFFFFFFFF))[0]


class WindowsPalmOracle(WindowsPenOracle):
    def __init__(self, dll: Path):
        from unicorn import UC_HOOK_CODE

        super().__init__(dll)
        cpu = self.cpu
        self.det = SCRATCH + 0x40000
        self.frame = SCRATCH + 0x80000
        self.cfg = SCRATCH + 0xA0000
        self.blob = SCRATCH + 0xA4000
        self.rate_cfg = SCRATCH + 0xA6000
        cpu.mem_map(self.det, 0x20000)
        cpu.mem_map(self.frame, 0x10000)
        cpu.mem_map(self.cfg, 0x8000)

        data = dll.read_bytes()
        blob_off, blob_len = find_project_blob(data, 0x0C83)
        self.raw_cfg = bytearray(data[blob_off + PROJECT_CONFIG_OFFSET : blob_off + blob_len])
        cpu.mem_write(self.cfg, bytes(self.raw_cfg[:0x2000]))

        # Wire TouchDetector pointers: [det + 0x16818] = cfg, [det + 0x16828] = rate_cfg.
        cpu.mem_write(self.det + 0x16818, struct.pack("<Q", self.cfg))
        cpu.mem_write(self.det + 0x16828, struct.pack("<Q", self.rate_cfg))

        # Hook CRT atanf thunk at 0x7eb260.
        target = self.base + 0x7EB260
        cpu.hook_add(UC_HOOK_CODE, self._atanf, begin=target, end=target)

    def _atanf(self, uc, _addr, _size, _data):
        reg = self.reg
        x = f32_val(uc.reg_read(reg.UC_ARM64_REG_S0))
        res = float("nan") if math.isnan(x) else math.atan(x)
        uc.reg_write(reg.UC_ARM64_REG_S0, f32_bits(res))
        uc.reg_write(reg.UC_ARM64_REG_PC, uc.reg_read(reg.UC_ARM64_REG_LR))

    def set_panel(self, cols: int, rows: int, pitch_x: float, pitch_y: float,
                  flip_x: bool, flip_y: bool, swap_axes: bool) -> None:
        cpu = self.cpu
        cpu.mem_write(self.det + 0x16000 + 2016, struct.pack("<ff", pitch_x, pitch_y))
        cpu.mem_write(self.det + 0x16000 + 2024, bytes((int(flip_x), int(flip_y))))
        cpu.mem_write(self.det + 0x16000 + 2036, struct.pack("<HH", cols, rows))
        cpu.mem_write(self.det + 0x16000 + 2068, bytes((int(swap_axes),)))
        mx = f32_val(f32_bits(10.0 / f32_val(f32_bits(pitch_x))))
        my = f32_val(f32_bits(10.0 / f32_val(f32_bits(pitch_y))))
        hx = f32_val(f32_bits(float(cols - 1) - mx))
        hy = f32_val(f32_bits(float(rows - 1) - my))
        cpu.mem_write(self.det + 0x19000 + 2140, struct.pack("<ffff", mx, hx, my, hy))

    def angle(self, bx: int, by: int, px: int, py: int) -> int:
        reg = self.reg
        self.cpu.reg_write(reg.UC_ARM64_REG_S0, bx)
        self.cpu.reg_write(reg.UC_ARM64_REG_S1, by)
        pen_pair = (px & 0xFFFFFFFF) | ((py & 0xFFFFFFFF) << 32)
        self.call(0x46578, self.det, pen_pair, 1)
        val = self.cpu.reg_read(reg.UC_ARM64_REG_W0) & 0xFFFF
        return val - 0x10000 if val >= 0x8000 else val

    def radial(self, bx: int, by: int, px: int, py: int, az_cdeg: int, tilt_cdeg: int,
               handedness: int, screen_angle: int, seen_latch: bool,
               radial_en: int, adaptive_en: int, adaptive_delta: int) -> tuple[bool, bool]:
        cpu = self.cpu
        cpu.mem_write(self.cfg + 3733, bytes((radial_en,)))
        cpu.mem_write(self.cfg + 3735, bytes((adaptive_en,)))
        cpu.mem_write(self.det + 0x19000 + 2164, struct.pack("<hB", adaptive_delta, int(seen_latch)))
        cpu.mem_write(self.frame + 0xB838, struct.pack("<I", 0))
        cpu.mem_write(self.frame + 0xB85C, struct.pack("<III", px, py, 1))
        cpu.mem_write(self.frame + 0xB86C, struct.pack("<HB", screen_angle, handedness))
        cpu.mem_write(self.frame + 0xB938, struct.pack("<HH", az_cdeg, tilt_cdeg))
        cpu.mem_write(self.blob, bytes(608))
        cpu.mem_write(self.blob, struct.pack("<II", bx, by))
        self.call(0x48548, self.det, self.frame, self.blob)
        blocked = struct.unpack("<I", cpu.mem_read(self.blob + 120, 4))[0] == 1
        new_latch = bool(cpu.mem_read(self.det + 0x19000 + 2166, 1)[0])
        return blocked, new_latch

    def border(self, bx: int, by: int, handedness: int, screen_angle: int, border_en: int) -> bool:
        cpu = self.cpu
        cpu.mem_write(self.cfg + 3734, bytes((border_en,)))
        cpu.mem_write(self.frame + 0xB83C, struct.pack("<I", 0))
        cpu.mem_write(self.frame + 0xB86C, struct.pack("<HB", screen_angle, handedness))
        cpu.mem_write(self.blob, bytes(608))
        cpu.mem_write(self.blob, struct.pack("<II", bx, by))
        self.call(0x478C8, self.det, self.frame, self.blob)
        return struct.unpack("<I", cpu.mem_read(self.blob + 120, 4))[0] == 1

    def adaptive(self, bx: int, by: int, px: int, py: int, az_cdeg: int,
                 pixels: int, rate_f32: int) -> tuple[int, int, int, int]:
        cpu = self.cpu
        cpu.mem_write(self.rate_cfg + 28, struct.pack("<I", rate_f32))
        cpu.mem_write(self.frame + 0xB85C, struct.pack("<III", px, py, 1))
        cpu.mem_write(self.frame + 0xB938, struct.pack("<H", az_cdeg))
        cpu.mem_write(self.blob, bytes(608))
        cpu.mem_write(self.blob, struct.pack("<II", bx, by))
        cpu.mem_write(self.blob + 46, struct.pack("<H", pixels))
        self.call(0x46700, self.det, self.frame, self.blob)
        w0 = cpu.reg_read(self.reg.UC_ARM64_REG_W0) & 0xFFFF
        theta = w0 - 0x10000 if w0 >= 0x8000 else w0
        accum, count, delta = struct.unpack("<iih", cpu.mem_read(self.det + 0x19000 + 2156, 10))
        return theta, accum, count, delta


def replay(dll: Path, kernel) -> None:
    oracle = WindowsPalmOracle(dll)
    panel = read_position_panel_config(dll)
    geom = position_panel_geometry(panel)
    rgeom = position_report_geometry(panel)
    cols, rows = geom.antenna_counts
    pitch_x, pitch_y = (x / 100.0 for x in geom.scales())
    raw = oracle.raw_cfg
    spans = struct.unpack_from("<6H", raw, 3718)
    flags = tuple(raw[3733:3736])
    near_tip = raw[3678]

    cfg = PalmTuning(
        left_span_left=spans[0], left_span_right=spans[1],
        right_span_left=spans[2], right_span_right=spans[3],
        fallback_start=spans[4], fallback_end=spans[5],
        cols=cols, rows=rows,
        pitch_mm_bits=(ct.c_uint32 * 2)(f32_bits(pitch_x), f32_bits(pitch_y)),
        near_tip_dist_sq=near_tip,
        radial_enable=flags[0], border_enable=flags[1], adaptive_enable=flags[2],
        flip_x=rgeom.orientation[0], flip_y=rgeom.orientation[1], swap_axes=rgeom.orientation[2],
    )

    rng = random.Random(0x48548)

    # 1. Angle helper (0x46578) across all 8 orientation combinations + edge cases.
    angle_cases = 0
    for orient in range(8):
        fx, fy, sw = bool(orient & 4), bool(orient & 2), bool(orient & 1)
        oracle.set_panel(cols, rows, pitch_x, pitch_y, fx, fy, sw)
        samples = [
            (20.0, 20.0, 20.0, 20.0), (20.0, 30.0, 20.0, 20.0), (20.0, 10.0, 20.0, 20.0),
            (30.0, 20.0, 20.0, 20.0), (10.0, 20.0, 20.0, 20.0), (25.0, 25.0, 20.0, 20.0),
        ] + [
            (rng.uniform(0.0, cols - 1), rng.uniform(0.0, rows - 1),
             rng.uniform(0.0, cols - 1), rng.uniform(0.0, rows - 1))
            for _ in range(512)
        ]
        for bx_f, by_f, px_f, py_f in samples:
            bx, by, px, py = f32_bits(bx_f), f32_bits(by_f), f32_bits(px_f), f32_bits(py_f)
            w_ang = oracle.angle(bx, by, px, py)
            k_ang = kernel.g6ts_pen_palm_angle(bx, by, px, py, fx, fy, sw)
            compare("pen palm bearing angle", w_ang, k_ang, (orient, bx_f, by_f, px_f, py_f))
            angle_cases += 1

    # 2. Radial azimuth-sector palm rejection (0x48548) across 4,096 cases.
    oracle.set_panel(cols, rows, pitch_x, pitch_y, cfg.flip_x, cfg.flip_y, cfg.swap_axes)
    radial_blocked = 0
    for case in range(4096):
        bx = f32_bits(rng.uniform(0.0, cols - 1))
        by = f32_bits(rng.uniform(0.0, rows - 1))
        px = f32_bits(rng.uniform(0.0, cols - 1))
        py = f32_bits(rng.uniform(0.0, rows - 1))
        az = 0xFFFF if case % 11 == 0 else rng.randrange(36000)
        tilt = 0 if case % 9 == 0 else rng.randrange(1, 9000)
        hand = case & 1
        scr = (0, 90, 180, 270)[(case >> 1) & 3]
        seen = bool((case >> 3) & 1)
        rad_en = 0 if case % 37 == 0 else 1
        adp_en = 1 if case % 5 == 0 else 0
        adp_delta = rng.randint(-120, 120) if adp_en else 0

        w_blk, w_latch = oracle.radial(bx, by, px, py, az, tilt, hand, scr, seen, rad_en, adp_en, adp_delta)
        cfg.radial_enable = rad_en
        cfg.adaptive_enable = adp_en
        st = PalmState(
            pen_x_bits=px, pen_y_bits=py, azimuth_cdeg=az, tilt_cdeg=tilt,
            screen_angle=scr, adaptive_delta=adp_delta, handedness=hand,
            pen_active=True, seen_tilt_az=seen,
        )
        k_blk = bool(kernel.g6ts_pen_palm_radial(ct.byref(st), ct.byref(cfg), bx, by))
        compare("pen radial palm rejection", (w_blk, w_latch), (k_blk, bool(st.seen_tilt_az)),
                (case, az, tilt, hand, scr, seen, rad_en, adp_en, adp_delta))
        radial_blocked += int(w_blk)

    # 3. Border palm rejection (0x478c8) across 2,048 cases + all 4 flip combos.
    border_blocked = 0
    for case in range(2048):
        fx, fy = bool((case >> 4) & 1), bool((case >> 5) & 1)
        oracle.set_panel(cols, rows, pitch_x, pitch_y, fx, fy, False)
        cfg.flip_x, cfg.flip_y = fx, fy
        cfg.border_enable = 0 if case % 29 == 0 else 1
        # Mix border-edge samples with interior samples.
        if case % 2 == 0:
            edge = rng.randrange(4)
            bx_f = rng.uniform(0.0, 3.0) if edge == 0 else rng.uniform(cols - 4.0, cols - 1.0) if edge == 1 else rng.uniform(0.0, cols - 1.0)
            by_f = rng.uniform(0.0, 3.0) if edge == 2 else rng.uniform(rows - 4.0, rows - 1.0) if edge == 3 else rng.uniform(0.0, rows - 1.0)
        else:
            bx_f = rng.uniform(0.0, cols - 1.0)
            by_f = rng.uniform(0.0, rows - 1.0)
        bx, by = f32_bits(bx_f), f32_bits(by_f)
        hand = case & 1
        scr = (0, 90, 180, 270)[(case >> 1) & 3]
        w_blk = oracle.border(bx, by, hand, scr, cfg.border_enable)
        st = PalmState(handedness=hand, screen_angle=scr)
        k_blk = bool(kernel.g6ts_pen_palm_border(ct.byref(st), ct.byref(cfg), bx, by))
        compare("pen border palm rejection", w_blk, k_blk, (case, fx, fy, hand, scr, bx_f, by_f))
        border_blocked += int(w_blk)

    # 4. Adaptive azimuth delta tracker (0x46700) across 128 sequential frames.
    oracle.set_panel(cols, rows, pitch_x, pitch_y, False, False, False)
    cfg.flip_x = cfg.flip_y = cfg.swap_axes = False
    oracle.cpu.mem_write(oracle.det + 0x19000 + 2156, bytes(10))
    st = PalmState()
    rate_bits = f32_bits(0.05)  # 0.05 * 700 = 35 frames per adaptive update
    for step in range(128):
        bx = f32_bits(rng.uniform(0.0, cols - 1))
        by = f32_bits(rng.uniform(0.0, rows - 1))
        px = f32_bits(rng.uniform(0.0, cols - 1))
        py = f32_bits(rng.uniform(0.0, rows - 1))
        az = rng.randrange(36000)
        pixels = 10 if step % 7 == 0 else rng.randrange(16, 80)
        w_res = oracle.adaptive(bx, by, px, py, az, pixels, rate_bits)
        st.pen_x_bits, st.pen_y_bits, st.azimuth_cdeg = px, py, az
        k_theta = kernel.g6ts_pen_palm_update_adaptive(ct.byref(st), ct.byref(cfg), bx, by, pixels, rate_bits)
        k_res = (k_theta, st.delta_accum, st.delta_count, st.adaptive_delta)
        compare("pen palm adaptive shift", w_res, k_res, (step,))

    print(
        f"Native pen palm rejection: {angle_cases:,} bearings, 4,096 radial ({radial_blocked} blocked), "
        f"2,048 border ({border_blocked} blocked), and 128 adaptive steps matched Windows 100%"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dll", type=Path)
    args = parser.parse_args()
    KernelPenCcpTests.setUpClass()
    try:
        replay(args.dll, KernelPenCcpTests.ccp)
    finally:
        KernelPenCcpTests.doClassCleanups()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
