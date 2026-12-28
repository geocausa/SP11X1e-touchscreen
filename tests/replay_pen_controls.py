# SPDX-License-Identifier: GPL-2.0
"""Check paired downlink button words and tool selection against the local Windows DLL."""
from __future__ import annotations

import argparse
import ctypes as ct
import math
from pathlib import Path
import random
import struct

from tests.test_pen_ccp_c import (
    ButtonHalf, ButtonMessage, ButtonState, Controls, ControlSample, ControlTuning,
    DownlinkState, KernelPenCcpTests,
)
from tools.check_pen_pressure_oracle import BANK, SCRATCH, STATE, WINDOW, WindowsPenOracle, compare
from tools.check_pen_signal_oracle import WindowsSignalOracle, bits
from tools.pen_hasta_prototype import compute_crc4_itut, encode_hamming16_11_odd
from tools.read_pen_tuning import read_pen_control_tuning, read_position_panel_config


class WindowsControlsOracle(WindowsPenOracle):
    def __init__(self, dll: Path):
        from unicorn import UC_HOOK_CODE

        super().__init__(dll)
        self.manager = SCRATCH + 0x4000
        self.project = SCRATCH + 0x6000
        self.setup = bytearray(read_position_panel_config(dll))
        self.message = bytes(36)
        for rva in (0x1FC98, 0xA794, 0x23E08):
            target = self.base + rva
            self.cpu.hook_add(UC_HOOK_CODE, self.supply_digital_message, begin=target, end=target)

    def supply_digital_message(self, cpu, address, _size, _data):
        reg = self.reg
        if address == self.base + 0xA794:
            cpu.reg_write(reg.UC_ARM64_REG_PC, address + 4)
            return
        if address == self.base + 0x23E08:
            cpu.mem_write(cpu.reg_read(reg.UC_ARM64_REG_X1), self.message)
        else:
            cpu.reg_write(reg.UC_ARM64_REG_W0, 1)
        cpu.reg_write(reg.UC_ARM64_REG_PC, cpu.reg_read(reg.UC_ARM64_REG_LR))

    def start(self, mapping: tuple[int, int]) -> None:
        self.setup[0x6DC:0x6DE] = bytes(mapping)
        self.cpu.mem_write(self.project, bytes(self.setup))
        cpu, reg = self.cpu, self.reg
        cpu.mem_write(self.manager, bytes(0x1640))
        cpu.reg_write(reg.UC_ARM64_REG_X19, self.manager - 0x540)
        cpu.reg_write(reg.UC_ARM64_REG_X20, self.project)
        cpu.reg_write(reg.UC_ARM64_REG_SP, SCRATCH + 0x8000)
        for start, stop in ((0x6C514, 0x6C544), (0xA008, 0xA164)):
            cpu.emu_start(self.base + start, self.base + stop, count=150)
            if cpu.reg_read(reg.UC_ARM64_REG_PC) != self.base + stop:
                raise RuntimeError("Windows did not initialize the pen control project")
        config, = struct.unpack("<Q", cpu.mem_read(self.manager, 8))
        compare("controls selected by the native initializer", tuple(cpu.mem_read(config + 588, 2)), mapping, ())
        cpu.mem_write(BANK, bytes(512))

    def update(self, sample: ControlSample, message: bytes) -> tuple:
        frame = bytearray(368)
        frame[176] = sample.role
        frame[200] = sample.qualifier
        frame[203:205] = bytes((sample.primary, sample.secondary))
        struct.pack_into("<I", frame, 28, sample.legacy_tool_valid)
        struct.pack_into("<I", frame, 180, sample.invert)
        struct.pack_into("<I", frame, 356, sample.physical_override)
        self.cpu.mem_write(WINDOW, bytes(frame))
        self.cpu.mem_write(self.manager + 5496, struct.pack("<I", sample.session))
        self.message = message
        self.call(0xA5D0, self.manager, BANK, WINDOW)
        state = self.cpu.mem_read(self.manager, 0x1640)
        tool, invert = struct.unpack_from("<II", state, 5504)
        valid, physical = struct.unpack_from("<II", state, 5544)
        phase_gate = bool(self.cpu.mem_read(BANK + 458, 1)[0])
        return tool, invert, physical, state[5556], state[5664], bool(valid), phase_gate


def check_downlink(dll: Path, kernel) -> list[tuple[ButtonMessage, bytes]]:
    oracle = WindowsSignalOracle(dll)
    rng = random.Random(0x22170)
    orders = ((15, 14, 13, 12, 7, 6, 5, 4), (11, 10, 9, 8, 3, 2, 1, 0))
    verified = set()
    messages = []
    state = ButtonState()
    for case in range(8192):
        word = encode_hamming16_11_odd(6, bits(case % 64, 6))
        one, zero = rng.randrange(65536), rng.randrange(65536)
        if case % 5:
            word[case % 11] ^= 1
        strength = [rng.choice((-1, 1)) * (math.isqrt(one if bit else zero) + rng.choice((-1, 0, 1, 32)))
                    for bit in word]
        if case % 17 == 0:
            strength[case % 16] = -(2**31)
        windows = [([word[i] for i in order], [strength[i] for i in order]) for order in orders]
        oracle.downlink_pair(windows, one, zero, retain_button_state=True)
        native = bytes(oracle.cpu.mem_read(BANK, 36))
        halves = [ButtonHalf((ct.c_int32 * 8)(*values), sum(bit << i for i, bit in enumerate(symbols)))
                  for symbols, values in windows]
        message = ButtonMessage()
        kernel.g6ts_pen_decode_button(ct.byref(state), ct.byref(halves[0]), ct.byref(halves[1]), one, zero,
                                      ct.byref(message))
        valid = bool(native[17])
        code, = struct.unpack_from("<I", native, 12)
        compare("downlink button dispatch", (valid, code, bool(native[34])),
                (message.valid, message.code, message.decoded), (case, word, strength))
        compare("downlink button history", struct.unpack("<IBB", oracle.cpu.mem_read(STATE + 200, 6)),
                (state.code, state.passive_seen, state.misses), (case,))
        if valid:
            verified.add(code)
            messages.append((message, native))
    compare("button dispatch codes covered", verified, {0, 1, 2, 3}, ())
    print("Native button downlink: 8,192 paired windows matched")
    return messages


def check_hold(dll: Path, kernel) -> None:
    oracle = WindowsPenOracle(dll)
    rng = random.Random(0x23D10)
    state = ButtonState()
    for case in range(16384):
        signal = rng.choice((0, 1, 2, 3, 3, 3))
        code = rng.choice((2, 3))
        oracle.call(0x23D10, STATE, signal, code)
        kernel.g6ts_pen_button_update(ct.byref(state), signal, code)
        compare("native digital button hold", struct.unpack("<IBB", oracle.cpu.mem_read(STATE + 200, 6)),
                (state.code, state.passive_seen, state.misses), (case, signal, code))
    print("Native button hold: 16,384 sequential updates matched")


def check_controls(dll: Path, kernel, messages: list[tuple[ButtonMessage, bytes]]) -> None:
    oracle = WindowsControlsOracle(dll)
    installed = read_pen_control_tuning(dll)
    compare("installed button controls", tuple(oracle.setup[0x6DC:0x6DE]), installed, ())
    rng = random.Random(0xA5D0)
    tools = set()
    for mapping in (installed, (4, 8), (8, 4), (0x80, 0)):
        oracle.start(mapping)
        state = Controls()
        tuning = ControlTuning(*mapping)
        for case in range(4096):
            session = rng.choice((0, 1, 1, 2, 2, 3, 5))
            role = rng.choice((0, 1, 4, 4, 5, 7))
            qualifier = rng.choice((0, 0, 1, 2, 3))
            primary, secondary = (rng.choice((0, 0, 1, 2)) for _ in range(2))
            invert = rng.choice((0, 0, 0, 1, 2))
            override = rng.choice((True, False))
            legacy = rng.choice((True, False))
            if case < 100:
                session, role, qualifier, primary, secondary, invert = 2, 0, 0, 0, 0, 0
            message, native = rng.choice(messages)
            if case % 3 == 0:
                message = ButtonMessage(rng.randrange(5), bool(case % 2), bool(case % 4))
                output = bytearray(36)
                struct.pack_into("<I", output, 12, message.code)
                output[16:18] = bytes((message.suppress_tip, message.valid))
                native = bytes(output)
            sample = ControlSample(invert, session, role, qualifier, primary, secondary, override, legacy)
            expected = oracle.update(sample, native)
            kernel.g6ts_pen_controls_update(ct.byref(state), ct.byref(tuning), ct.byref(sample), ct.byref(message))
            actual = tuple(getattr(state, name) for name, _ in Controls._fields_)
            compare("native manager tool state", expected, actual,
                    (case, role, qualifier, session, primary, secondary, invert, override, legacy, bytes(message)))
            tools.add(state.tool)
    compare("native tool modes covered", tools, {0, 1, 2, 3}, ())
    print("Native tool selection: 16,384 sequential manager updates matched")


def check_downlink_messages(dll: Path, kernel) -> None:
    oracle = WindowsSignalOracle(dll)
    rng = random.Random(0x222F8)
    orders = ((15, 14, 13, 12, 7, 6, 5, 4), (11, 10, 9, 8, 3, 2, 1, 0))

    def send_pair(msg_type: int, payload_bits, cycle: int, btn: ButtonState, dl: DownlinkState):
        word = encode_hamming16_11_odd(msg_type, payload_bits)
        strengths = [200 if b else -200 for b in word]
        windows = [([word[i] for i in order], [strengths[i] for i in order]) for order in orders]
        for half_kind, (sym_bits, sym_str) in zip((6, 7), windows):
            oracle.cpu.mem_write(WINDOW, struct.pack("<8i8B", *sym_str, *sym_bits))
            oracle.cpu.mem_write(WINDOW + 0x100, struct.pack(
                "<QQBBBxIB7x", WINDOW, WINDOW + 32, 8, half_kind, 1, cycle, 0,
            ))
            oracle.cpu.mem_write(BANK, bytes(64))
            oracle.call(0x23E08, STATE, BANK, WINDOW + 0x100)
        halves = [ButtonHalf((ct.c_int32 * 8)(*values), sum(bit << i for i, bit in enumerate(symbols)))
                  for symbols, values in windows]
        msg = ButtonMessage()
        kernel.g6ts_pen_decode_downlink(
            ct.byref(btn), ct.byref(dl), ct.byref(halves[0]), ct.byref(halves[1]),
            100, 100, cycle, ct.byref(msg),
        )
        return bytes(oracle.cpu.mem_read(BANK, 36)), bytes(oracle.cpu.mem_read(STATE, 280))

    def reset_both(btn: ButtonState, dl: DownlinkState):
        oracle.cpu.mem_write(STATE, bytes(512))
        oracle.cpu.mem_write(STATE + 208, struct.pack("<Q", SCRATCH + 0x1400))
        oracle.cpu.mem_write(SCRATCH + 0x1400, struct.pack("<HH", 100, 100))
        btn.code = 0
        btn.passive_seen = False
        btn.misses = 0
        kernel.g6ts_pen_downlink_reset(ct.byref(dl))

    btn, dl = ButtonState(), DownlinkState()
    # 1. Pen ID (0x16/0x17 + CRC-4) across 32 IDs x 10 edge sequences.
    pen_id_seqs = 0
    for val in (0, 0xFFFFFFFF, *(rng.getrandbits(32) for _ in range(30))):
        data = bits(val, 32)
        packet = bytes(compute_crc4_itut(data)) + data
        chunks = [(0x16, packet[i:i + 6]) for i in range(0, 36, 6)]
        marker = (0x17, bytes([1] * 6))
        button = (0x06, bytes(6))
        bad_crc = [(0x16, bytes([packet[0] ^ 1]) + packet[1:6]), *chunks[1:]]
        cases = [
            chunks, [marker, *bad_crc], [marker, marker, *chunks],
            [marker, *chunks[:2], None, *chunks[2:]],
            [marker, *chunks[:2], button, *chunks[2:]],
            *[chunks[6 - p:] + [marker] + chunks[:6 - p] for p in range(5)],
        ]
        for seq in cases:
            reset_both(btn, dl)
            for idx, ev in enumerate(seq):
                if ev is None:
                    continue
                cycle = (0xFFFFFFFC + idx) & 0xFFFFFFFF
                out, _ = send_pair(ev[0], ev[1], cycle, btn, dl)
                w_id, w_valid = struct.unpack_from("<IB", out, 28)
                compare("native downlink Pen ID",
                        (bool(w_valid), w_id if w_valid else 0),
                        (bool(dl.pen_id_valid), dl.pen_id if dl.pen_id_valid else 0),
                        (val, pen_id_seqs, idx))
            pen_id_seqs += 1

    # 2. Battery percentage (0..100% + invalid >100% + charging flag) via 0x02 sub=2.
    bat_cases = 0
    for pct in list(range(0, 105, 5)) + [1, 50, 99, 100, 101, 127]:
        for chg in (0, 1):
            reset_both(btn, dl)
            bat_chunks = [
                [0, 1, 0, 0, (pct >> 6) & 1, (pct >> 5) & 1],
                [0, 1, 0, 1, (pct >> 4) & 1, (pct >> 3) & 1],
                [0, 1, 0, 1, (pct >> 2) & 1, (pct >> 1) & 1],
                [0, 1, 0, 1, pct & 1, chg],
            ]
            for idx, pl in enumerate(bat_chunks):
                _, st_bytes = send_pair(0x02, pl, 10 + idx, btn, dl)
                w_pct, w_chg, w_val = st_bytes[174], bool(st_bytes[175]), bool(st_bytes[176])
                compare("native downlink battery",
                        (w_val, w_pct, w_chg),
                        (bool(dl.battery_valid), dl.battery_percent, bool(dl.battery_charging)),
                        (pct, chg, idx))
            bat_cases += 1

    # 3. ApplicationACK (0x02 sub=1) and Local ID (0x04/0x05).
    reset_both(btn, dl)
    for ack_raw in range(8):
        out, _ = send_pair(0x02, [0, 0, 1, (ack_raw >> 2) & 1, (ack_raw >> 1) & 1, ack_raw & 1],
                           200 + ack_raw, btn, dl)
        w_ack, = struct.unpack_from("<I", out, 20)
        compare("native downlink app ACK", w_ack, dl.app_ack, (ack_raw,))

    reset_both(btn, dl)
    cycle = 0
    for lid in range(8):
        cycle += 1 if lid % 2 else 7
        out, _ = send_pair(0x04 + (lid >> 2), [(lid >> 1) & 1, lid & 1, 0, 0, 0, 0], cycle, btn, dl)
        compare("native downlink local ID", (out[8], bool(out[27])), (dl.local_id, bool(dl.local_id_reset)), (lid, cycle))

    print(f"Native downlink metadata: {pen_id_seqs} Pen ID sequences, {bat_cases} battery cases, 8 app ACKs, and 8 Local IDs matched")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dll", type=Path)
    args = parser.parse_args()
    KernelPenCcpTests.setUpClass()
    try:
        kernel = KernelPenCcpTests.ccp
        messages = check_downlink(args.dll, kernel)
        check_hold(args.dll, kernel)
        check_controls(args.dll, kernel, messages)
        check_downlink_messages(args.dll, kernel)
    finally:
        KernelPenCcpTests.tearDownClass()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
