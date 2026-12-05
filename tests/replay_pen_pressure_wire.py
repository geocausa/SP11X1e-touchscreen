# SPDX-License-Identifier: GPL-2.0
"""Replay raw type-11 CCP pressure windows against the local OLED Windows DLL."""
from __future__ import annotations

import argparse
import ctypes as ct
from pathlib import Path
import random
import struct

from tests.replay_pen_button_wire import WindowsButtonWireOracle, general_record
from tests.test_pen_ccp_c import (
    ButtonProfile, KernelPenCcpTests, PressureFskConfig, PressureResult, PressureTuning, Stream,
    capimg, fsk_pressure_records, record,
)
from tools.check_pen_pressure_oracle import SCRATCH, compare
from tools.check_pen_window_oracle import (
    FRAME_INPUT, FSK_DESCRIPTOR, FSK_FRAME, PRESSURE_SIGNAL, REPLAY_STATE, read_ccp_block,
)
from tools.pen_hasta_prototype import FskTone
from tools.read_pen_tuning import (
    TUNING_FIELDS, carrier_pairs, read_pen_pressure_threshold, read_pen_tuning,
    read_position_panel_config,
)


def make_pressure_window(rng: random.Random, pairs, word: int, coarse_bin: int | None,
                         strong_fsk: bool, ref_nonzero: bool) -> tuple:
    starts = rng.randrange(5, 25), rng.randrange(25, 49)
    rows = tuple([FskTone(start, (0,) * 9, (0,) * 9) for _ in range(16)] for start in starts)
    powers = [0] * 32
    if coarse_bin is not None:
        for bank, start in enumerate(starts):
            for b in range(6):
                amp = rng.randrange(120, 260) if b == coarse_bin else rng.randrange(0, 80)
                tone = FskTone(start, (amp,) * 9, (rng.randrange(-20, 21),) * 9)
                rows[bank][b] = tone
                powers[bank * 16 + b] = tone.power_at(4)
    elif ref_nonzero:
        powers[rng.choice((0, 3, 6, 16, 19, 22))] = rng.randrange(1, 500)

    # Populate 6 FSK pressure symbols (rows 7..15).
    ref_bank = rng.randrange(2)
    for sym, pair in enumerate(pairs):
        bit = (word >> (5 - sym)) & 1
        a, b = pair
        for bank, start in enumerate(starts):
            active = bank == ref_bank
            if a is not None:
                low = rng.randrange(100, 104) if strong_fsk else rng.randrange(10, 12)
                high = rng.randrange(148, 157) if strong_fsk else rng.randrange(12, 15)
                amp_a, amp_b = (low, high) if (bit if active else 1 - bit) else (high, low)
                for row, amp in ((a, amp_a), (b, amp_b)):
                    real = tuple((amp + rng.randrange(3)) * rng.choice((-1, 1)) for _ in range(9))
                    imag = tuple(rng.randrange(-3, 4) for _ in range(9))
                    tone = FskTone(start, real, imag)
                    rows[bank][row] = tone
                    powers[bank * 16 + row] = tone.power_at(4) if active else tone.power_at(4) // 8
            else:
                amp = (rng.randrange(150, 220) if bit else rng.randrange(2, 6)) if strong_fsk else rng.randrange(2, 12)
                real = tuple(amp * rng.choice((-1, 1)) for _ in range(9))
                imag = tuple(rng.randrange(-3, 4) for _ in range(9))
                tone = FskTone(start, real, imag)
                rows[bank][b] = tone
                powers[bank * 16 + b] = tone.power_at(4) if active else tone.power_at(4) // 8
    return rows, powers


def replay(dll: Path, kernel) -> None:
    tuning = read_pen_tuning(dll)
    oracle = WindowsButtonWireOracle(dll, tuning)
    reg, cpu = oracle.reg, oracle.cpu
    pairs = carrier_pairs(tuning, 5)
    threshold_bits = read_pen_pressure_threshold(dll)
    fsk = PressureFskConfig(
        gain=tuning[TUNING_FIELDS["fsk_power_gain"]],
        single_carrier_scale=tuning[TUNING_FIELDS["single_carrier_floor_scale"]],
        quiet_amplitude_scale=tuning[249],
        coherent_sum_gain=tuning[250],
        normalised_score_scale=tuning[TUNING_FIELDS["normalised_score_scale"]],
        correlation_power_gain=tuning[TUNING_FIELDS["correlation_power_gain"]],
        coherent_radius=tuning[TUNING_FIELDS["coherent_radius_default"]],
        coherent_radius_alt=tuning[TUNING_FIELDS["coherent_radius_alternate"]],
    )
    for idx, (a, b) in enumerate(pairs):
        fsk.carriers[idx][:] = (0xff if a is None else a, 0xff if b is None else b)
    profile = ButtonProfile()
    profile.pressure = PressureTuning(fsk, threshold_bits)
    stream = Stream()

    scratch = SCRATCH + 0x24000
    cpu.mem_map(scratch, 0x8000)
    receiver_state = scratch
    receiver_out = scratch + 0x2000
    project = scratch + 0x4000
    host_cfg = scratch + 0x6000
    cpu.mem_write(project, read_position_panel_config(dll))
    # Initialize native pressure subobject (+0x1320) with the OLED project config (+0x490) and identity curve.
    cpu.mem_write(host_cfg, struct.pack("<5I", 0, 1, 0, 0, 1))
    cpu.mem_write(receiver_state + 8, struct.pack("<Q", host_cfg + 0x100))
    oracle.call(0x358c8, receiver_state + 0x1320, receiver_state + 0x70, project + 0x490, host_cfg)
    compare("native OLED pressure threshold",
            struct.unpack("<I", cpu.mem_read(project + 0x6e0, 4))[0], threshold_bits, ())
    from unicorn import UC_HOOK_CODE

    def skip_position_refinement(uc, _addr, _size, _data):
        uc.reg_write(reg.UC_ARM64_REG_W0, 0)
        uc.reg_write(reg.UC_ARM64_REG_PC, uc.reg_read(reg.UC_ARM64_REG_LR))

    target = oracle.base + 0x2f078
    cpu.hook_add(UC_HOOK_CODE, skip_position_refinement, begin=target, end=target)

    def execute(start: int, stop: int, context: tuple) -> None:
        cpu.emu_start(oracle.base + start, oracle.base + stop, count=4000)
        compare("native pressure handoff", cpu.reg_read(reg.UC_ARM64_REG_PC), oracle.base + stop, context)

    rng = random.Random(0x36cb8)
    contacts_seen = set()
    for case in range(1024):
        kind = (0x58, 0x80)[case % 2]
        qualifier = rng.choice((0, 0, 0, 0, 1, 2, 3, 4))
        ring_code = rng.choice((0, 0, 0, 1, 2, 3))
        digital_only = 1 if case % 7 == 0 else 0
        word = 0 if case % 5 == 0 else rng.randrange(64)
        coarse_bin = None if case % 6 == 0 else rng.randrange(6)
        strong_fsk = case % 4 != 3
        ref_nonzero = bool(case & 1)
        rows, powers = make_pressure_window(rng, pairs, word, coarse_bin, strong_fsk, ref_nonzero)
        freq_mask = (0x7f if coarse_bin is not None else 0) | 0xff80
        if case % 9 == 0:
            masks = (0x7f, 0xff80)
        else:
            masks = (freq_mask, freq_mask)
        block = general_record(case + 1) + b"".join(fsk_pressure_records(
            rows, powers, [30] * 32, [1] * 8, kind, (case + 1) & 255,
            masks=masks, digital_mode=3, window_type=11, cycle=case // 4 + 1,
            chip=5, qualifier=qualifier, ring_code=ring_code, digital_only=digital_only,
        ))

        read_ccp_block(oracle, block)
        oracle.call(0x67730, REPLAY_STATE)
        compare("native pressure frame ready", cpu.reg_read(reg.UC_ARM64_REG_W0), 1, (case,))
        cpu.mem_write(receiver_out, bytes(368))
        cpu.reg_write(reg.UC_ARM64_REG_X19, receiver_out)
        cpu.reg_write(reg.UC_ARM64_REG_X20, receiver_state)
        cpu.reg_write(reg.UC_ARM64_REG_X21, FRAME_INPUT)
        execute(0x36f68, 0x3702c, (case, "meta"))

        if qualifier in (2, 3, 4):
            cpu.reg_write(reg.UC_ARM64_REG_X19, receiver_out)
            cpu.reg_write(reg.UC_ARM64_REG_X21, FRAME_INPUT)
            cpu.reg_write(reg.UC_ARM64_REG_X27, 1)
            execute(0x37618, 0x37678, (case, "rejected"))
        else:
            # Native role-5 path: companion check -> optional FSK -> 0x36cb8 pressure receiver.
            fsk_enabled = ring_code < 2 or ring_code > 4
            cpu.mem_write(receiver_state + 0x15b8, bytes((int(fsk_enabled),)))
            cpu.mem_write(PRESSURE_SIGNAL, bytes(64))
            if ring_code <= 1:
                cpu.mem_write(FSK_FRAME, bytes(96))
                cpu.mem_write(FSK_DESCRIPTOR, bytes(104))
                oracle.call(0x26830, SCRATCH, FRAME_INPUT, FSK_FRAME, FSK_DESCRIPTOR)
                oracle.call(0x26910, SCRATCH, PRESSURE_SIGNAL, FSK_DESCRIPTOR, instruction_limit=50000)
            oracle.call(0x36cb8, receiver_state, FRAME_INPUT, receiver_out, PRESSURE_SIGNAL)

        native_pressure, = struct.unpack("<H", cpu.mem_read(receiver_out + 116, 2))
        native_contact = cpu.mem_read(receiver_out + 202, 1)[0]
        contacts_seen.add(native_contact)

        report = capimg(case + 1, [(0xff00, block)])
        compare("stream pressure ingest",
                kernel.g6ts_pen_stream_ingest(ct.byref(stream), report, len(report), ct.byref(profile)),
                1, (case,))
        compare("native HEAT pressure and contact state",
                (native_pressure, native_contact),
                (stream.pressure_result.pressure, stream.pressure_result.contact_state),
                (case, qualifier, ring_code, digital_only, word, coarse_bin, strong_fsk, masks))

        if case % 64 == 63:
            lift = record(0x63, b"\x01\0\0\0")
            report = capimg(case + 2, [(0xff00, lift)])
            compare("stream lift ingest",
                    kernel.g6ts_pen_stream_ingest(ct.byref(stream), report, len(report), ct.byref(profile)),
                    1, (case,))
            oracle.call(0x35c88, receiver_state + 0x1320)

    compare("pressure contact states covered", contacts_seen, {0, 1, 2}, ())

    # Replay modes 0, 1, 2, and 3 (coherent, normalised, FSK fallback, and
    # mode-3 auto-switch) through the same native type-11 wire pipeline.
    alt_rng = random.Random(0x27998)
    modes_seen = set()
    for case in range(512):
        mode = case % 4
        regime = (case // 4) % 5
        starts = (alt_rng.randrange(5, 22), alt_rng.randrange(22, 42))
        peak_off = alt_rng.randrange(2, 7)
        rows = ([], [])
        powers = [0] * 32
        amps = [0] * 32
        for bank in range(2):
            for r in range(16):
                if regime == 0:
                    amp = alt_rng.randrange(150, 350) if (r % 2 == (case & 1)) else alt_rng.randrange(5, 25)
                elif regime == 1:
                    amp = alt_rng.randrange(150, 350) if (r % 2 == (case & 1)) else alt_rng.randrange(70, 140)
                elif regime == 2:
                    if bank == 0:
                        amp = alt_rng.randrange(150, 350) if (r % 2 == (case & 1)) else alt_rng.randrange(70, 140)
                    else:
                        amp = alt_rng.randrange(150, 350) if (r % 2 == (case & 1)) else alt_rng.randrange(5, 25)
                elif regime == 3:
                    amp = alt_rng.randrange(20, 120)
                else:
                    amp = alt_rng.randrange(140, 180) if (r % 2 == (case & 1)) else alt_rng.randrange(100, 130)
                sign = alt_rng.choice((-1, 1))
                re = tuple(
                    int(sign * max(0, amp * (1.0, 0.85, 0.55, 0.25, 0.1)[min(abs(j - peak_off), 4)] +
                                   alt_rng.randrange(-8, 9)))
                    for j in range(9)
                )
                im = tuple(
                    int(alt_rng.randrange(-25, 26) * (1.0, 0.85, 0.55, 0.25, 0.1)[min(abs(j - peak_off), 4)])
                    for j in range(9)
                )
                tone = FskTone(starts[bank], re, im)
                rows[bank].append(tone)
                powers[bank * 16 + r] = tone.power_at(4)
                amps[bank * 16 + r] = alt_rng.randrange(10, 60) if regime == 3 else alt_rng.randrange(40, 180)
        thresholds = [alt_rng.randrange(50, 400) for _ in range(8)]
        limits = record(0x5D, struct.pack("<4x4B4x", starts[0], starts[0] + 6, starts[1], starts[1] + 6))
        block = general_record(2000 + case) + b"".join(fsk_pressure_records(
            rows, powers, amps, thresholds, 0x80, (case + 1) & 255,
            masks=(0xffff, 0xffff), digital_mode=mode, window_type=11,
            cycle=1000 + case, chip=5, qualifier=0, ring_code=0, digital_only=case % 2,
        )) + limits
        read_ccp_block(oracle, block)
        oracle.call(0x67730, REPLAY_STATE)
        cpu.mem_write(receiver_out, bytes(368))
        cpu.reg_write(reg.UC_ARM64_REG_X19, receiver_out)
        cpu.reg_write(reg.UC_ARM64_REG_X20, receiver_state)
        cpu.reg_write(reg.UC_ARM64_REG_X21, FRAME_INPUT)
        execute(0x36f68, 0x3702c, (case, "alt-meta"))
        cpu.mem_write(receiver_state + 0x15b8, b"\x01")
        cpu.mem_write(PRESSURE_SIGNAL, bytes(64))
        cpu.mem_write(FSK_FRAME, bytes(96))
        cpu.mem_write(FSK_DESCRIPTOR, bytes(104))
        oracle.call(0x26830, SCRATCH, FRAME_INPUT, FSK_FRAME, FSK_DESCRIPTOR)
        oracle.call(0x26910, SCRATCH, PRESSURE_SIGNAL, FSK_DESCRIPTOR, instruction_limit=80000)
        modes_seen.add((mode, struct.unpack("<I", cpu.mem_read(PRESSURE_SIGNAL + 44, 4))[0]))
        oracle.call(0x36cb8, receiver_state, FRAME_INPUT, receiver_out, PRESSURE_SIGNAL)
        native_pressure, = struct.unpack("<H", cpu.mem_read(receiver_out + 116, 2))
        native_contact = cpu.mem_read(receiver_out + 202, 1)[0]
        report = capimg(2000 + case, [(0xff00, block)])
        compare("stream alt-mode pressure ingest",
                kernel.g6ts_pen_stream_ingest(ct.byref(stream), report, len(report), ct.byref(profile)),
                1, (case, mode, regime))
        compare("native HEAT alt-mode pressure and contact state",
                (native_pressure, native_contact),
                (stream.pressure_result.pressure, stream.pressure_result.contact_state),
                (case, mode, regime))
    compare("all four digital pressure modes exercised", {m for m, _ in modes_seen}, {0, 1, 2, 3}, ())
    print("Native HEAT pressure wire handoff: 1,024 mode-3 + 512 multi-mode (0..3) type-11 windows matched")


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
