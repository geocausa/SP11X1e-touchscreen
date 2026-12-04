# SPDX-License-Identifier: GPL-2.0
"""Replay raw type-10 CCP windows through the installed OLED button receiver."""
from __future__ import annotations

import argparse
import ctypes as ct
from pathlib import Path
import random
import struct

from tests.test_pen_ccp_c import (
    ButtonFskConfig, ButtonHalf, ButtonMessage, ButtonState, Frame, KernelPenCcpTests, fsk_pressure_records, record,
)
from tools.check_pen_pressure_oracle import BANK, SCRATCH, STOP, WindowsPenOracle, compare
from tools.check_pen_signal_oracle import WindowsSignalOracle, bits
from tools.check_pen_window_oracle import (
    AFTER_CCP_DISPATCH, FRAME_AREA, FRAME_INPUT, FSK_CONFIG, FSK_DESCRIPTOR, FSK_FRAME,
    PANEL, PRESSURE_SIGNAL, REPLAY_STATE, SLOT_BASE, SLOT_STRIDE, check_registered_handlers,
    read_ccp_block,
)
from tools.pen_hasta_prototype import FskTone, encode_hamming16_11_odd
from tools.read_pen_tuning import (
    TUNING_FIELDS, carrier_pairs, position_panel_geometry, read_pen_tuning, read_position_panel_config,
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

    def receive(self, block: bytes, role: int, slot: int, cycle: int) -> tuple[list[int], list[int]]:
        cpu = self.cpu
        read_ccp_block(self, block)
        saved_slot = struct.unpack("<I", cpu.mem_read(REPLAY_STATE + SLOT_BASE + slot * SLOT_STRIDE, 4))[0]
        self.call(0x67730, REPLAY_STATE)
        compare("native CCP frame ready", cpu.reg_read(self.reg.UC_ARM64_REG_W0), 1, (role, slot))
        compare("native CCP slot and frame role",
                (saved_slot, cpu.mem_read(FRAME_INPUT + 24, 1)[0]),
                (0x928, role), (role, slot))
        compare("native frame cycle counter", struct.unpack("<I", cpu.mem_read(FRAME_INPUT + 0x1310, 4))[0],
                cycle, (role, slot))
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
    dispatcher = WindowsSignalOracle(dll)
    pairs = carrier_pairs(tuning, 4)
    if len(pairs) != 8 or any(None in pair for pair in pairs):
        raise ValueError("expected the OLED project's eight paired button carriers")
    config = ButtonFskConfig(gain=tuning[TUNING_FIELDS["fsk_power_gain"]])
    for index, pair in enumerate(pairs):
        config.carriers[index][:] = pair
    rng = random.Random(0x26910)
    state = ButtonState()
    for case in range(512):
        cycle = (0xFFFFFF80 + case) & 0xFFFFFFFF
        kind = (0x58, 0x80)[case % 2]
        word = encode_hamming16_11_odd(6, bits(case % 64, 6))
        bank = (case >> 1) & 1
        rows, powers = make_half(rng, pairs, word, HALF_ORDER[0], bank)
        # The preceding raw type-6 window selects the saved mode and primes
        # the native raw slot router. Both raw type-10 slots inherit mode 3.
        marker = fsk_pressure_records(rows, powers, [30] * 32, [1] * 8, kind, 0, window_type=6)
        oracle.receive(general_record(cycle) + record(0x5B, bytes(464)) + b"".join(marker), 0, 0, cycle)
        windows, halves = [], []
        for half, order in enumerate(HALF_ORDER):
            rows, powers = make_half(rng, pairs, word, order, bank ^ half)
            window = (case * 2 + half + 6) & 255
            mode = (case + half) % 4
            thresholds = [rng.randrange(1, 4) for _ in range(8)]
            block = general_record(cycle) + b"".join(fsk_pressure_records(
                rows, powers, [28 + (row % 5) for row in range(32)], thresholds, kind,
                window, masks=(case & 1, 1), digital_mode=mode, window_type=10,
            ))
            native_bits, strengths = oracle.receive(block, 4, half + 3, cycle)
            windows.append((native_bits, strengths))

            buffer = ct.create_string_buffer(block)
            frame = Frame()
            result = kernel.g6ts_pen_ccp_parse(buffer, len(block), ct.byref(frame))
            compare("kernel type-10 raw frame", (4, cycle, mode, True),
                    (result, frame.frame_counter, frame.digital_receiver_mode, frame.frame_counter_present),
                    (case, half))
            symbols = ButtonHalf()
            result = kernel.g6ts_pen_decode_button_half(ct.byref(frame), ct.byref(config), 3, ct.byref(symbols))
            compare("kernel selected carrier symbols",
                    (0, sum(bit << i for i, bit in enumerate(native_bits)), tuple(strengths)),
                    (result, symbols.bits, tuple(symbols.strength)), (case, half))
            halves.append(symbols)

        dispatcher.downlink_pair(windows, 100, 100, retain_button_state=True)
        native = dispatcher.cpu.mem_read(BANK, 36)
        message = ButtonMessage()
        kernel.g6ts_pen_decode_button(ct.byref(state), ct.byref(halves[0]), ct.byref(halves[1]), 100, 100,
                                      ct.byref(message))
        code, = struct.unpack_from("<I", native, 12)
        compare("button decision after raw FSK", (code, bool(native[34])), (message.code, message.decoded), (case,))
    print("Button FSK: 1,024 raw type-10 windows and 512 paired messages matched")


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
