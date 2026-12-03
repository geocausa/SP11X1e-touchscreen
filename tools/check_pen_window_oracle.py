#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Check CCP frequency-window decoding against the exact local Windows DLL."""
from __future__ import annotations

import argparse
from pathlib import Path
import random
import struct
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.check_pen_pressure_oracle import SCRATCH, STOP, WindowsPenOracle, compare
from tools.inspect_pen_ccp import DFT_BIN, MAX_DFT_BINS, dft_fields, parse_vendor
from tools.pen_hasta_prototype import SlotAllocator

ROUTE = 0x67080
READ_DFT = 0x6A460
REPLAY_STATE = SCRATCH + 0xA000
WIRE = SCRATCH + 0x3200
SLOT_STRIDE = 3560
SLOT_BASE = 0x516
DFT_VALID = 0x20
READ_JNR = {0x58: 0x6A9A0, 0x80: 0x6AC40}
FRAME_INPUT = SCRATCH + 0xDABA
PRESSURE_INPUT = SCRATCH + 0x6000
PANEL = SCRATCH + 0x4000
PEN_STATE = SCRATCH + 0x5000


def make_payload(random_source: random.Random, window_type: int, window: int, bins: int) -> bytes:
    timestamp = random_source.randrange(1 << 32)
    status = random_source.randrange(1 << 16)
    meta = random_source.randrange(256)
    header = struct.pack("<IBBHBB2x", timestamp, bins, window, status, meta, window_type)
    return header + random_source.randbytes(bins * DFT_BIN.size * 2)


def verify_slot(oracle: WindowsPenOracle, payload: bytes, expected_slot: int) -> None:
    cpu = oracle.cpu
    record = struct.pack("<BBH", 0x5C, 0, len(payload)) + payload
    cpu.mem_write(WIRE, record)
    slots = [REPLAY_STATE + SLOT_BASE + index * SLOT_STRIDE for index in range(7)]
    for slot in slots:
        cpu.mem_write(slot, bytes(4))
    oracle.call(READ_DFT, REPLAY_STATE, WIRE)
    occupied = [index for index, slot in enumerate(slots)
                if int.from_bytes(cpu.mem_read(slot, 4), "little") & DFT_VALID]
    compare("occupied slots", occupied, [expected_slot] if expected_slot != 7 else [],
            (payload[9], payload[5]))
    if not occupied:
        return
    window = dft_fields(payload, include_bins=True)
    slot = slots[expected_slot]
    for key, offset, unpack in (("timestamp", 16, "<I"), ("frequency_bins", 33, "<B"),
                                ("window", 34, "<B"), ("meta", 38, "<B"),
                                ("status", 40, "<H"), ("window_type", 42, "<B")):
        native, = struct.unpack(unpack, cpu.mem_read(slot + offset, struct.calcsize(unpack)))
        compare(key, native, window[key], (expected_slot,))
    # Keep wire order. Windows stores the second wire bank at the lower offset.
    for bank, offset in enumerate((0x334, 0x34)):
        encoded = b"".join(DFT_BIN.pack(row["frequency"], row["power"], *row["real"],
                                        *row["imaginary"], *row["antenna_indices"])
                           for row in window[f"bank{bank}_bins"])
        native = bytes(cpu.mem_read(slot + offset, len(encoded))) if encoded else b""
        if native != encoded:
            raise ValueError(f"DFT bank {bank} mismatch in slot {expected_slot}")


def check_pressure_masks(oracle: WindowsPenOracle, rng: random.Random) -> None:
    """Check JNR extraction and the copy into the pressure receiver input."""
    from unicorn import UC_HOOK_CODE

    def memset(cpu, _address, _size, _data):
        address = cpu.reg_read(oracle.reg.UC_ARM64_REG_X0)
        value = cpu.reg_read(oracle.reg.UC_ARM64_REG_X1) & 0xFF
        count = cpu.reg_read(oracle.reg.UC_ARM64_REG_X2)
        if count != 576:
            raise ValueError(f"unexpected JNR mask memset length {count}")
        cpu.mem_write(address, bytes((value,)) * count)
        cpu.reg_write(oracle.reg.UC_ARM64_REG_PC, cpu.reg_read(oracle.reg.UC_ARM64_REG_LR))

    def after_pressure_copy(cpu, _address, _size, _data):
        cpu.reg_write(oracle.reg.UC_ARM64_REG_PC, STOP)

    hooks = ((0x7EB158, memset), (0x36AB0, after_pressure_copy))
    for rva, callback in hooks:
        address = oracle.base + rva
        oracle.cpu.hook_add(UC_HOOK_CODE, callback, begin=address, end=address)

    cpu = oracle.cpu
    cpu.mem_write(PANEL, struct.pack("<HH76x", 46, 68))
    cpu.mem_write(PEN_STATE + 8, struct.pack("<Q", PANEL))
    cpu.mem_write(REPLAY_STATE + 35, struct.pack("<Q", SCRATCH))
    cpu.mem_write(REPLAY_STATE + 59, struct.pack("<Q", PANEL))
    count = 0
    for kind, rva in READ_JNR.items():
        size = 96 if kind == 0x58 else 100
        for payload in (bytes(size), b"\xff" * size, *(rng.randbytes(size) for _ in range(126))):
            packet = struct.pack("<BBH", kind, 0, len(payload)) + payload
            fields = parse_vendor(packet)[0].fields
            expected = fields["bank0_frequency_mask"], fields["bank1_frequency_mask"]
            cpu.mem_write(WIRE, packet)
            oracle.call(rva, REPLAY_STATE, WIRE)
            masks = struct.unpack("<II", cpu.mem_read(FRAME_INPUT + 0xA4, 8))
            compare("JNR frequency masks", masks, expected, (kind, count))
            oracle.call(0x36A58, PEN_STATE, PANEL, PANEL, PRESSURE_INPUT, FRAME_INPUT)
            pressure_masks = struct.unpack("<II", cpu.mem_read(PRESSURE_INPUT + 52, 8))
            compare("pressure receiver masks", pressure_masks, expected, (kind, count))
            count += 1
    print(f"Pressure frequency masks: {count} JNR packets matched through the receiver input")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dll", type=Path)
    args = parser.parse_args()
    try:
        oracle = WindowsPenOracle(args.dll)
        rng = random.Random(0x0C83)
        cases = [(10, 8), (10, 0), (6, 2), (10, 255), (10, 0), (10, 255)]
        cases += [(kind, rng.randrange(256)) for _ in range(64)
                  for kind in (6, 10, 7, 10, 8, 9, 11, 12)]
        slots = SlotAllocator(initial_type10_id=0)
        oracle.cpu.mem_write(REPLAY_STATE, bytes(0x6000))
        for kind, window in cases:
            oracle.call(ROUTE, REPLAY_STATE, kind, window)
            actual = oracle.cpu.reg_read(oracle.reg.UC_ARM64_REG_X0)
            compare("window routing", actual, slots.slot_for(kind, window), (kind, window))
        print(f"Window routing: {len(cases)} cases matched")

        slots.reset()
        slots.slot_for(6, 0)
        oracle.cpu.mem_write(REPLAY_STATE, bytes(0x6000))
        # Supply the type-6 marker to both allocators before testing the copies.
        oracle.call(ROUTE, REPLAY_STATE, 6, 0)
        packet_count = 0
        for bins in range(MAX_DFT_BINS + 1):
            for kind, window in cases[:6] + [(k, k) for k in (7, 8, 9, 11, 12)]:
                payload = make_payload(rng, kind, window, bins)
                verify_slot(oracle, payload, slots.slot_for(kind, window))
                packet_count += 1
        print(f"DFT header and bank extraction: {packet_count} packets matched")
        check_pressure_masks(oracle, rng)
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
