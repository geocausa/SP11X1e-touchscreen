# SPDX-License-Identifier: GPL-2.0
"""Replay synthetic motion and lifecycle inputs against the installed OLED processor.

Run as python -m tests.replay_pen_motion /path/to/TouchPenProcessor0C83.dll.
"""
from __future__ import annotations

import argparse
import ctypes as ct
from pathlib import Path
import random
import struct

from tests.test_pen_ccp_c import (
    KernelPenCcpTests, LifecycleSample, LifecycleTiming, MotionTuning, PenMotion, PenTracking,
)
from tools.check_pen_pressure_oracle import CONFIG, STATE, compare
from tools.check_pen_report_oracle import WindowsReportOracle
from tools.read_pen_tuning import read_pen_lifecycle_timing, read_pen_motion_tuning, read_position_panel_config


def motion_state(state: PenMotion) -> tuple:
    return state.last_frame, state.anchored, state.x, state.y, state.velocity_x, state.velocity_y


def native_motion_state(state: bytes) -> tuple:
    return struct.unpack_from("<BB2xiiII", state, 48)


def replay_motion(oracle: WindowsReportOracle, kernel, installed: tuple[int, ...]) -> None:
    rng = random.Random(0x11B58)
    cpu = oracle.cpu
    edge = (0, 1, -1, 32768, -32768, 65536, -(2**31), 2**31 - 1)
    outcomes = set()
    for tuning in (installed, (24, 12, 0x3F400000), (32767, 32767, 0x3F800000), (65535, 65535, 0)):
        cpu.mem_write(CONFIG + 40, struct.pack("<HHI", *tuning))
        config = MotionTuning(*tuning)
        native = bytearray(72)
        struct.pack_into("<Q", native, 8, CONFIG)
        state = PenMotion()
        for case in range(8192):
            waiting = case % 17 == 0
            elapsed = rng.choice((0, 1, 1, 2, 3, 7, 127, 255))
            frame = (state.last_frame + elapsed) & 255
            if case % 9 < 2:
                x, y = (rng.choice(edge) for _ in range(2))
            elif case % 9 < 5:
                x, y = state.x + rng.randrange(-tuning[0], tuning[0] + 1), state.y
            else:
                x, y = state.x + rng.randrange(-18, 19), state.y + rng.randrange(-18, 19)
            x, y = ct.c_int32(x).value, ct.c_int32(y).value
            struct.pack_into("<IB", native, 36, not waiting, frame)
            cpu.mem_write(STATE, bytes(native))
            oracle.call(0x11B58, STATE, x & 0xFFFFFFFF, y & 0xFFFFFFFF)
            native = cpu.mem_read(STATE, len(native))
            expected = bool(cpu.reg_read(oracle.reg.UC_ARM64_REG_W0))
            actual = kernel.g6ts_pen_motion_update(ct.byref(state), ct.byref(config), waiting, frame, x, y)
            context = (case, waiting, elapsed, x, y)
            compare("native movement decision", actual, expected, context)
            compare("native movement state", motion_state(state), native_motion_state(native), context)
            outcomes.add((expected, waiting))
    compare("movement coverage", outcomes, {(True, True), (True, False), (False, False)}, ())
    print("Native movement gate: 32,768 sequential decisions and states matched")


def replay_lifecycle(oracle: WindowsReportOracle, kernel, timing: tuple[int, ...], motion: tuple[int, ...]) -> None:
    rng = random.Random(0x12980)
    oracle.cpu.mem_write(CONFIG + 40, struct.pack("<HHI", *motion))
    config = MotionTuning(*motion)
    limits = LifecycleTiming(*timing)
    phase = loss = suspension = 0
    state = PenTracking()
    native = bytearray(72)
    for case in range(16384):
        mode = rng.choice((0, 1, 1, 3))
        proximity_mode = rng.choice((0, 1))
        role = rng.choice((0, 0, 1, 5, 5, 7, 8))
        frame_kind = rng.choice((0, 6))
        position = rng.choice((0, 1, 1, 2))
        qualifier = rng.choice((0, 0, 1, 2, 3))
        alternate = rng.choice((False, True))
        proximity = rng.choice((False, True, True, True))
        restrict = rng.choice((False, False, True))
        x = state.motion.x + rng.choice((0, 1, 8, -9, motion[0], motion[1], 32767))
        y = state.motion.y + rng.choice((0, 1, -3, 6, 16, -32768))
        offset = (rng.randrange(-2, 3), rng.randrange(-2, 3))
        sample = (mode, proximity_mode, role, frame_kind, position, qualifier, alternate, proximity, restrict)
        expected = oracle.lifecycle_update(phase, loss, suspension, timing, *sample, None,
                                           state=native, xy=(x, y), adjustment=offset)
        phase, loss, suspension, _ = expected
        present = kernel.g6ts_pen_lifecycle_track(ct.byref(state), ct.byref(limits), ct.byref(config),
                                                 ct.byref(LifecycleSample(*sample, False)),
                                                 x + offset[0], y + offset[1])
        actual = state.lifecycle.phase, state.lifecycle.loss, state.lifecycle.suspension, present
        compare("native movement and lifecycle", actual, expected, (case, sample))
        compare("native lifecycle frame", state.frame, native[40], (case,))
        compare("native lifecycle movement state", motion_state(state.motion), native_motion_state(native), (case,))
    print("Native motion and lifecycle: 16,384 consecutive prepared receiver samples matched")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dll", type=Path)
    args = parser.parse_args()
    oracle = WindowsReportOracle(args.dll)
    panel = read_position_panel_config(args.dll)
    timing = read_pen_lifecycle_timing(args.dll)
    motion = read_pen_motion_tuning(args.dll)
    compare("lifecycle timing selected by Windows", oracle.lifecycle_timing(panel), timing, ())
    compare("movement tuning selected by Windows", oracle.lifecycle_motion_tuning(panel), motion, ())
    KernelPenCcpTests.setUpClass()
    try:
        replay_motion(oracle, KernelPenCcpTests.ccp, motion)
        replay_lifecycle(oracle, KernelPenCcpTests.ccp, timing, motion)
    finally:
        KernelPenCcpTests.tearDownClass()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
