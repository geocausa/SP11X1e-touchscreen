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
    FilterBand, FilterTuning, KernelPenCcpTests, LifecycleTiming, ManagerInput, ManagerTuning,
    MotionTuning, PenManager, PenReportEvent, PredictorTuning, ReportGeometry, Stream, Tilt,
    capimg, record,
)
from tools.check_pen_pressure_oracle import compare
from tools.read_pen_tuning import (
    carrier_pairs, position_border_offset, position_outer_span, position_report_geometry,
    read_pen_bounds_margin, read_pen_filter_tuning, read_pen_lifecycle_timing,
    read_pen_motion_tuning, read_pen_predictor_tuning, read_pen_tuning,
    read_position_panel_config,
)


class WindowsPenManagerOracle(WindowsReceiverPositionOracle):
    """Unhooked Windows PenManager::Init (0x0A008) + PenManager::Process (0x0AD98) in Unicorn."""

    def __init__(self, dll: Path):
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
        self.rgeom = position_report_geometry(panel)
        cpu.mem_write(self.pm + 16, struct.pack("<2I", *self.rgeom.axis_maxima))
        self.pm_out = self._alloc(2048)

    def process_manager_frame(
        self, *, role: int, qual: int, cs: int, x: int, y: int, cx: int, cy: int,
        prs: int, tilt: int, az: int, scan: int, tool: int, invert: int,
        pos_state: int = 0, axis0: int = 4, axis1: int = 4, frame_kind: int = 0,
        ring_enabled: bool = False, snr: float = 0.0, pen_type: int = 0,
        low_hover: int = 0, noise_mode: int = 0,
    ) -> list[tuple[int, int, int, int, int, int]]:
        cpu = self.cpu
        cpu.mem_write(self.pm + 5504, struct.pack("<2I", tool, invert))
        ro = bytearray(368)
        struct.pack_into("<4i", ro, 8, 0, self.rgeom.axis_maxima[0], 0, self.rgeom.axis_maxima[1])
        struct.pack_into("<f", ro, 112, 240.0)
        struct.pack_into("<H", ro, 116, prs)
        struct.pack_into("<2i", ro, 120, x, y)
        struct.pack_into("<2i", ro, 128, cx, cy)
        struct.pack_into("<2H", ro, 160, tilt, az)
        struct.pack_into("<I", ro, 164, scan * 2400)
        ro[176] = role
        ro[177] = frame_kind
        ro[192] = axis0
        ro[193] = axis1
        struct.pack_into("<I", ro, 196, pos_state)
        ro[200] = qual
        ro[202] = cs
        ro[209] = low_hover
        ro[210] = 1 if (ring_enabled or noise_mode) else 0
        if ring_enabled:
            ro[221] = 1 if tilt != 0xFFFF else 0
        ro[281] = pen_type
        struct.pack_into("<f", ro, 336, snr)
        struct.pack_into("<I", ro, 356, invert)
        cpu.mem_write(self.receiver_out, bytes(ro))
        cpu.mem_write(self.pm_out, bytes(512))
        self.call(0x0AD98, self.pm, self.pm_out, self.receiver_out, instruction_limit=500000)
        raw = bytes(cpu.mem_read(self.pm_out, 320))
        cnt = raw[290]
        reports = []
        for i in range(cnt):
            _st, flg, rx, ry, rprs, ptilt, paz = struct.unpack_from("<HBx2I3H", raw, i * 20)
            reports.append((flg, rx, ry, rprs, ptilt, paz))
        return reports


def build_oled_manager_tuning(dll: Path) -> ManagerTuning:
    panel = read_position_panel_config(dll)
    rgeom = position_report_geometry(panel)
    flt = read_pen_filter_tuning(dll)
    pred = read_pen_predictor_tuning(dll)
    return ManagerTuning(
        lifecycle=LifecycleTiming(*read_pen_lifecycle_timing(dll)),
        motion=MotionTuning(*read_pen_motion_tuning(dll)),
        report=ReportGeometry(
            rgeom.axis_maxima[0], rgeom.axis_maxima[1], True,
            rgeom.orientation[0], rgeom.orientation[1], rgeom.orientation[2],
            rgeom.swap_tilt_axes,
        ),
        filter=FilterTuning(
            bands=(FilterBand * 4)(*(FilterBand(*b) for b in flt["bands"])),
            noise_alpha=flt["noise_alpha"],
            low_hover_alpha=flt["low_hover_alpha"],
            tilt_offset_alpha=flt["tilt_offset_alpha"],
            pressure_alpha=flt["pressure_alpha"],
            ink_mode2_alpha_base=flt["ink_mode2_alpha_base"],
            fit_change_alpha_cap=flt["fit_change_alpha_cap"],
            edge_alpha_cap=flt["edge_alpha_cap"],
            pressure_deadband=flt["pressure_deadband"],
            tilt_deadband=flt["tilt_deadband"],
            azimuth_deadband=flt["azimuth_deadband"],
            jitter_lock_frames=flt["jitter_lock_frames"],
            fit_change_frames=flt["fit_change_frames"],
            fast_move_enable=flt["fast_move_enable"],
            jitter_lock_enable=flt["jitter_lock_enable"],
            enabled=flt["enabled"],
        ),
        predictor=PredictorTuning(
            entry_dist=(ct.c_int16 * 5)(*pred["entry_dist"]),
            clip_outside_margin=pred["clip_outside_margin"],
            clip_inner_margin=pred["clip_inner_margin"],
            exit_margin=(ct.c_uint16 * 2)(*pred["exit_margin"]),
            exit_speed=(ct.c_uint16 * 2)(*pred["exit_speed"]),
            entry_scale=pred["entry_scale"],
            enabled=pred["enabled"],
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
             pos_state: int = 0, axis0: int = 4, axis1: int = 4,
             frame_kind: int = 0, check_tilt: bool = False,
             snr: float = 0.0, pen_type: int = 0, low_hover: int = 0,
             noise_mode: int = 0) -> None:
        nonlocal total_frames, total_reports, scan
        scan = (scan + 5) & 0xFFFF
        if scan == 0:
            scan = 5
        w_reps = oracle.process_manager_frame(
            role=role, qual=qual, cs=cs, x=x, y=y, cx=cx, cy=cy,
            prs=prs, tilt=tilt, az=az, scan=scan, tool=tool, invert=invert,
            pos_state=pos_state, axis0=axis0, axis1=axis1, frame_kind=frame_kind,
            ring_enabled=check_tilt, snr=snr, pen_type=pen_type,
            low_hover=low_hover, noise_mode=noise_mode,
        )
        snr_bits, = struct.unpack("<I", struct.pack("<f", snr))
        inp = ManagerInput(
            x=x, y=y, coarse_x=cx, coarse_y=cy, polar=Tilt(tilt, az),
            tool=tool, invert=invert, pressure=prs, scan_time=scan,
            role=role, frame_kind=frame_kind, qualifier=qual, contact_state=cs,
            axis_state=(ct.c_uint8 * 2)(axis0, axis1), pos_state=pos_state,
            valid=(x >= 0 and axis0 < 5), coarse_valid=(cx >= 0 and axis0 != 6),
            digital_only=False, snr_bits=snr_bits, pen_type=pen_type,
            low_hover=low_hover, noise_mode=1 if (check_tilt or noise_mode) else 0,
            tilt_off_valid=1 if (check_tilt and tilt != 0xFFFF) else 0,
        )
        k_cnt = kernel.g6ts_pen_manager_step(ct.byref(mgr), ct.byref(tuning), ct.byref(inp), out_buf, 16)
        if check_tilt:
            w_cmp = []
            for flg, rx, ry, rprs, ptilt, paz in w_reps:
                tx, ty = ct.c_int16(0), ct.c_int16(0)
                polar = Tilt(ptilt, paz)
                kernel.g6ts_pen_cartesian_tilt(ct.byref(polar), tuning.report.swap_tilt,
                                               ct.byref(tx), ct.byref(ty))
                w_cmp.append((flg, rx, ry, rprs, tx.value, ty.value))
            k_reps = [(out_buf[i].flags, out_buf[i].x, out_buf[i].y, out_buf[i].pressure,
                       out_buf[i].tilt_x, out_buf[i].tilt_y) for i in range(k_cnt)]
        else:
            w_cmp = [(flg, rx, ry, rprs) for flg, rx, ry, rprs, _, _ in w_reps]
            k_reps = [(out_buf[i].flags, out_buf[i].x, out_buf[i].y, out_buf[i].pressure)
                      for i in range(k_cnt)]
        compare("PenManager report list", k_reps, w_cmp,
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

    # Dedicated tilt + azimuth wraparound + eraser tilt suppression + eraser loss timeout stroke.
    tilt_steps = [
        ("t_hov0", dict(role=1, frame_kind=7, qual=0, cs=2, x=10000, y=8000, cx=10000, cy=8000,
                        prs=0, tilt=2500, az=35000, tool=1, invert=0, pos_state=1)),
        ("t_hov1", dict(role=1, frame_kind=7, qual=0, cs=2, x=10100, y=8050, cx=10100, cy=8050,
                        prs=0, tilt=2600, az=35200, tool=1, invert=0, pos_state=1)),
        ("t_p0",   dict(role=5, frame_kind=11, qual=0, cs=1, x=-1, y=-1, cx=-1, cy=-1,
                        prs=1200, tilt=0xFFFF, az=0xFFFF, tool=1, invert=0, axis0=5, axis1=5)),
        ("t_pos0", dict(role=1, frame_kind=7, qual=0, cs=2, x=10200, y=8100, cx=10200, cy=8100,
                        prs=0, tilt=2000, az=35000, tool=1, invert=0, pos_state=1)),
        ("t_p1",   dict(role=5, frame_kind=11, qual=0, cs=1, x=-1, y=-1, cx=-1, cy=-1,
                        prs=1400, tilt=0xFFFF, az=0xFFFF, tool=1, invert=0, axis0=5, axis1=5)),
        ("t_pos1", dict(role=1, frame_kind=7, qual=0, cs=2, x=10300, y=8150, cx=10300, cy=8150,
                        prs=0, tilt=2500, az=35500, tool=1, invert=0, pos_state=1)),
        ("t_p2",   dict(role=5, frame_kind=11, qual=0, cs=1, x=-1, y=-1, cx=-1, cy=-1,
                        prs=1500, tilt=0xFFFF, az=0xFFFF, tool=1, invert=0, axis0=5, axis1=5)),
        ("t_pos2", dict(role=1, frame_kind=7, qual=0, cs=2, x=10400, y=8200, cx=10400, cy=8200,
                        prs=0, tilt=3000, az=500, tool=1, invert=0, pos_state=1)),
        ("t_p3",   dict(role=5, frame_kind=11, qual=0, cs=1, x=-1, y=-1, cx=-1, cy=-1,
                        prs=1600, tilt=0xFFFF, az=0xFFFF, tool=1, invert=0, axis0=5, axis1=5)),
        ("t_pos3", dict(role=1, frame_kind=7, qual=0, cs=2, x=10500, y=8250, cx=10500, cy=8250,
                        prs=0, tilt=3500, az=1000, tool=1, invert=0, pos_state=1)),
        ("t_p4",   dict(role=5, frame_kind=11, qual=0, cs=1, x=-1, y=-1, cx=-1, cy=-1,
                        prs=1700, tilt=0xFFFF, az=0xFFFF, tool=2, invert=0, axis0=5, axis1=5)),
        ("t_bar",  dict(role=1, frame_kind=7, qual=0, cs=2, x=10600, y=8300, cx=10600, cy=8300,
                        prs=0, tilt=4000, az=18000, tool=2, invert=0, pos_state=1)),
        ("t_lift", dict(role=7, frame_kind=0, qual=0, cs=0, x=-1, y=-1, cx=-1, cy=-1,
                        prs=0, tilt=0xFFFF, az=0xFFFF, tool=2, invert=0, axis0=5, axis1=5)),
        # Eraser hover + ink (tilt must stay suppressed at 0, 0) + loss timeout via frame_kind=6.
        ("e_hov0", dict(role=1, frame_kind=7, qual=0, cs=2, x=12000, y=9000, cx=12000, cy=9000,
                        prs=0, tilt=3000, az=9000, tool=3, invert=1, pos_state=1)),
        ("e_p0",   dict(role=5, frame_kind=11, qual=0, cs=1, x=-1, y=-1, cx=-1, cy=-1,
                        prs=1500, tilt=0xFFFF, az=0xFFFF, tool=3, invert=1, axis0=5, axis1=5)),
        ("e_pos0", dict(role=1, frame_kind=7, qual=0, cs=2, x=12100, y=9050, cx=12100, cy=9050,
                        prs=0, tilt=3500, az=12000, tool=3, invert=1, pos_state=1)),
        ("e_p1",   dict(role=5, frame_kind=11, qual=0, cs=1, x=-1, y=-1, cx=-1, cy=-1,
                        prs=1600, tilt=0xFFFF, az=0xFFFF, tool=3, invert=1, axis0=5, axis1=5)),
        ("e_pos1", dict(role=1, frame_kind=7, qual=0, cs=2, x=12200, y=9100, cx=12200, cy=9100,
                        prs=0, tilt=4000, az=15000, tool=3, invert=1, pos_state=1)),
    ]
    for tag, kw in tilt_steps:
        step(tag, check_tilt=True, **kw)
    for k in range(5):
        step(f"e_loss{k}", role=0, frame_kind=6, qual=3, cs=2, x=-1, y=-1, cx=-1, cy=-1,
             prs=0, tilt=0xFFFF, az=0xFFFF, tool=3, invert=1, axis0=6, axis1=6, check_tilt=True)

    # Stress 1: 95-frame tilt/azimuth stroke (evicts >79-entry median window + 360deg wrap + deadband + SNR Kalman).
    x, y = 10000, 7000
    for k in range(95):
        snr = (0.35, 0.92, 0.65, 0.18)[(k // 10) % 4]
        prs = 800 + (k * 35) % 3200
        if k == 40:
            prs = 4096
        step(f"long_p{k}", role=5, frame_kind=11, qual=0, cs=1, x=-1, y=-1, cx=-1, cy=-1,
             prs=prs, tilt=0xFFFF, az=0xFFFF, tool=1, invert=0, axis0=5, axis1=5,
             check_tilt=True, snr=snr)
        x += 60 if (k % 30) < 15 else -45
        y += 35 if (k % 24) < 12 else -25
        tilt = 1500 + (k * 40) % 4500
        az = (35200 + k * 90) % 36000
        step(f"long_xy{k}", role=(1, 2)[k & 1], frame_kind=7, qual=0, cs=2,
             x=x, y=y, cx=x, cy=y, prs=0, tilt=tilt, az=az, tool=1, invert=0,
             pos_state=1, check_tilt=True, snr=snr)
    # Transition Kalman -> EMA hover before lift
    for k in range(12):
        step(f"long_hovp{k}", role=5, frame_kind=11, qual=0, cs=0, x=-1, y=-1, cx=-1, cy=-1,
             prs=0, tilt=0xFFFF, az=0xFFFF, tool=1, invert=0, axis0=5, axis1=5, check_tilt=True)
        x += 50
        y += 30
        step(f"long_hov{k}", role=(1, 2)[k & 1], frame_kind=7, qual=0, cs=2,
             x=x, y=y, cx=x, cy=y, prs=0, tilt=2000, az=500, tool=1, invert=0,
             pos_state=1, check_tilt=True)
    step("long_lift", role=7, frame_kind=0, qual=0, cs=0, x=-1, y=-1, cx=-1, cy=-1,
         prs=0, tilt=0xFFFF, az=0xFFFF, tool=1, invert=0, axis0=5, axis1=5, check_tilt=True)

    # Stress 2: Stationary jitter lock in hover (>10 frames within radius) + ink + breakout.
    for k in range(18):
        jx = 14000 + (k % 3) * 4
        jy = 9000 + ((k + 1) % 3) * 4
        step(f"jl_hov{k}", role=(1, 2)[k & 1], frame_kind=7, qual=0, cs=2,
             x=jx, y=jy, cx=jx, cy=jy, prs=0, tilt=0xFFFF, az=0xFFFF,
             tool=1, invert=0, pos_state=1, low_hover=1 if k < 4 else 0)
    for k in range(18):
        step(f"jl_p{k}", role=5, frame_kind=11, qual=0, cs=1, x=-1, y=-1, cx=-1, cy=-1,
             prs=1500 + (k % 2) * 5, tilt=0xFFFF, az=0xFFFF, tool=1, invert=0, axis0=5, axis1=5)
        jx = 14000 + (k % 2) * 3 if k < 14 else 14000 + (k - 13) * 150
        jy = 9000 + (k % 2) * 2 if k < 14 else 9000 + (k - 13) * 100
        step(f"jl_ink{k}", role=(1, 2)[k & 1], frame_kind=7, qual=0, cs=2,
             x=jx, y=jy, cx=jx, cy=jy, prs=0, tilt=0xFFFF, az=0xFFFF,
             tool=1, invert=0, pos_state=1, snr=0.8)
    step("jl_lift", role=7, frame_kind=0, qual=0, cs=0, x=-1, y=-1, cx=-1, cy=-1,
         prs=0, tilt=0xFFFF, az=0xFFFF, tool=1, invert=0, axis0=5, axis1=5)

    # Stress 3: Edge entry lookahead + edge clipping + fast edge exit extrapolation.
    for pen_type in (1, 2, 3, 4):
        for k in range(6):
            step(f"edge_in{pen_type}_p{k}", role=5, frame_kind=11, qual=0, cs=1,
                 x=-1, y=-1, cx=-1, cy=-1, prs=1200 + k * 100, tilt=0xFFFF, az=0xFFFF,
                 tool=1, invert=0, axis0=5, axis1=5, pen_type=pen_type)
            ex = 50 + k * 220
            ey = 8000 + k * 40
            step(f"edge_in{pen_type}_xy{k}", role=(1, 2)[k & 1], frame_kind=7, qual=0, cs=2,
                 x=ex, y=ey, cx=ex, cy=ey, prs=0, tilt=0xFFFF, az=0xFFFF,
                 tool=1, invert=0, pos_state=1, pen_type=pen_type, snr=0.75)
        # Sweep fast toward right edge (x_max = 27388) and lift right at edge
        for k in range(6):
            step(f"edge_out{pen_type}_p{k}", role=5, frame_kind=11, qual=0, cs=1,
                 x=-1, y=-1, cx=-1, cy=-1, prs=1800, tilt=0xFFFF, az=0xFFFF,
                 tool=1, invert=0, axis0=5, axis1=5, pen_type=pen_type)
            ex = 26200 + k * 210
            ey = 8300 + k * 30
            step(f"edge_out{pen_type}_xy{k}", role=(1, 2)[k & 1], frame_kind=7, qual=0, cs=2,
                 x=ex, y=ey, cx=ex, cy=ey, prs=0, tilt=0xFFFF, az=0xFFFF,
                 tool=1, invert=0, pos_state=1, pen_type=pen_type, snr=0.75)
        step(f"edge_out{pen_type}_lift", role=7, frame_kind=0, qual=0, cs=0,
             x=-1, y=-1, cx=-1, cy=-1, prs=0, tilt=0xFFFF, az=0xFFFF,
             tool=1, invert=0, axis0=5, axis1=5, pen_type=pen_type)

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
