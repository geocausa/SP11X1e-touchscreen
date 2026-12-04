# SPDX-License-Identifier: GPL-2.0
"""Compare the HEAT physical pen receiver with the locally installed ARM64 DLL."""
from __future__ import annotations

import argparse
import ctypes as ct
from pathlib import Path
import random
import struct

from tests.replay_pen_button_wire import WindowsButtonWireOracle, general_record
from tests.test_pen_ccp_c import Frame, KernelPenCcpTests, fsk_pressure_records, record
from tests.test_pen_physical import PhysicalReceiver, PhysicalSample, packet_samples, receiver_sample
from tools.check_pen_pressure_oracle import CONFIG, SCRATCH, STATE, WindowsPenOracle, compare
from tools.check_pen_window_oracle import FRAME_INPUT, REPLAY_STATE, read_ccp_block
from tools.pen_hasta_prototype import FskTone
from tools.read_pen_tuning import (
    read_pen_control_tuning, read_pen_physical_minimum_power, read_pen_tuning, read_position_panel_config,
)


class WindowsPhysicalOracle(WindowsPenOracle):
    window = SCRATCH + 0x2200
    output = SCRATCH + 0x7000

    def start(self, minimum: int, mapping: tuple[int, int]) -> None:
        config = bytearray(read_position_panel_config(self.dll)[0x490:])
        struct.pack_into("<I", config, 0xe0, minimum)
        config[588:590] = bytes(mapping)
        self.cpu.mem_write(CONFIG, bytes(config))
        self.cpu.mem_write(STATE, bytes(0x1600))
        self.call(0x25308, STATE + 0xd30, CONFIG)

    def __init__(self, dll: Path):
        super().__init__(dll)
        self.dll = dll

    def reset(self):
        self.call(0x258a0, STATE + 0xd30)

    def update(self, sample):
        self.cpu.mem_write(STATE + 89, bytes((0 if sample.enabled else 2,)))
        self.cpu.mem_write(STATE + 0x15ba, bytes((sample.phase_gate,)))
        self.cpu.mem_write(STATE + 0x2c, struct.pack("<2h", *sample.reference))
        self.cpu.mem_write(self.window + 172, bytes((sample.mode,)))
        banks = bytearray(2 * 0x300)
        bank = 0 if sample.mode == 1 else 0x300
        for row, power in enumerate(sample.power):
            struct.pack_into("<I", banks, bank + 4 + row * 48, power)
        struct.pack_into("<h", banks, bank + 16, sample.observed[0])
        struct.pack_into("<h", banks, bank + 34, sample.observed[1])
        self.cpu.mem_write(self.window + 0x54c, bytes(banks))
        self.call(0x367e0, STATE, self.window, self.output)
        return read_result(self.cpu, self.output)

    def history(self):
        state = self.cpu.mem_read(STATE + 0xd30, 52)
        return (*struct.unpack_from("<II4H", state), *state[42:45], state[48])


def read_result(cpu, address):
    result = cpu.mem_read(address, 360)
    legacy, = struct.unpack_from("<I", result, 28)
    invert, = struct.unpack_from("<I", result, 180)
    override, = struct.unpack_from("<I", result, 356)
    return legacy, invert, bool(result[203]), bool(result[204]), override


def wire_block(rng, counter, window_type, chip, qualifier, mode):
    def bank(start):
        return [FskTone(start, tuple(rng.randrange(-300, 300) for _ in range(9)),
                        tuple(rng.randrange(-300, 300) for _ in range(9))) for _ in range(16)]

    rows = (bank(6), bank(23))
    kind = (0x58, 0x80)[counter % 2]
    window = counter & 255
    powers = [rng.getrandbits(32) for _ in range(32)]
    records = fsk_pressure_records(rows, powers, [30] * 32, [1] * 8, kind, window, masks=(0, 0),
                                   digital_mode=mode, window_type=window_type, cycle=counter // 9,
                                   chip=chip, qualifier=qualifier)
    return general_record(counter) + record(0x5b, bytes(464)) + b"".join(records)


def check_wire(dll, kernel, minimum, mapping):
    oracle = WindowsButtonWireOracle(dll, read_pen_tuning(dll))
    reg, cpu = oracle.reg, oracle.cpu
    receiver = PhysicalReceiver(kernel, minimum, mapping)
    scratch = SCRATCH + 0x23000
    cpu.mem_map(scratch, 0x5000)
    state, output, project, host = (scratch + offset for offset in (0, 0x1800, 0x2000, 0x3000))
    cpu.mem_write(project, read_position_panel_config(dll))
    oracle.call(0x25308, state + 0xd30, project + 0x490)
    rng = random.Random(0x205d8)
    reference = (ct.c_int16 * 2)()
    phase_gate = 0

    def assemble(block, expected, role, case):
        read_ccp_block(oracle, block)
        oracle.call(0x67730, REPLAY_STATE)
        compare("native raw physical frame ready", cpu.reg_read(reg.UC_ARM64_REG_W0), 1, (case,))
        compare("native raw physical frame role", cpu.mem_read(FRAME_INPUT + 24, 1)[0], role, (case,))
        frame = Frame()
        status = kernel.g6ts_pen_ccp_parse(block, len(block), ct.byref(frame))
        compare("Linux raw physical frame", status, expected, (case,))
        return frame

    def execute(start, stop, context):
        cpu.emu_start(oracle.base + start, oracle.base + stop, count=1500)
        compare("native physical data handoff", cpu.reg_read(reg.UC_ARM64_REG_PC), oracle.base + stop, context)

    for case in range(1024):
        if case % 7 == 0:
            block = wire_block(rng, case, 6, 0, 0, 3)
            frame = assemble(block, 5, 0, case)
            compare("extract detector-0 phase reference",
                    kernel.g6ts_pen_physical_reference(ct.byref(frame), reference), 0, (case,))
            cpu.reg_write(reg.UC_ARM64_REG_X19, output)
            cpu.reg_write(reg.UC_ARM64_REG_X20, state)
            cpu.reg_write(reg.UC_ARM64_REG_X21, FRAME_INPUT)
            cpu.mem_write(output + 176, bytes(1))
            execute(0x37038, 0x37074, (case,))
            compare("native saved physical phase reference",
                    struct.unpack("<2h", cpu.mem_read(state + 0x2c, 4)), tuple(reference), (case,))

        mode, qualifier = rng.randrange(4), rng.choice((0, 0, 0, 1, 1, 2, 3, 4, 5))
        block = wire_block(rng, case + 4096, 9, 3, qualifier, mode)
        frame = assemble(block, 6, 3, case)
        # The host flag arrives outside the raw CCP window and is latched until reset.
        host_gate = case % 97 == 27
        phase_gate |= host_gate
        cpu.mem_write(host + 1334, bytes((host_gate,)))
        cpu.reg_write(reg.UC_ARM64_REG_X19, host)
        cpu.reg_write(reg.UC_ARM64_REG_X20, FRAME_INPUT)
        execute(0x6db24, 0x6db2c, (case,))
        cpu.reg_write(reg.UC_ARM64_REG_X19, 0)
        cpu.reg_write(reg.UC_ARM64_REG_X20, state)
        cpu.reg_write(reg.UC_ARM64_REG_X21, FRAME_INPUT)
        execute(0x3664c, 0x36660, (case,))
        cpu.reg_write(reg.UC_ARM64_REG_X19, output)
        execute(0x36f68, 0x3702c, (case,))

        sample = PhysicalSample()
        compare("prepare physical sample",
                kernel.g6ts_pen_physical_prepare(ct.byref(frame), reference, phase_gate, ct.byref(sample)),
                0, (case,))
        bank = FRAME_INPUT + 0x54c + (0 if mode == 1 else 0x300)
        compare("physical wire mode and gate", tuple(cpu.mem_read(FRAME_INPUT + 172, 1)) +
                tuple(cpu.mem_read(state + 0x15ba, 1)), (sample.mode, sample.phase_gate), (case,))
        compare("physical wire powers",
                tuple(struct.unpack("<I", cpu.mem_read(bank + 48 * bin + 4, 4))[0] for bin in range(4)),
                tuple(sample.power), (case,))
        compare("physical wire phase", tuple(struct.unpack("<h", cpu.mem_read(bank + offset, 2))[0]
                                              for offset in (16, 34)), tuple(sample.observed), (case,))
        oracle.call(0x367e0, state, FRAME_INPUT, output)
        compare("physical controls from assembled wire windows",
                read_result(cpu, output), receiver.update(sample), (case,))
        if case % 97 == 96:
            oracle.call(0x258a0, state + 0xd30)
            cpu.mem_write(state + 0x15ba, bytes(1))
            phase_gate = 0
            receiver.reset()
    print("Native HEAT physical wire handoff: 1,024 type-9 and 147 detector-0 reference windows matched")


def check(oracle, receiver, samples):
    count = 0
    for sample in samples:
        result = receiver.update(sample)
        context = (count, list(sample.power), list(sample.reference), list(sample.observed),
                   sample.mode, sample.phase_gate, sample.enabled)
        compare("physical receiver handoff", oracle.update(sample), result, context)
        state = receiver.state
        compare("physical receiver history", oracle.history(),
                (state.legacy_data, state.legacy_slots, state.word, state.word_bits,
                 state.invert_data, state.invert_slots, *state.hold_count,
                 state.hold_confirmed, state.override), context)
        count += 1
    return count


def boundary_samples():
    for row, gain in enumerate((1.14, 0.62, 0.57), start=1):
        for power in (0, 1, 49, 50, 100, 1000, 1050, 100000, 2147483650,
                      3767515162, 3767515199, 3767515200, 4294967250, 4294967295):
            strongest = min(int(power * gain), 0xffffffff)
            for edge in (strongest * 5 // 4, strongest * 5 // 6):
                for delta in range(-2, 3):
                    powers = [max(0, min(edge + delta, 0xffffffff)), 0, 0, 0]
                    powers[row] = power
                    yield receiver_sample(powers, observed=(-160, 0), mode=1)


def mixed_samples(rng, count):
    for case in range(count):
        power = [rng.randrange(400) for _ in range(4)]
        ref = tuple(rng.choice((-32768, -17, -16, 0, 15, 16, 17, 32767)) for _ in range(2))
        observed = (ref[0], -ref[1] - 1) if case % 17 == 0 else ref[::-1]
        yield receiver_sample(power, ref, observed, rng.choice((1, 2, 3, 3, 3, 3)),
                              rng.choice((0, 0, 0, 1, 2)), enabled=case % 23 != 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dll", type=Path)
    args = parser.parse_args()
    oracle = WindowsPhysicalOracle(args.dll)
    minimum = read_pen_physical_minimum_power(args.dll)
    installed = read_pen_control_tuning(args.dll)
    rng = random.Random(0x367e0)
    count = 0
    try:
        KernelPenCcpTests.setUpClass()
        for threshold, mapping in ((minimum, installed), (37, (4, 8)), (50, (8, 8)), (255, (8, 4))):
            oracle.start(threshold, mapping)
            receiver = PhysicalReceiver(KernelPenCcpTests.ccp, threshold, mapping)
            count += check(oracle, receiver, boundary_samples())
            count += check(oracle, receiver, mixed_samples(rng, 3072))
            for data in range(256):
                count += check(oracle, receiver, packet_samples(data, error=1 if data % 11 == 0 else 0))
                if data % 19 == 0:
                    oracle.reset()
                    receiver.reset()
            for data in (*range(0x80, 0xd1, 8), 0, 1, 0, 7):
                count += check(oracle, receiver, packet_samples(data))
        check_wire(args.dll, KernelPenCcpTests.ccp, minimum, installed)
    finally:
        KernelPenCcpTests.doClassCleanups()
    print(f"Native HEAT physical pen receiver: {count:,} samples matched")


if __name__ == "__main__":
    main()
