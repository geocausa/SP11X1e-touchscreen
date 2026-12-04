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
    ButtonHalf, ButtonMessage, ButtonState, Controls, ControlSample, ControlTuning, KernelPenCcpTests,
)
from tools.check_pen_pressure_oracle import BANK, SCRATCH, STATE, WINDOW, WindowsPenOracle, compare
from tools.check_pen_signal_oracle import WindowsSignalOracle, bits
from tools.pen_hasta_prototype import encode_hamming16_11_odd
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
    finally:
        KernelPenCcpTests.tearDownClass()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
