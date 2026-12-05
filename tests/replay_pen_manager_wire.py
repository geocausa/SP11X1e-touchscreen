# SPDX-License-Identifier: GPL-2.0
"""Replay native HEAT PenManager pipelines against the local OLED Windows DLL."""
from __future__ import annotations

import argparse
import ctypes as ct
from pathlib import Path
import random
import struct

from tests.replay_pen_button_wire import fsk_pressure_records, general_record
from tests.replay_pen_position_wire import (
    WindowsReceiverPositionOracle, build_oled_profile, make_position_block,
)
from tests.replay_pen_pressure_wire import make_pressure_window
from tests.test_pen_ccp_c import (
    KernelPenCcpTests, LifecycleTiming, ManagerInput, ManagerTuning, MotionTuning,
    PenManager, PenReportEvent, ReportGeometry, Stream, Tilt, capimg, record,
)
from tools.check_pen_pressure_oracle import compare
from tools.read_pen_tuning import (
    carrier_pairs, position_border_offset, position_outer_span, position_report_geometry,
    read_pen_bounds_margin, read_pen_lifecycle_timing, read_pen_motion_tuning,
    read_pen_tuning, read_position_panel_config,
)


class WindowsPenManagerOracle(WindowsReceiverPositionOracle):
    """Windows PenManager::Init (0x0A008) + PenManager::Process (0x0AD98) in Unicorn."""

    def __init__(self, dll: Path):
        from unicorn import UC_HOOK_CODE

        super().__init__(dll)
        cpu, reg = self.cpu, self.reg
        self.pm = self.host + 0x540

        # Initialize MSVC std::list sentinels inside PenManager before PenManager::Init.
        for off in (0xBB8 + 16, 0xBB8 + 32, 0xBB8 + 56,
                    0xEA0 + 8, 0xEA0 + 24, 0xEA0 + 40, 0xEA0 + 56,
                    0xEA0 + 72, 0xEA0 + 88, 0xEA0 + 104):
            node = self._alloc(64)
            cpu.mem_write(node, struct.pack("<2Q", node, node))
            cpu.mem_write(self.pm + off, struct.pack("<2Q", node, 0))

        cpu.reg_write(reg.UC_ARM64_REG_X19, self.host)
        cpu.reg_write(reg.UC_ARM64_REG_X20, self.proj)
        cpu.reg_write(reg.UC_ARM64_REG_SP, cpu.reg_read(reg.UC_ARM64_REG_SP) - 0x200)
        cpu.emu_start(self.base + 0x6C514, self.base + 0x6C548, count=50000)

        panel = read_position_panel_config(dll)
        rgeom = position_report_geometry(panel)
        cpu.mem_write(self.pm + 16, struct.pack("<2I", *rgeom.axis_maxima))
        self.pm_out = self._alloc(2048)

        # Bypass optional velocity smoother (0x11178) and wall-clock jitter filter (0x0C930)
        # so 0x0B588 -> 0x12980 -> 0x0E450 -> 0x11958 -> 0x0F388 can be compared directly.
        def passthrough_x1(uc, _addr, _size, _data):
            uc.reg_write(reg.UC_ARM64_REG_X0, uc.reg_read(reg.UC_ARM64_REG_X1))
            uc.reg_write(reg.UC_ARM64_REG_PC, uc.reg_read(reg.UC_ARM64_REG_LR))

        for rva in (0x11178, 0x0C930):
            target = self.base + rva
            cpu.hook_add(UC_HOOK_CODE, passthrough_x1, begin=target, end=target)

    def process_manager_frame(
        self, *, role: int, qual: int, cs: int, x: int, y: int, cx: int, cy: int,
        prs: int, tilt: int, az: int, scan: int, tool: int, invert: int,
        pos_state: int = 0, axis0: int = 4, axis1: int = 4,
    ) -> list[tuple[int, int, int, int]]:
        cpu = self.cpu
        cpu.mem_write(self.pm + 5504, struct.pack("<2I", tool, invert))
        ro = bytearray(368)
        struct.pack_into("<f", ro, 112, 240.0)
        struct.pack_into("<H", ro, 116, prs)
        struct.pack_into("<2i", ro, 120, x, y)
        struct.pack_into("<2i", ro, 128, cx, cy)
        struct.pack_into("<2H", ro, 160, tilt, az)
        struct.pack_into("<I", ro, 164, scan * 2400)
        ro[176] = role
        ro[177] = 0
        ro[192] = axis0
        ro[193] = axis1
        struct.pack_into("<I", ro, 196, pos_state)
        ro[200] = qual
        ro[202] = cs
        struct.pack_into("<I", ro, 356, invert)
        cpu.mem_write(self.receiver_out, bytes(ro))
        cpu.mem_write(self.pm_out, bytes(512))
        self.call(0x0AD98, self.pm, self.pm_out, self.receiver_out, instruction_limit=200000)
        raw = bytes(cpu.mem_read(self.pm_out, 320))
        cnt = raw[290]
        reports = []
        for i in range(cnt):
            _st, flg, rx, ry, rprs, _tx, _ty = struct.unpack_from("<HBx2IH2h", raw, i * 20)
            reports.append((flg, rx, ry, rprs))
        return reports


def build_oled_manager_tuning(dll: Path) -> ManagerTuning:
    panel = read_position_panel_config(dll)
    rgeom = position_report_geometry(panel)
    return ManagerTuning(
        lifecycle=LifecycleTiming(*read_pen_lifecycle_timing(dll)),
        motion=MotionTuning(*read_pen_motion_tuning(dll)),
        report=ReportGeometry(
            rgeom.axis_maxima[0], rgeom.axis_maxima[1], True,
            rgeom.orientation[0], rgeom.orientation[1], rgeom.orientation[2],
            rgeom.swap_tilt_axes,
        ),
        border_offset=(ct.c_int32 * 2)(*position_border_offset(panel)),
        bounds_margin=read_pen_bounds_margin(dll),
        outer_span=(ct.c_uint32 * 2)(*position_outer_span(panel)),
        resolution=(ct.c_uint32 * 2)(100, 100),
    )


def replay_manager_strokes(dll: Path, kernel) -> tuple[int, int]:
    """Compare kernel g6ts_pen_manager_step bit-for-bit against Windows PenManager."""
    oracle = WindowsPenManagerOracle(dll)
    tuning = build_oled_manager_tuning(dll)
    mgr = PenManager()
    kernel.g6ts_pen_manager_reset(ct.byref(mgr))
    out_buf = (PenReportEvent * 16)()

    rng = random.Random(0x0AD98)
    total_frames = 0
    total_reports = 0
    scan = 10

    def step(tag: str, *, role: int, qual: int, cs: int, x: int, y: int, cx: int, cy: int,
             prs: int, tilt: int, az: int, tool: int, invert: int,
             pos_state: int = 0, axis0: int = 4, axis1: int = 4) -> None:
        nonlocal total_frames, total_reports, scan
        scan = (scan + 5) & 0xFFFF
        if scan == 0:
            scan = 5
        w_reps = oracle.process_manager_frame(
            role=role, qual=qual, cs=cs, x=x, y=y, cx=cx, cy=cy,
            prs=prs, tilt=tilt, az=az, scan=scan, tool=tool, invert=invert,
            pos_state=pos_state, axis0=axis0, axis1=axis1,
        )
        inp = ManagerInput(
            x=x, y=y, coarse_x=cx, coarse_y=cy, polar=Tilt(tilt, az),
            tool=tool, invert=invert, pressure=prs, scan_time=scan,
            role=role, frame_kind=0, qualifier=qual, contact_state=cs,
            axis_state=(ct.c_uint8 * 2)(axis0, axis1), pos_state=pos_state,
            valid=(x >= 0 and axis0 < 5), coarse_valid=(cx >= 0 and axis0 != 6),
            digital_only=False,
        )
        k_cnt = kernel.g6ts_pen_manager_step(ct.byref(mgr), ct.byref(tuning), ct.byref(inp), out_buf, 16)
        k_reps = [(out_buf[i].flags, out_buf[i].x, out_buf[i].y, out_buf[i].pressure)
                  for i in range(k_cnt)]
        compare("PenManager report list", k_reps, w_reps,
                (total_frames, tag, role, qual, cs, (x, y), (cx, cy), prs, tool, invert))
        total_frames += 1
        total_reports += len(k_reps)

    # 20 multi-phase strokes covering hover, ink, barrel, eraser/invert, drops, OOB, gaps, and lift.
    for stroke in range(20):
        x = rng.randint(4000, 22000)
        y = rng.randint(3000, 14000)
        vx = rng.randint(-120, 120)
        vy = rng.randint(-90, 90)
        tool = (1, 1, 2, 3, 3)[stroke % 5]
        invert = 1 if (tool == 3 and stroke % 2 == 1) else 0

        # Approach (role 0) + Hover (roles 1, 2)
        step(f"s{stroke}_appr", role=0, qual=0, cs=2, x=x + 20, y=y + 15, cx=x, cy=y,
             prs=0, tilt=0xFFFF, az=0xFFFF, tool=tool, invert=invert)
        for h in range(3):
            x = max(500, min(26500, x + vx))
            y = max(500, min(17500, y + vy))
            step(f"s{stroke}_hov{h}", role=(1, 2)[h & 1], qual=0, cs=2,
                 x=x + 25, y=y + 20, cx=x, cy=y, prs=0,
                 tilt=rng.randint(500, 4000), az=rng.randint(0, 35999),
                 tool=tool, invert=invert)

        # Optional out-of-bounds rejection check during hover
        if stroke % 4 == 0:
            oob_x = -600 if stroke % 8 == 0 else 28000
            step(f"s{stroke}_oob", role=1, qual=0, cs=2, x=oob_x, y=y, cx=oob_x, cy=y,
                 prs=0, tilt=0xFFFF, az=0xFFFF, tool=tool, invert=invert)

        # Interleaved INK stroke (alternating pressure role=5 and position role=1/2)
        prs = rng.randint(400, 1200)
        for k in range(10):
            # Pressure window
            if k == 5 and stroke % 3 == 0:
                prs = max(200, prs - 600)  # sudden drop > 300 -> triggers backfill!
            else:
                prs = min(4000, prs + rng.randint(80, 320))
            step(f"s{stroke}_p{k}", role=5, qual=0, cs=1, x=-1, y=-1, cx=-1, cy=-1,
                 prs=prs, tilt=0xFFFF, az=0xFFFF, tool=tool, invert=invert, axis0=5, axis1=5)

            # Position window (occasionally dropped to exercise multi-frame cubic interpolation)
            x = max(500, min(26500, x + vx))
            y = max(500, min(17500, y + vy))
            if k == 6 and stroke % 2 == 0:
                step(f"s{stroke}_lost{k}", role=(1, 2)[k & 1], qual=2, cs=2,
                     x=-1, y=-1, cx=-1, cy=-1, prs=0, tilt=0xFFFF, az=0xFFFF,
                     tool=tool, invert=invert, axis0=5, axis1=5)
            else:
                step(f"s{stroke}_xy{k}", role=(1, 2)[k & 1], qual=0, cs=2,
                     x=x, y=y, cx=x - 15, cy=y - 10, prs=0,
                     tilt=rng.randint(800, 4500), az=(35500 + k * 250) % 36000,
                     tool=tool, invert=invert)

            # Mid-stroke tool flip on selected strokes
            if k == 7 and stroke % 5 == 4:
                tool = 1
                invert = 0

        # Transition back to hover before lift
        for h in range(2):
            step(f"s{stroke}_endp{h}", role=5, qual=0, cs=0, x=-1, y=-1, cx=-1, cy=-1,
                 prs=0, tilt=0xFFFF, az=0xFFFF, tool=tool, invert=invert, axis0=5, axis1=5)
            x = max(500, min(26500, x + vx))
            y = max(500, min(17500, y + vy))
            step(f"s{stroke}_endxy{h}", role=(1, 2)[h & 1], qual=0, cs=2,
                 x=x, y=y, cx=x, cy=y, prs=0, tilt=2000, az=10000, tool=tool, invert=invert)

        # Lift (role 7)
        step(f"s{stroke}_lift", role=7, qual=0, cs=0, x=-1, y=-1, cx=-1, cy=-1,
             prs=0, tilt=0xFFFF, az=0xFFFF, tool=tool, invert=invert, axis0=5, axis1=5)

    return total_frames, total_reports


def replay_stream_end_to_end(dll: Path, kernel) -> int:
    """Verify full raw Col02 CapImg -> g6ts_pen_stream_ingest -> reports with OLED profile."""
    profile = build_oled_profile(dll)
    profile.manager = build_oled_manager_tuning(dll)
    tuning = read_pen_tuning(dll)
    prs_pairs = carrier_pairs(tuning, 5)
    stream = Stream()
    kernel.g6ts_pen_stream_reset(ct.byref(stream))

    rng = random.Random(0x63)
    all_reports: list[tuple[int, int, int, int, int, int]] = []

    def ingest_block(scan: int, blk: bytes) -> None:
        rep = capimg(scan, [(0xFF00, blk)])
        rc = kernel.g6ts_pen_stream_ingest(ct.byref(stream), rep, len(rep), ct.byref(profile))
        assert rc >= 0, f"ingest failed: rc={rc}"
        for i in range(stream.report_count):
            r = stream.reports[i]
            all_reports.append((r.flags, r.x, r.y, r.pressure, r.tilt_x, r.tilt_y))

    # Select tip tool in stream controls (normally decoded from type-9/10 frames)
    stream.controls.tool = 1

    # Approach (wtype 6) + hover (wtype 7)
    ingest_block(10, make_position_block(
        rng, kind=0x58, window_type=6, scan=10, cycle=1, limits=(0, 67, 0, 45),
        tip_pos=(25.2, 18.4), tip_peak=(25, 18), tip_amp=(450.0, 420.0),
        ring_offset=None, ring_amp=(0.0, 0.0), chip=0,
    ))
    ingest_block(20, make_position_block(
        rng, kind=0x58, window_type=7, scan=20, cycle=1, limits=(0, 67, 0, 45),
        tip_pos=(25.5, 18.6), tip_peak=(26, 19), tip_amp=(450.0, 420.0),
        ring_offset=(0.7, 0.5), ring_amp=(220.0, 210.0), chip=1,
    ))
    # Interleaved ink pressure + position windows
    for step_idx in range(5):
        rows, powers = make_pressure_window(rng, prs_pairs, 10 + step_idx * 10, 3, True, False)
        p_blk = general_record(30 + step_idx * 10) + b"".join(fsk_pressure_records(
            rows, powers, [30] * 32, [1] * 8, 0x58, (30 + step_idx * 10) & 255,
            masks=(0xFFFF, 0xFFFF), digital_mode=3, window_type=11, cycle=2 + step_idx,
            chip=5, qualifier=0, ring_code=0, digital_only=0,
        ))
        ingest_block(30 + step_idx * 10, p_blk)
        tx = 25.8 + step_idx * 0.4
        ty = 18.8 + step_idx * 0.25
        ingest_block(35 + step_idx * 10, make_position_block(
            rng, kind=0x58, window_type=(7, 8)[step_idx & 1],
            scan=35 + step_idx * 10, cycle=2 + step_idx, limits=(0, 67, 0, 45),
            tip_pos=(tx, ty), tip_peak=(int(round(tx)), int(round(ty))),
            tip_amp=(450.0, 420.0), ring_offset=(0.8, 0.5), ring_amp=(220.0, 210.0),
            chip=(1, 2)[step_idx & 1],
        ))
    # Lift (0x63)
    ingest_block(100, record(0x63, b"\x01\0\0\0"))

    hover_reports = [r for r in all_reports if r[0] == 0x01]
    ink_reports = [r for r in all_reports if (r[0] & 0x03) == 0x03 and r[3] > 0]
    tilt_reports = [r for r in ink_reports if r[4] != 0 or r[5] != 0]
    release_reports = [r for r in all_reports if r[0] == 0x00]
    assert hover_reports, f"expected hover reports, got {all_reports}"
    assert ink_reports, f"expected ink reports with pressure, got {all_reports}"
    assert tilt_reports, f"expected ink reports with non-zero cartesian tilt, got {ink_reports}"
    assert release_reports and all_reports[-1][0] == 0x00, f"expected final release report, got {all_reports}"
    assert stream.reports_emitted == len(all_reports)
    return len(all_reports)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dll", type=Path)
    args = parser.parse_args()
    KernelPenCcpTests.setUpClass()
    try:
        frames, reports = replay_manager_strokes(args.dll, KernelPenCcpTests.ccp)
        stream_reports = replay_stream_end_to_end(args.dll, KernelPenCcpTests.ccp)
    finally:
        KernelPenCcpTests.tearDownClass()
    print(f"Native HEAT PenManager wire handoff: {frames} frames ({reports} reports) matched Windows 100%, "
          f"end-to-end CapImg stream emitted {stream_reports} reports")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
