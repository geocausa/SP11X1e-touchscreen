# SPDX-License-Identifier: GPL-2.0
"""Replay raw type-10 CCP windows through the installed OLED button receiver."""
from __future__ import annotations

import argparse
import ctypes as ct
from pathlib import Path
import random
import struct

from tests.test_pen_ccp_c import (
    ButtonFskConfig, ButtonHalf, ButtonProfile, Frame, KernelPenCcpTests, Stream,
    capimg, fsk_pressure_records, record,
)
from tools.check_pen_pressure_oracle import SCRATCH, STOP, WindowsPenOracle, compare
from tools.check_pen_signal_oracle import bits
from tools.check_pen_window_oracle import (
    AFTER_CCP_DISPATCH, FRAME_AREA, FRAME_INPUT, FSK_CONFIG, FSK_DESCRIPTOR, FSK_FRAME,
    PANEL, PRESSURE_SIGNAL, REPLAY_STATE, SLOT_BASE, SLOT_STRIDE, check_registered_handlers,
    read_ccp_block,
)
from tools.pen_hasta_prototype import FskTone, encode_hamming16_11_odd
from tools.read_pen_tuning import (
    TUNING_FIELDS, carrier_pairs, position_panel_geometry, read_pen_button_thresholds, read_pen_tuning,
    read_position_panel_config,
)

HALF_ORDER = (15, 14, 13, 12, 7, 6, 5, 4), (11, 10, 9, 8, 3, 2, 1, 0)


class WindowsButtonWireOracle(WindowsPenOracle):
    def __init__(self, dll: Path, tuning: bytes):
        from unicorn import UC_HOOK_CODE

        super().__init__(dll)
        cpu = self.cpu
        cpu.mem_map(SCRATCH + 0x10000, 0x2000)
        cpu.mem_map(FRAME_AREA, 0x10000)
        check_registered_handlers(self)
        cpu.mem_write(REPLAY_STATE + 35, struct.pack("<Q", FRAME_AREA))
        cpu.mem_write(REPLAY_STATE + 59, struct.pack("<Q", PANEL))
        counts = position_panel_geometry(read_position_panel_config(dll)).antenna_counts
        cpu.mem_write(PANEL, struct.pack("<HH", *counts))
        cpu.mem_write(FSK_CONFIG, tuning)
        callbacks = FRAME_AREA + 0xF800
        return_stub = callbacks + 0x40
        cpu.mem_write(return_stub, bytes.fromhex("c0035fd6"))
        cpu.mem_write(callbacks, struct.pack("<4Q", callbacks + 8,
                                                      return_stub, return_stub, return_stub))
        cpu.mem_write(REPLAY_STATE + 0x666E, struct.pack("<Q", callbacks))
        cpu.mem_write(self.base + 0x7F6480, struct.pack("<Q", return_stub))
        # Type-6 metadata also invokes an optional host feedback callback.
        thread, slots, tls = (SCRATCH + x for x in (0x1100, 0x1200, 0x1300))
        tls_index, = struct.unpack("<I", cpu.mem_read(self.base + 0x9160B8, 4))
        cpu.mem_write(thread + 88, struct.pack("<Q", slots))
        cpu.mem_write(slots + 8 * tls_index, struct.pack("<Q", tls))
        cpu.reg_write(self.reg.UC_ARM64_REG_X18, thread)
        for rva, callback in ((0x7EB158, self.clear), (AFTER_CCP_DISPATCH, self.after_dispatch),
                              (0x62998, self.skip_feedback)):
            target = self.base + rva
            cpu.hook_add(UC_HOOK_CODE, callback, begin=target, end=target)
        self.call(0x262C0, SCRATCH, FSK_FRAME, FSK_CONFIG, 0, 0)
        self.manager = FRAME_AREA + 0x5000
        self.receiver = FRAME_AREA + 0x7000
        self.downlink = self.manager + 0x1468
        self.descriptor = self.receiver + 0x200
        self.output = self.receiver + 0x300
        self.thresholds = read_pen_button_thresholds(dll)
        cpu.mem_write(FRAME_AREA + 0x2CA0, struct.pack("<HH", *self.thresholds))
        cpu.reg_write(self.reg.UC_ARM64_REG_X19, self.manager - 0x540)
        cpu.reg_write(self.reg.UC_ARM64_REG_X20, FRAME_AREA)
        cpu.emu_start(self.base + 0x6C514, self.base + 0x6C544, count=20)
        compare("native initializer call", cpu.reg_read(self.reg.UC_ARM64_REG_PC), self.base + 0x6C544, ())
        config = cpu.reg_read(self.reg.UC_ARM64_REG_X4)
        self.call(0x234C8, self.downlink, config)
        config, = struct.unpack("<Q", cpu.mem_read(self.downlink + 208, 8))
        compare("native initialized button thresholds", struct.unpack("<HH", cpu.mem_read(config, 4)),
                self.thresholds, ())
        cpu.mem_write(self.manager + 5624, b"\x01")
        cpu.mem_write(self.manager + 5628, struct.pack("<I", 0xFFFFFFFF))

    def clear(self, cpu, _address, _size, _data):
        reg = self.reg
        address = cpu.reg_read(reg.UC_ARM64_REG_X0)
        value = cpu.reg_read(reg.UC_ARM64_REG_X1) & 0xFF
        size = cpu.reg_read(reg.UC_ARM64_REG_X2)
        if size not in (280, 576):
            raise RuntimeError(f"unexpected CCP clear length {size}")
        cpu.mem_write(address, bytes((value,)) * size)
        cpu.reg_write(reg.UC_ARM64_REG_PC, cpu.reg_read(reg.UC_ARM64_REG_LR))

    def skip_feedback(self, cpu, _address, _size, _data):
        cpu.reg_write(self.reg.UC_ARM64_REG_PC, cpu.reg_read(self.reg.UC_ARM64_REG_LR))

    def after_dispatch(self, cpu, _address, _size, _data):
        cpu.reg_write(self.reg.UC_ARM64_REG_PC, STOP)

    def receive(self, block: bytes, role: int, slot: int, frame_counter: int, cycle: int,
                qualifier: int = 0) -> tuple[list[int], list[int]]:
        cpu = self.cpu
        read_ccp_block(self, block)
        saved_slot = struct.unpack("<I", cpu.mem_read(REPLAY_STATE + SLOT_BASE + slot * SLOT_STRIDE, 4))[0]
        self.call(0x67730, REPLAY_STATE)
        compare("native CCP frame ready", cpu.reg_read(self.reg.UC_ARM64_REG_W0), 1, (role, slot))
        compare("native CCP slot and frame role",
                (saved_slot, cpu.mem_read(FRAME_INPUT + 24, 1)[0]),
                (0x928, role), (role, slot))
        compare("native general frame counter", struct.unpack("<I", cpu.mem_read(FRAME_INPUT + 0x1310, 4))[0],
                frame_counter, (role, slot))
        # Execute the host copy from the assembled frame into the pen
        # manager input, then the cycle-change branch in that manager.
        reg = self.reg
        cpu.reg_write(reg.UC_ARM64_REG_X19, self.receiver - 0x200)
        cpu.reg_write(reg.UC_ARM64_REG_X20, FRAME_INPUT)
        cpu.emu_start(self.base + 0x6DAEC, self.base + 0x6DAF4, count=2)
        compare("manager cycle source", struct.unpack("<I", cpu.mem_read(self.receiver + 24, 4))[0],
                cycle, (role, slot))
        cpu.reg_write(reg.UC_ARM64_REG_X0, self.manager)
        cpu.reg_write(reg.UC_ARM64_REG_X2, self.receiver)
        cpu.emu_start(self.base + 0xADBC, self.base + 0xADF0, count=20)
        compare("manager cycle handoff", cpu.reg_read(reg.UC_ARM64_REG_PC), self.base + 0xADF0, (role, slot))
        # Run the native receiver's per-chip metadata forwarding up to
        # its first role-specific branch.
        receiver_state = FRAME_AREA + 0x9000
        cpu.reg_write(reg.UC_ARM64_REG_X19, self.receiver)
        cpu.reg_write(reg.UC_ARM64_REG_X20, receiver_state)
        cpu.reg_write(reg.UC_ARM64_REG_X21, FRAME_INPUT)
        cpu.emu_start(self.base + 0x36F68, self.base + 0x3702C, count=100)
        compare("native receiver metadata path", cpu.reg_read(reg.UC_ARM64_REG_PC),
                self.base + 0x3702C, (role, slot))
        compare("manager-facing detector role and qualifier",
                (cpu.mem_read(self.receiver + 176, 1)[0], cpu.mem_read(self.receiver + 200, 1)[0]),
                (role, qualifier), (role, slot))
        cpu.mem_write(FSK_FRAME, bytes(96))
        cpu.mem_write(FSK_DESCRIPTOR, bytes(104))
        self.call(0x26830, SCRATCH, FRAME_INPUT, FSK_FRAME, FSK_DESCRIPTOR)
        if role == 0:
            # Only the carrier-table selection from the cycle marker is
            # needed to seed the button receiver's saved mode.
            self.call(0x25FC0, SCRATCH, FSK_DESCRIPTOR, PRESSURE_SIGNAL)
        else:
            self.call(0x26910, SCRATCH, PRESSURE_SIGNAL, FSK_DESCRIPTOR, instruction_limit=50000)
        compare("cached digital receiver mode", struct.unpack("<I", cpu.mem_read(SCRATCH + 1448, 4))[0],
                3, (role, slot))
        if role == 0:
            return [], []
        compare("native type-10 selected carrier path", tuple(cpu.mem_read(PRESSURE_SIGNAL + 40, 9)),
                (8, 0, 0, 0, 3, 0, 0, 0, 1), (slot, cycle))
        native = bytes(cpu.mem_read(PRESSURE_SIGNAL, 40))
        return list(native[32:]), list(struct.unpack_from("<8i", native))


    def dispatch(self, expected_half: int) -> tuple[bool, bool, int]:
        cpu = self.cpu
        prepared = bytearray(cpu.mem_read(PRESSURE_SIGNAL, 52))
        prepared[41] = cpu.mem_read(FRAME_INPUT + 30, 1)[0]
        cpu.mem_write(self.receiver + 228, bytes(prepared))
        self.call(0xA2A8, self.manager, self.descriptor, self.receiver)
        compare("native manager half", cpu.mem_read(self.descriptor + 17, 1)[0], expected_half, ())
        self.call(0x23E08, self.downlink, self.output, self.descriptor)
        result = cpu.mem_read(self.output, 36)
        code, = struct.unpack("<I", cpu.mem_read(self.downlink + 200, 4))
        return bool(result[17]), bool(result[34]), code


def general_record(cycle: int) -> bytes:
    return record(0x57, struct.pack("<IIH54x", cycle, 0, 0))


def make_half(
    rng: random.Random, pairs, word: list[int], order: tuple[int, ...], reference_bank: int,
) -> tuple:
    starts = rng.randrange(5, 25), rng.randrange(25, 49)
    rows = tuple([FskTone(start, (0,) * 9, (0,) * 9)] * 16 for start in starts)
    powers = [0] * 32
    for symbol, (pair, index) in enumerate(zip(pairs, order)):
        for bank, start in enumerate(starts):
            active = bank == (reference_bank ^ (symbol >= 4))
            low, high = rng.randrange(100, 104), rng.randrange(148, 157)
            bit = word[index] if active else 1 - word[index]
            for row, amplitude in zip(pair, (low, high) if bit else (high, low)):
                real = tuple((amplitude + rng.randrange(4)) * rng.choice((-1, 1)) for _ in range(9))
                imag = tuple(rng.randrange(-4, 5) for _ in range(9))
                tone = FskTone(start, real, imag)
                rows[bank][row] = tone
                powers[bank * 16 + row] = tone.power_at(4) if active else tone.power_at(4) // 8
    return rows, powers


def replay(dll: Path, kernel) -> None:
    tuning = read_pen_tuning(dll)
    oracle = WindowsButtonWireOracle(dll, tuning)
    pairs = carrier_pairs(tuning, 4)
    if len(pairs) != 8 or any(None in pair for pair in pairs):
        raise ValueError("expected the OLED project's eight paired button carriers")
    config = ButtonFskConfig(
        gain=tuning[TUNING_FIELDS["fsk_power_gain"]],
        quiet_amplitude_scale=tuning[249],
        coherent_sum_gain=tuning[250],
        normalised_score_scale=tuning[TUNING_FIELDS["normalised_score_scale"]],
        correlation_power_gain=tuning[TUNING_FIELDS["correlation_power_gain"]],
        coherent_radius=tuning[TUNING_FIELDS["coherent_radius_default"]],
        coherent_radius_alt=tuning[TUNING_FIELDS["coherent_radius_alternate"]],
    )
    for index, pair in enumerate(pairs):
        config.carriers[index][:] = pair
    rng = random.Random(0x26910)
    profile = ButtonProfile(config, *oracle.thresholds)
    stream = Stream()
    pairs_seen = messages_seen = windows_seen = 0

    def ingest(block: bytes, scan: int) -> int:
        report = capimg(scan, [(0xff00, block)])
        return kernel.g6ts_pen_stream_ingest(ct.byref(stream), report, len(report), ct.byref(profile))

    for case in range(512):
        cycle = (0xFFFFFF80 + case) & 0xFFFFFFFF
        frame_counter = case * 3
        kind = (0x58, 0x80)[case % 2]
        word = encode_hamming16_11_odd(6, bits(case % 64, 6))
        bank = (case >> 1) & 1
        rows, powers = make_half(rng, pairs, word, HALF_ORDER[0], bank)
        marker = fsk_pressure_records(rows, powers, [30] * 32, [1] * 8, kind, 0, window_type=6, cycle=cycle, chip=0)
        start = general_record(frame_counter) + record(0x5B, bytes(464)) + b"".join(marker)
        oracle.receive(start, 0, 0, frame_counter, cycle)
        compare("kernel cycle marker", ingest(start, frame_counter), 0, (case,))
        compare("kernel cycle mode", stream.button.mode, 3, (case,))
        for half, order in enumerate(HALF_ORDER):
            if half == 1 and case % 29 == 0:
                continue
            rows, powers = make_half(rng, pairs, word, order, bank ^ half)
            # The same window ID can be repeated in the protocol. Windows
            # still alternates its logical halves for complete same-cycle windows.
            duplicate = half == 1 and case % 31 == 0
            window = (case * 2 + (0 if duplicate else half) + 6) & 255
            mode = (case + half) % 4
            qualifier = (case + half) & 1
            thresholds = [rng.randrange(1, 4) for _ in range(8)]
            scan = frame_counter + half + 1
            block = general_record(scan) + b"".join(fsk_pressure_records(
                rows, powers, [28 + (row % 5) for row in range(32)], thresholds, kind,
                window, masks=(case & 1, 1), digital_mode=mode, window_type=10, cycle=cycle, chip=4, qualifier=qualifier,
            ))
            native_bits, strengths = oracle.receive(block, 4, 3 if duplicate else half + 3, scan, cycle, qualifier)
            valid, decoded, code = oracle.dispatch(half + 6)
            windows_seen += 1
            pairs_seen += valid
            messages_seen += decoded

            buffer = ct.create_string_buffer(block)
            frame = Frame()
            result = kernel.g6ts_pen_ccp_parse(buffer, len(block), ct.byref(frame))
            compare("kernel type-10 raw frame", (4, cycle, scan, mode, True, 4, qualifier),
                    (result, frame.cycle, frame.frame_counter, frame.digital_receiver_mode,
                     frame.frame_counter_present, frame.chip, frame.qualifier), (case, half))
            symbols = ButtonHalf()
            result = kernel.g6ts_pen_decode_button_half(ct.byref(frame), ct.byref(config), 3, ct.byref(symbols))
            compare("kernel selected carrier symbols",
                    (0, sum(bit << i for i, bit in enumerate(native_bits)), tuple(strengths)),
                    (result, symbols.bits, tuple(symbols.strength)), (case, half))
            compare("kernel button ingress", ingest(block, scan), 1, (case, half))
            compare("native button pairing", (pairs_seen, messages_seen, code, half == 0),
                    (stream.button_pairs, stream.button_messages, stream.button.state.code, stream.button.expect_second),
                    (case, half))
    # Replay all four digital receiver modes (0, 1, 2, 3) on type-10 button windows.
    alt_rng = random.Random(0x27f60)
    alt_matched = 0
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
        cycle = 5000 + case
        marker = general_record(10000 + case * 2) + record(0x5B, bytes(464)) + b"".join(fsk_pressure_records(
            rows, powers, amps, thresholds, 0x80, 0, masks=(0xffff, 0xffff),
            digital_mode=mode, window_type=6, cycle=cycle, chip=0,
        ))
        read_ccp_block(oracle, marker)
        oracle.call(0x67730, REPLAY_STATE)
        oracle.cpu.mem_write(FSK_FRAME, bytes(96))
        oracle.cpu.mem_write(FSK_DESCRIPTOR, bytes(104))
        oracle.call(0x26830, SCRATCH, FRAME_INPUT, FSK_FRAME, FSK_DESCRIPTOR)
        oracle.call(0x25FC0, SCRATCH, FSK_DESCRIPTOR, PRESSURE_SIGNAL)
        block = general_record(10000 + case * 2 + 1) + b"".join(fsk_pressure_records(
            rows, powers, amps, thresholds, 0x80, 6 + (case % 8), masks=(0xffff, 0xffff),
            digital_mode=mode, window_type=10, cycle=cycle, chip=4, qualifier=0,
        )) + limits
        read_ccp_block(oracle, block)
        oracle.call(0x67730, REPLAY_STATE)
        oracle.cpu.mem_write(FSK_FRAME, bytes(96))
        oracle.cpu.mem_write(FSK_DESCRIPTOR, bytes(104))
        oracle.call(0x26830, SCRATCH, FRAME_INPUT, FSK_FRAME, FSK_DESCRIPTOR)
        oracle.call(0x26910, SCRATCH, PRESSURE_SIGNAL, FSK_DESCRIPTOR, instruction_limit=80000)
        raw_out = bytes(oracle.cpu.mem_read(PRESSURE_SIGNAL, 52))
        w_valid = raw_out[48]
        w_str = tuple(struct.unpack_from("<8i", raw_out, 0))
        w_bits = sum(bit << i for i, bit in enumerate(raw_out[32:40]))
        buf = ct.create_string_buffer(block)
        frame = Frame()
        compare("alt-mode button parse", kernel.g6ts_pen_ccp_parse(buf, len(block), ct.byref(frame)), 4, (case, mode))
        symbols = ButtonHalf()
        krc = kernel.g6ts_pen_decode_button_half(ct.byref(frame), ct.byref(config), mode, ct.byref(symbols))
        compare("alt-mode button valid", bool(w_valid), krc == 0, (case, mode, regime))
        if w_valid:
            compare("alt-mode button symbols", (w_bits, w_str), (symbols.bits, tuple(symbols.strength)), (case, mode, regime))
        alt_matched += 1
    print(f"Button ingress: {windows_seen:,} mode-3 + {alt_matched} multi-mode (0..3) type-10 windows and {pairs_seen} native pair decisions matched")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dll", type=Path)
    args = parser.parse_args()
    KernelPenCcpTests.setUpClass()
    try:
        replay(args.dll, KernelPenCcpTests.ccp)
    finally:
        KernelPenCcpTests.tearDownClass()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
