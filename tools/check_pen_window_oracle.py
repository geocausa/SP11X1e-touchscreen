#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Check CCP frequency-window decoding against the exact local Windows DLL."""
from __future__ import annotations

import argparse
from dataclasses import asdict
import math
from pathlib import Path
import random
import struct
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.check_pen_fsk_oracle import PressureSignal, WindowsFskOracle, check_fsk_pressure
from tools.check_pen_pressure_oracle import SCRATCH, STOP, WindowsPenOracle, compare
from tools.check_pen_report_oracle import WindowsReportOracle
from tools.check_pen_signal_oracle import WindowsSignalOracle, compare_ring_position
from tools.inspect_pen_ccp import (
    DFT_BIN, JNR_RECORDS, MAX_DFT_BINS, PressureFskTuning, decode_pressure_records, dft_fields, parse_vendor,
    has_pen_lift, position_inputs_from_records, position_tracking_inputs,
)
from tools.pen_hasta_prototype import (
    PositionBaseline, PositionEvidence, PositionTracking, SlotAllocator, adjust_position_baseline, centroid_3pt_power,
    combine_hybrid_pressure_10bit, estimate_pressure_bank, estimate_provisional_ring_position, pen_model_class,
    position_peak_matches, pressure_symbol_confidence,
    scale_pen_antenna_centroid,
    scale_pressure_internal, select_position_edge_mode, select_position_mode,
    select_pressure_refinement, standard_tilt_from_ring, standard_tip_position,
)
from tools.read_pen_tuning import (
    TUNING_FIELDS, carrier_pairs, position_panel_geometry, read_pen_tuning,
    read_position_edge_gains, read_position_edge_thresholds, read_position_panel_config,
    read_position_receiver_config, position_prefers_ring, standard_position_exponents, standard_tilt_margins,
)

ROUTE = 0x67080
READ_GENERAL = 0x6A7D0
READ_DFT = 0x6A460
READ_WINDOW_SELECTION = 0x69E50
READ_WINDOW_META = 0x6B0D0
READ_DETECTION = 0x6A090
READ_LIFT = 0x6B840
READ_NOISE = 0x6B4B0
READ_ANTENNAS = 0x6B630
READ_REGIONS = 0x6B370
READ_THRESHOLDS = 0x6AEC0
REPLAY_STATE = SCRATCH + 0xA000
WIRE = SCRATCH + 0x3200
SLOT_STRIDE = 3560
SLOT_BASE = 0x516
DFT_VALID = 0x20
DETECTION_VALID = 0x800
READ_JNR = {0x58: 0x6A9A0, 0x80: 0x6AC40}
FRAME_AREA = SCRATCH + 0x12000
FRAME_INPUT = FRAME_AREA + 0xDABA
FRAME_LIFT = FRAME_AREA + 0xEDD2
LIFT_MANAGER = SCRATCH + 0x22000
PRESSURE_INPUT = SCRATCH + 0x6800
PANEL = SCRATCH + 0x4000
PEN_STATE = SCRATCH + 0x5000
PRESSURE_STATE = SCRATCH + 0x4A00
PRESSURE_RESULT = SCRATCH + 0x7000
PRESSURE_REPORT = SCRATCH + 0x7100
PRESSURE_SIGNAL = SCRATCH + 0x7200
HOST_PRESSURE_STATE = PEN_STATE + 0x1320
PRESSURE_THRESHOLD = 16.0
FSK_CONFIG = SCRATCH + 0x4500
FSK_DESCRIPTOR = SCRATCH + 0x3800
FSK_FRAME = SCRATCH + 0x3A00
METADATA_CALLBACKS = SCRATCH + 0x3B00
READ_CCP_BLOCK = 0x68008
AFTER_CCP_DISPATCH = 0x68198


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


def check_registered_handlers(oracle: WindowsPenOracle) -> None:
    """Read the CCP callback table populated by the original Windows initializer."""
    from unicorn import UC_HOOK_CODE

    def stop_after_registration(cpu, _address, _size, _data):
        cpu.reg_write(oracle.reg.UC_ARM64_REG_PC, STOP)

    stop_address = oracle.base + 0x6750C
    hook = oracle.cpu.hook_add(UC_HOOK_CODE, stop_after_registration, begin=stop_address, end=stop_address)
    try:
        oracle.cpu.reg_write(oracle.reg.UC_ARM64_REG_X19, REPLAY_STATE)
        oracle.call(0x672AC)
    finally:
        oracle.cpu.hook_del(hook)
    handlers = {
        **READ_JNR, 0x57: READ_GENERAL, 0x59: READ_NOISE, 0x5A: READ_WINDOW_SELECTION, 0x5C: READ_DFT,
        0x5D: READ_REGIONS, 0x5E: READ_ANTENNAS, 0x5F: READ_WINDOW_META,
        0x62: READ_DETECTION, 0x63: READ_LIFT, 0x81: READ_THRESHOLDS,
    }
    for kind, rva in handlers.items():
        address, = struct.unpack("<Q", oracle.cpu.mem_read(REPLAY_STATE + 0x5A + kind * 8, 8))
        compare("registered CCP handler", address - oracle.base, rva, (hex(kind),))
    print(f"CCP dispatch table: {len(handlers)} registered handlers matched")


def check_detection_routing(oracle: WindowsPenOracle, rng: random.Random) -> None:
    cpu = oracle.cpu
    cpu.mem_write(REPLAY_STATE, bytes(0x6800))
    router = SlotAllocator(initial_type10_id=0)
    slots = [REPLAY_STATE + SLOT_BASE + index * SLOT_STRIDE for index in range(7)]
    kinds = (6, 10, 7, 10, 8, 9, 11, 12, 16, 17, 255)
    for case in range(256):
        payload = bytearray(rng.randbytes(16))
        window_type = kinds[case % len(kinds)]
        payload[12:15] = bytes((rng.randrange(12), rng.randrange(256), window_type))
        packet = struct.pack("<BBH", 0x62, 0, len(payload)) + payload
        fields = parse_vendor(packet)[0].fields
        expected_slot = router.slot_for(fields["window_type"], fields["window"])
        for slot in slots:
            cpu.mem_write(slot, bytes(4))
        cpu.mem_write(WIRE, packet)
        oracle.call(READ_DETECTION, REPLAY_STATE, WIRE)
        occupied = [index for index, slot in enumerate(slots)
                    if int.from_bytes(cpu.mem_read(slot, 4), "little") & DETECTION_VALID]
        expected = [expected_slot] if expected_slot != 7 and fields["chip"] < 9 else []
        compare("metadata slot", occupied, expected, (case, window_type))
        if occupied:
            slot = slots[expected_slot]
            compare("metadata window ID", cpu.mem_read(slot + 34, 1)[0], fields["window"], (case,))
            compare("metadata window type", cpu.mem_read(slot + 42, 1)[0], fields["window_type"], (case,))
            start = slot + 0xDC8
            chip = fields["chip"]
            stored = (*cpu.mem_read(start, 9), cpu.mem_read(start + 10 + chip, 1)[0],
                      cpu.mem_read(start + 19 + chip, 1)[0], cpu.mem_read(start + 28, 1)[0])
            compare("detection payload bytes", stored, fields["payload_prefix"], (case, chip))
            compare("detection chip", cpu.mem_read(start + 9, 1)[0], chip, (case,))
    print("Detection routing and retained fields: 256 packets matched")


def check_position_peak_agreement(oracle: WindowsPenOracle) -> None:
    for case in range(1024):
        bank = case % 2
        group = (case // 2) % 2
        first = case % 64 - 8
        powers = [0] * 9
        peak = case // 4 % 9
        if case % 7:
            powers[peak] = 2**31 + case
            if case % 3 == 0:
                powers[(peak + 1) % 9] = powers[peak]
        reported = first + (peak if case % 5 else (peak + 1) % 9)
        oracle.cpu.mem_write(PEN_STATE + 5264 + 36 * (2 * group + bank), struct.pack("<9I", *powers))
        oracle.call(0x379F0, PEN_STATE, group, bank, first, reported)
        compare("first strongest position antenna", bool(oracle.cpu.reg_read(oracle.reg.UC_ARM64_REG_W0)),
                position_peak_matches(powers, first, reported), (case, group, bank))
    print("Position peak agreement: 1,024 rows matched across both banks and row groups")


def decode_frame_pressure_symbols(oracle: WindowsPenOracle, signal: PressureSignal) -> None:
    """Run the original descriptor builder and digital receiver on the assembled DFT rows."""
    cpu = oracle.cpu
    cpu.mem_write(SCRATCH, bytes(1500))
    oracle.call(0x262C0, SCRATCH, FSK_FRAME, FSK_CONFIG, 0, 0)
    oracle.call(0x26830, SCRATCH, FRAME_INPUT, FSK_FRAME, FSK_DESCRIPTOR)
    oracle.call(0x26910, SCRATCH, PRESSURE_SIGNAL, FSK_DESCRIPTOR, instruction_limit=50000)
    compare("wire pressure FSK bits", list(cpu.mem_read(PRESSURE_SIGNAL + 32, 6)), signal.bits, ())
    compare("wire pressure FSK strengths", list(struct.unpack("<6i", cpu.mem_read(PRESSURE_SIGNAL, 24))),
            signal.strengths, ())


def make_pressure_payload(powers: list[list[int]], signal: PressureSignal | None, window_id: int) -> bytes:
    count = 6 if signal is None else MAX_DFT_BINS
    header = struct.pack("<IBBHBB2x", 1, count, window_id, 0, 0, 11)
    if signal is None:
        return header + b"".join(struct.pack("<4xI40x", power) for bank in powers for power in bank)
    rows = []
    for bank, tones in zip(powers, signal.banks):
        for index, tone in enumerate(tones):
            power = bank[index] if index < len(bank) else tone.power_at(4)
            rows.append(DFT_BIN.pack(
                0, power, *tone.real, *tone.imaginary,
                tone.first_antenna, tone.first_antenna + 8, tone.first_antenna + 4, 0,
            ))
    return header + b"".join(rows)


def assemble_pressure_frame(
    oracle: WindowsPenOracle, jnr_packet: bytes, dft_payload: bytes, signal: PressureSignal | None, case: int,
) -> list[dict]:
    cpu = oracle.cpu
    chip = case % 9
    if signal is None:
        powers = [2**32 - 1 - case * 32 - row for row in range(32)]
        amplitudes = [2**16 - 1 - case * 32 - row for row in range(32)]
        thresholds = [case * 8 + index for index in range(8)]
    else:
        powers = signal.powers
        amplitudes = signal.amplitudes
        thresholds = signal.thresholds
    selection_payload = struct.pack("<32I16xBBBx", *powers, 0, 11, case)
    records = (
        (0x59, struct.pack("<32H", *amplitudes)),
        (0x5E, bytes(28)),
        (0x81, struct.pack("<8H", *thresholds)),
        (0x5A, selection_payload),
        (0x5C, dft_payload),
        (0x5F, struct.pack("<4xBBB9x", case, 11, chip)),
        (0x62, struct.pack("<12xBBBx", chip, case, 11)),
    )
    packets = [jnr_packet, *(struct.pack("<BBH", kind, 0, len(payload)) + payload for kind, payload in records)]
    if case == 0:
        check_pressure_block_boundaries(oracle, packets)
    block = b"".join(packets)
    read_ccp_block(oracle, block)
    wire_records = parse_vendor(block)
    metadata = next(record.fields for record in wire_records if record.kind == 0x5F)
    slot = REPLAY_STATE + SLOT_BASE + 5 * SLOT_STRIDE
    compare("metadata window ID", cpu.mem_read(slot + 34, 1)[0], metadata["window"], (case,))
    compare("metadata window type", cpu.mem_read(slot + 42, 1)[0], metadata["window_type"], (case,))
    compare("metadata auxiliary byte", cpu.mem_read(slot + 45, 1)[0], metadata["aux0"], (case,))
    compare("pressure slot readiness", int.from_bytes(cpu.mem_read(slot, 4), "little"), 0x928, (case,))
    flags = REPLAY_STATE + 0x512
    compare("pressure frame readiness", int.from_bytes(cpu.mem_read(flags, 4), "little"), 0x86, (case,))
    oracle.call(0x67730, REPLAY_STATE)
    compare("pressure frame ready", cpu.reg_read(oracle.reg.UC_ARM64_REG_W0), 1, (case,))
    compare("pressure role from metadata", cpu.mem_read(FRAME_INPUT + 24, 1)[0], 5, (case,))
    for kind, name, offset, layout in ((0x59, "reference_amplitudes", 0x30, "<32H"),
                                       (0x5A, "reference_powers", 0xB4C, "<32I"),
                                       (0x81, "reference_thresholds", 0x1300, "<8H")):
        record = next(record for record in wire_records if record.kind == kind)
        actual = struct.unpack(layout, cpu.mem_read(FRAME_INPUT + offset, struct.calcsize(layout)))
        compare(name, actual, record.fields[name], (case,))
    return [asdict(record) for record in wire_records]


def read_ccp_block(oracle: WindowsPenOracle, block: bytes) -> None:
    oracle.cpu.mem_write(WIRE, block + bytes(4))
    oracle.call(READ_CCP_BLOCK, REPLAY_STATE, len(block), WIRE, 0, FRAME_AREA, 0, instruction_limit=50000)


def check_lift_frames(oracle: WindowsPenOracle) -> None:
    """Check which lift notifications make a Windows frame ready by themselves."""
    cpu = oracle.cpu

    def packet(reason: int, size: int = 4) -> bytes:
        return struct.pack("<BBH", 0x63, 0, size) + (bytes((reason,)) + bytes(7))[:size]

    blocks = [packet(reason) for reason in range(256)]
    blocks += [packet(first) + packet(last) for first in (0, 1, 255) for last in (0, 1, 255)]
    for block in blocks:
        expected = has_pen_lift([asdict(record) for record in parse_vendor(block)])
        read_ccp_block(oracle, block)
        compare("CCP lift parse status", cpu.reg_read(oracle.reg.UC_ARM64_REG_W0), 0, (block.hex(),))
        compare("CCP lift flag", cpu.mem_read(FRAME_LIFT, 1)[0], expected, (block.hex(),))
        oracle.call(0x67730, REPLAY_STATE)
        compare("CCP lift frame ready", cpu.reg_read(oracle.reg.UC_ARM64_REG_W0), expected, (block.hex(),))
    for size in (0, 1, 2, 3, 5, 8):
        block = packet(1) + packet(0, size)
        read_ccp_block(oracle, block)
        if cpu.reg_read(oracle.reg.UC_ARM64_REG_W0) == 0:
            raise ValueError(f"Windows accepted unsupported pen lift length {size}")
        compare("malformed lift clears the frame flag", cpu.mem_read(FRAME_LIFT, 1)[0], 0, (size,))
        oracle.call(0x67730, REPLAY_STATE)
        compare("malformed lift frame ready", cpu.reg_read(oracle.reg.UC_ARM64_REG_W0), 0, (size,))
    print("Pen lift: 256 reason values, nine repeated notifications and six invalid sizes matched")


def check_position_tracking_from_wire(
    oracle: WindowsPenOracle, panel_config: bytes, receiver_config: bytes,
) -> None:
    """Follow raw CCP evidence through position preparation, hold and initial mode."""
    cpu, reg = oracle.cpu, oracle.reg
    state = PEN_STATE
    config, descriptor = FRAME_AREA + 0xA000, FRAME_AREA + 0xA600
    stage_stack = SCRATCH + 0x7800
    prepared = stage_stack + 280
    panel_shape = SCRATCH + 0x47D0
    counts = position_panel_geometry(panel_config).antenna_counts
    cpu.mem_write(PANEL, panel_config)
    oracle.call(0x21578, FRAME_AREA + 0xAB00, PANEL + 0x490)
    cpu.mem_write(panel_shape, struct.pack("<2H", *counts))
    cpu.mem_write(REPLAY_STATE + 59, struct.pack("<Q", panel_shape))
    cpu.mem_write(state, bytes(5600))
    cpu.mem_write(config, receiver_config)
    cpu.mem_write(state + 256, struct.pack("<Q", config))
    cpu.mem_write(state + 5556, struct.pack("<2H", *counts))
    selector_config = SCRATCH + 0x4780
    cpu.mem_write(selector_config, bytes(72))
    cpu.mem_write(state + 8, struct.pack("<Q", selector_config))
    cpu.mem_write(oracle.base + 0x9090A8, bytes(2))
    cpu.mem_write(FRAME_INPUT + 25, bytes(1))
    cpu.mem_write(FRAME_INPUT + 0x12F3, bytes(9))
    prefer_ring = position_prefers_ring(receiver_config)
    tracking = PositionTracking()
    ring_codes: dict[int, int] = {}
    seen_states: set[int] = set()
    ring_results: set[bool] = set()
    ring_frames = 0
    rng = random.Random(0x34608)
    offsets = (65, 69, 67, 71, 73, 75)

    def evidence() -> tuple[PositionEvidence, PositionEvidence]:
        banks = [PositionEvidence(*(bool(cpu.mem_read(prepared + offset + bank, 1)[0])
                                   for offset in offsets)) for bank in range(2)]
        return banks[0], banks[1]

    for case in range(512):
        window_type = 7 + case % 2
        receiver_state = window_type - 6
        window_id = case % 256
        phase = case % 64
        cycle = 1 if phase == 0 else (2 + case // 64 % 2 if phase == 10 else 0)
        lf_gain = case % 256
        jnr_kind, jnr_size, start = (0x80, 100, 60) if case & 2 else (0x58, 96, 54)
        jnr = bytearray(jnr_size)
        if phase >= 24:
            jnr[start:start + 12] = bytes(rng.choice((0, 0, 1, 255)) for _ in range(12))
        elif phase in (0, 16):
            jnr[start] = 1
            jnr[start + 9] = 1
        elif phase == 12:
            jnr[start + 10] = 1
        bins = []
        for bank in range(2):
            components = [0, 2, 4, 7, 15, 8, 3, 1, 0] + [0] * 9
            first = 16 + bank
            reported_peak = first + (4 if case % 5 or bank else 5)
            bins.append(DFT_BIN.pack(0, 0, *components, first, first + 8, reported_peak, 0))
            if case % 11 == 0 and bank:
                components = [4] * 9 + [0] * 9
            second = 19 + bank
            bins.append(DFT_BIN.pack(0, 0, *components, second, second + 8, second + 4, 0))
        payload = struct.pack("<IBBHBB2x", case, 2, window_id, 0, 0, window_type) + b"".join(bins)
        chip = receiver_state if phase < 2 or phase % 3 else 0
        ring_code = (2, 0, 3, 4, 5, 255)[case % 6]
        records = (
            (0x57, struct.pack("<10x2B52x", lf_gain, lf_gain ^ 0xFF)),
            (jnr_kind, bytes(jnr)),
            (0x5D, struct.pack("<4x4B4x", 0, counts[0] - 1, 0, counts[1] - 1)),
            (0x5A, struct.pack("<136x4B5xBBx", 0, 0, 1, 1, window_type, window_id)),
            (0x5C, payload),
            (0x5F, struct.pack("<4xBB10x", window_id, window_type)),
            (0x62, struct.pack("<10xBxBBBx", ring_code, chip, window_id, window_type)),
        )
        block = b"".join(struct.pack("<BBH", kind, 0, len(data)) + data for kind, data in records)
        read_ccp_block(oracle, block)
        oracle.call(0x67730, REPLAY_STATE)
        compare("position evidence frame ready", cpu.reg_read(reg.UC_ARM64_REG_W0), 1, (case,))
        parsed = [asdict(record) for record in parse_vendor(block)]
        window = dft_fields(payload, include_bins=True)
        inputs = position_tracking_inputs(parsed, window)
        if inputs is None:
            raise ValueError(f"synthetic position evidence frame {case} could not be replayed")
        banks = inputs.banks
        slot = cpu.mem_read(FRAME_INPUT + 24, 1)[0]
        compare("position evidence native slot", slot, inputs.receiver_state, (case,))
        compare("position gain selector", cpu.mem_read(FRAME_INPUT + 26, 1)[0], lf_gain, (case,))

        ring_available = inputs.observe_ring(ring_codes)
        rows = position_inputs_from_records(parsed, window, include_ring=ring_available is not False)
        if rows is None or ring_available is None:
            raise ValueError(f"synthetic position selection frame {case} lacks a row or a detection code")
        peaks_match = all(position_peak_matches(row["powers"], row["first_antenna"],
                                               row["peak_antenna"]) for row in rows[:2])
        oracle.call(0x35F28, state, PRESSURE_REPORT, FRAME_INPUT, instruction_limit=50000)
        compare("ring availability from the assembled slot", bool(cpu.mem_read(state + 5560, 1)[0]),
                ring_available, (case, chip, ring_code))
        # The wire fixture supplies the gain selector. Exercise the distinct prepared cycle separately.
        cpu.mem_write(FRAME_INPUT + 25, bytes((cycle,)))
        oracle.call(0x36888, state, descriptor, FRAME_INPUT, PRESSURE_REPORT)
        cpu.reg_write(reg.UC_ARM64_REG_X19, descriptor)
        cpu.reg_write(reg.UC_ARM64_REG_SP, stage_stack)
        after_descriptor = oracle.base + 0x20A4C
        cpu.emu_start(oracle.base + 0x2098C, after_descriptor, timeout=100000, count=1000)
        compare("position descriptor copy", cpu.reg_read(reg.UC_ARM64_REG_PC), after_descriptor, (case,))
        compare("position evidence from JNR", evidence(), banks, (case, jnr_kind))
        compare("position cycle after descriptor copy", cpu.mem_read(prepared + 696, 1)[0], cycle, (case,))
        compare("position gain after descriptor copy", cpu.mem_read(prepared + 695, 1)[0], lf_gain, (case,))
        compare("position signal gate after descriptor copy", bool(cpu.mem_read(prepared + 1008, 1)[0]),
                peaks_match, (case,))
        compare("ring flag after descriptor copy", bool(cpu.mem_read(prepared + 693, 1)[0]),
                ring_available, (case,))
        cpu.mem_write(state + 3199, bytes(cpu.mem_read(prepared + 693, 1)))
        for register, value in ((reg.UC_ARM64_REG_X12, state + 2348), (reg.UC_ARM64_REG_W15, 1),
                                (reg.UC_ARM64_REG_X19, prepared + 688), (reg.UC_ARM64_REG_X20, state),
                                (reg.UC_ARM64_REG_X21, prepared), (reg.UC_ARM64_REG_SP, SCRATCH + 0x8000)):
            cpu.reg_write(register, value)
        after_cycle = oracle.base + 0x2F510
        cpu.emu_start(oracle.base + 0x2F480, after_cycle, timeout=100000, count=100)
        compare("position cycle branch return", cpu.reg_read(reg.UC_ARM64_REG_PC), after_cycle, (case,))
        oracle.call(0x34608, state, prepared)
        effective = tracking.update(banks, slot, cycle=cycle)
        compare("position evidence after hold", evidence(), effective, (case,))
        compare("position hold counters from wire", tuple(cpu.mem_read(state + 2344, 2)), tracking.hold, (case,))
        compare("position cycle latch from wire", bool(cpu.mem_read(state + 3184, 1)[0]),
                tracking.cycle_armed, (case,))
        for register, value in ((reg.UC_ARM64_REG_W10, slot), (reg.UC_ARM64_REG_W11, 4),
                                (reg.UC_ARM64_REG_W19, 1), (reg.UC_ARM64_REG_X20, state),
                                (reg.UC_ARM64_REG_X21, prepared), (reg.UC_ARM64_REG_X22, state + 228)):
            cpu.reg_write(register, value)
        after_mode = oracle.base + (0x2F65C if peaks_match else 0x2F5F8)
        cpu.emu_start(oracle.base + 0x2F538, after_mode, timeout=100000, count=100)
        compare("position mode branch return", cpu.reg_read(reg.UC_ARM64_REG_PC), after_mode, (case,))
        x_state, y_state, mode = struct.unpack("<2B2xI", cpu.mem_read(state + 224, 8))
        compare("initial position mode from wire", (mode, x_state, y_state),
                select_position_mode(slot, peaks_match, ring_available, prefer_ring, effective), (case,))
        seen_states.update((x_state, y_state))
        if ring_available and peaks_match:
            # Copy the native secondary powers into the receiver's ring estimation inputs.
            cpu.mem_write(state + 344, bytes(cpu.mem_read(descriptor + 0x34C, 72)))
            result = stage_stack + 36
            cpu.mem_write(result, bytes(8))
            oracle.call(0x2B9C8, state, prepared, result, result + 4, FRAME_INPUT + 0x54C)
            ring = estimate_provisional_ring_position(
                (rows[2]["powers"], rows[3]["powers"]), (rows[0]["first_antenna"], rows[1]["first_antenna"]),
            )
            compare("provisional ring coordinates from wire", struct.unpack("<2f", cpu.mem_read(result, 8)),
                    ring if ring is not None else (0.0, 0.0), (case, x_state, y_state))
            compare("position states after the ring estimate", tuple(cpu.mem_read(state + 224, 2)),
                    (x_state, y_state) if ring is not None else (6, 6), (case,))
            ring_frames += 1
            ring_results.add(ring is not None)
    compare("position routing fixture coverage", seen_states, {1, 2, 5}, ())
    compare("provisional ring fixture coverage", ring_results, {False, True}, ())
    print("Position tracking and initial routing: 512 wire frames matched through native tip and ring selection")
    print(f"Provisional ring position: {ring_frames} wire frames matched through the native estimator")


def check_disabled_position_edge_gate(oracle: WindowsPenOracle, panel_config: bytes) -> None:
    """Verify the installed OLED receiver bypasses the optional extra edge check."""
    cpu = oracle.cpu
    state, frame, result = (SCRATCH + offset for offset in (0x4800, 0x4A00, 0x4D00))
    cpu.mem_write(PANEL, panel_config)
    cpu.mem_write(state, bytes(48))
    oracle.call(0x20CC8, state, PANEL + 0x490)
    # Supply no antenna pointers so an unexpected entry into the check fails.
    cpu.mem_write(frame, bytes(736))
    for mode in range(256):
        cpu.mem_write(frame + 100, bytes((mode,)))
        cpu.mem_write(result, bytes(2))
        oracle.call(0x20BF0, state, result, frame)
        compare("optional position edge gate bypass", tuple(cpu.mem_read(result, 2)), (0, 0), (mode,))
    print("Optional position edge gate: bypass verified for all 256 mode bytes on the installed OLED project")


def check_lift_reset(oracle: WindowsPenOracle) -> None:
    """Follow a parsed lift through the manager's reset branch with OS feedback stubbed."""
    from unicorn import UC_HOOK_CODE

    cpu, reg, base = oracle.cpu, oracle.reg, oracle.base
    cpu.mem_map(LIFT_MANAGER, 0x5000)
    thread, vector, slot = (LIFT_MANAGER + offset for offset in (0x4100, 0x4200, 0x4300))
    tls_index, = struct.unpack("<I", cpu.mem_read(base + 0x9160B8, 4))
    cpu.mem_write(thread + 88, struct.pack("<Q", vector))
    cpu.mem_write(vector + 8 * tls_index, struct.pack("<Q", slot))
    cpu.reg_write(reg.UC_ARM64_REG_X18, thread)

    def skip_feedback(cpu, _address, _size, _data):
        cpu.reg_write(reg.UC_ARM64_REG_PC, cpu.reg_read(reg.UC_ARM64_REG_LR))

    callbacks = [cpu.hook_add(UC_HOOK_CODE, skip_feedback, begin=base + offset, end=base + offset)
                 for offset in (0x53C98, 0x629B8)]
    try:
        for case, holds in enumerate(((1, 20), (20, 1), (20, 20), (0, 0))):
            read_ccp_block(oracle, struct.pack("<BBH4B", 0x63, 0, 4, 1, 0, 0, 0))
            oracle.call(0x67730, REPLAY_STATE)
            compare("native reset input frame ready", cpu.reg_read(reg.UC_ARM64_REG_W0), 1, (case,))
            receiver = LIFT_MANAGER + 0x1B70
            prepared_report = LIFT_MANAGER + 0x200
            cpu.mem_write(receiver + 84, bytes((2, 5)) + bytes((1,)) * 18)
            cpu.mem_write(receiver + 0x70 + 2344, bytes((*holds, 8)))
            cpu.mem_write(prepared_report + 160, bytes(4))
            cpu.reg_write(reg.UC_ARM64_REG_X21, LIFT_MANAGER)
            cpu.reg_write(reg.UC_ARM64_REG_X22, FRAME_INPUT)
            cpu.reg_write(reg.UC_ARM64_REG_W23, 1)
            cpu.reg_write(reg.UC_ARM64_REG_W19, 0)
            cpu.reg_write(reg.UC_ARM64_REG_SP, SCRATCH + 0x8000)
            end = base + 0x6E474
            cpu.emu_start(base + 0x6E090, end, timeout=100000, count=20000)
            compare("Windows lift reset branch completed", cpu.reg_read(reg.UC_ARM64_REG_PC), end, (case,))
            compare("lift frame consumed", cpu.mem_read(FRAME_LIFT, 1)[0], 0, (case,))
            compare("position hold cleared", tuple(cpu.mem_read(receiver + 0x70 + 2344, 3)), (0, 0, 0), (case,))
            compare("lift-only report status", cpu.reg_read(reg.UC_ARM64_REG_W0), 0, (case,))
            compare("unavailable angles after lift",
                    struct.unpack("<2H", cpu.mem_read(prepared_report + 160, 4)), (0xFFFF, 0xFFFF), (case,))
            compare("position receiver idle after lift",
                    tuple(cpu.mem_read(prepared_report + offset, 1)[0] for offset in (176, 200, 201)),
                    (7, 3, 3), (case,))
    finally:
        for callback in callbacks:
            cpu.hook_del(callback)
    print("Pen lift reset: Windows cleared position state and returned no sample on four lift-only frames")


def check_pressure_block_boundaries(oracle: WindowsPenOracle, packets: list[bytes]) -> None:
    """Ensure the actual CCP dispatcher drops incomplete state before the next block."""
    for split in range(1, len(packets)):
        for part, group in enumerate((packets[:split], packets[split:])):
            read_ccp_block(oracle, b"".join(group))
            oracle.call(0x67730, REPLAY_STATE)
            ready = oracle.cpu.reg_read(oracle.reg.UC_ARM64_REG_W0)
            compare("incomplete pressure block", ready, 0, (split, part))
    for window_type, window_id, slot in ((6, 0, 0), (10, 21, 3), (10, 22, 4)):
        dft = struct.pack("<IBBHBB2x", 1, 0, window_id, 0, 0, window_type)
        read_ccp_block(oracle, struct.pack("<BBH", 0x5C, 0, len(dft)) + dft)
        occupied = [index for index in range(7) if int.from_bytes(oracle.cpu.mem_read(
            REPLAY_STATE + SLOT_BASE + index * SLOT_STRIDE, 4), "little") & DFT_VALID]
        compare("DFT slots across CCP blocks", occupied, [slot], (window_type, window_id))
    print(f"CCP block boundaries: all {len(packets) - 1} split points rejected")
    for excluded, packet in enumerate(packets):
        read_ccp_block(oracle, b"".join(packets[:excluded] + packets[excluded + 1:]))
        oracle.call(0x67730, REPLAY_STATE)
        ready = oracle.cpu.reg_read(oracle.reg.UC_ARM64_REG_W0)
        compare("pressure readiness with one record removed", ready, int(packet[0] == 0x81), (packet[0],))
    print("Pressure readiness: only the per-window threshold record is optional")


def check_position_rows(
    oracle: WindowsPenOracle, signal: WindowsSignalOracle, report: WindowsReportOracle, rng: random.Random,
    receiver_config: bytes,
    edge_gains: tuple[tuple[tuple[float, float], tuple[float, float]], ...],
    edge_thresholds: tuple[int, int],
    panel_config: bytes,
) -> None:
    """Trace wire rows through native power preparation and interior position math."""
    cpu = oracle.cpu
    cpu.mem_write(FRAME_INPUT + 0x12F3, bytes(9))
    gain_table = struct.pack("<320x16f", *(gain for mode in edge_gains for pair in mode for gain in pair))
    cpu.mem_write(SCRATCH + 0x2400, gain_table)
    oracle.call(0x21578, SCRATCH + 0x2600, SCRATCH + 0x2400)
    mode_config = SCRATCH + 0x2700
    cpu.mem_write(mode_config, struct.pack("<44xI4xI", *edge_thresholds))
    cpu.mem_write(oracle.base + 0x909260, struct.pack("<Q", mode_config))
    for slot in (0, 1, 2, 3, 5, 7):
        shift = 0 if slot in (1, 2) else 2
        cpu.mem_write(FRAME_INPUT + 24, bytes((slot,)))
        for threshold in edge_thresholds:
            for power in range((threshold >> shift) - 1, (threshold >> shift) + 2):
                for powers in ((power, 0), (0, power)):
                    cpu.mem_write(PEN_STATE + 24, struct.pack("<I4xI", *powers))
                    oracle.call(0x36200, PEN_STATE, PRESSURE_REPORT, FRAME_INPUT)
                    compare("position edge threshold", cpu.mem_read(PRESSURE_REPORT + 184, 1)[0],
                            select_position_edge_mode(powers, slot, *edge_thresholds), (powers, slot))
    geometry = position_panel_geometry(panel_config)
    scales = geometry.scales()
    native_scales = signal.init_panel_position_scales(panel_config)
    native_pitch = struct.unpack("<2f", signal.cpu.mem_read(SCRATCH + 456, 8))
    pitch = (scales[0] / 100.0, scales[1] / 100.0)
    tilt_margins = standard_tilt_margins(receiver_config)
    compare("installed OLED position scales", native_scales, scales, ())
    print("Position scale initialization: both installed OLED scales matched exactly")
    antenna_end0, antenna_end1 = (count - 1 for count in geometry.antenna_counts)
    cpu.mem_write(PEN_STATE + 5556, struct.pack("<2H", *geometry.antenna_counts))
    selected_modes: set[int] = set()
    tilt_cases = accepted_tilts = 0
    for case in range(256):
        clipped = case >= 128
        edge_mode = (case // 2) % len(edge_gains)
        cpu.mem_write(oracle.base + 0x9090D0, bytes((edge_mode,)))
        window_type = 7 + case % 2
        selection = rng.sample(range(16), 4)
        ranges = (case % 4, antenna_end0 - case % 5, case % 6, antenna_end1 - case % 7)
        rows = []
        for bank in range(2):
            low, high = ranges[2 * bank:2 * bank + 2]
            for row in range(16):
                if clipped:
                    outside = 1 + (case // 8 + row) % 4
                    first = high - 8 + outside if (row + bank + case // 32) % 2 else low - outside
                    peak = 4
                else:
                    first = rng.randrange(low, high - 7)
                    peak = rng.randrange(1, 8)
                real = [rng.randrange(-500, 501) for _ in range(9)]
                imaginary = [rng.randrange(-500, 501) for _ in range(9)]
                real[peak] = 1000 + rng.randrange(2000)
                if clipped and row == 0:
                    weaker = (case // 2) % 2
                    power = (0, sum(edge_thresholds) // 2, 2 * edge_thresholds[0])[case % 3]
                    real[4] = math.isqrt(power // 5 if bank == weaker else power)
                    imaginary[4] = 0
                rows.append(DFT_BIN.pack(0, 0, *real, *imaginary, first, first + 8, first + peak, 0))
        payload = struct.pack("<IBBHBB2x", 1, 16, case, 0, 0, window_type) + b"".join(rows)
        detection_prefix = bytes((case + index) & 0xFF for index in range(9)) + bytes((case, 0, case ^ 0xFF))
        records = (
            (0x80, struct.pack("<52xII38xBx", 0xFFFF, 0xFFFF, 3)),
            (0x5D, struct.pack("<4x4B4x", *ranges)),
            (0x5A, struct.pack("<136x4B4xBBBx", *selection, 0, window_type, case)),
            (0x5C, payload),
            (0x5F, struct.pack("<4xBB10x", case, window_type)),
            (0x62, detection_prefix + struct.pack("<BBBx", 0, case, window_type)),
        )
        block = b"".join(struct.pack("<BBH", kind, 0, len(data)) + data for kind, data in records)
        read_ccp_block(oracle, block)
        oracle.call(0x67730, REPLAY_STATE)
        compare("position frame ready", cpu.reg_read(oracle.reg.UC_ARM64_REG_W0), 1, (case,))
        compare("position row selectors", tuple(cpu.mem_read(FRAME_INPUT + 0x12D8, 4)), tuple(selection), (case,))
        compare("position antenna limits", tuple(cpu.mem_read(FRAME_INPUT + 7, 4)), ranges, (case,))
        detection = FRAME_INPUT + 0x12E0
        compare("detection chip forwarded to position frame", cpu.mem_read(detection + 9, 1)[0], 0, (case,))
        forwarded = (*cpu.mem_read(detection, 9), cpu.mem_read(detection + 10, 1)[0],
                     cpu.mem_read(detection + 19, 1)[0], cpu.mem_read(detection + 28, 1)[0])
        compare("detection fields forwarded to position frame", forwarded, tuple(detection_prefix), (case,))
        parsed_records = [asdict(record) for record in parse_vendor(block)]
        parsed_window = dft_fields(payload, include_bins=True)
        expected = position_inputs_from_records(
            parsed_records, parsed_window,
            edge_gains[edge_mode] if clipped else None,
        )
        if expected is None:
            raise ValueError(f"synthetic position frame {case} did not provide all four complete rows")
        oracle.call(0x35F28, PEN_STATE, PRESSURE_REPORT, FRAME_INPUT, instruction_limit=50000)
        primary_peaks_match = all(position_peak_matches(row["powers"], row["first_antenna"],
                                                       row["peak_antenna"]) for row in expected[:2])
        compare("both primary peaks match", bool(cpu.mem_read(PEN_STATE + 5561, 1)[0]),
                primary_peaks_match, (case,))
        compare("position peaks", list(cpu.mem_read(PEN_STATE + 5552, 4)),
                [axis["peak_antenna"] for axis in expected], (case,))
        for offset, key in ((5264, "powers"), (5408, "measured_powers")):
            actual = struct.unpack("<36I", cpu.mem_read(PEN_STATE + offset, 144))
            compare("position powers from wire", actual,
                    tuple(power for row in expected for power in row.get(key, row["powers"])),
                    (case, offset))
        if clipped:
            bank0 = parsed_window["bank0_bins"][0]
            bank1 = parsed_window["bank1_bins"][0]
            powers = tuple(row["real"][4] ** 2 + row["imaginary"][4] ** 2 for row in (bank0, bank1))
            active_slot = window_type - 6
            compare("edge selection source slot", cpu.mem_read(FRAME_INPUT + 24, 1)[0], active_slot, (case,))
            oracle.call(0x205D8, PEN_STATE + 4968, PEN_STATE + 24, FRAME_INPUT)
            compare("edge mode center powers", struct.unpack("<I4xI", cpu.mem_read(PEN_STATE + 24, 12)),
                    powers, (case,))
            oracle.call(0x36200, PEN_STATE, PRESSURE_REPORT, FRAME_INPUT)
            automatic = select_position_edge_mode(powers, active_slot, *edge_thresholds)
            compare("selected edge gain mode", cpu.mem_read(PRESSURE_REPORT + 184, 1)[0], automatic, (case,))
            compare("active edge gain mode", cpu.mem_read(oracle.base + 0x9090D0, 1)[0], automatic, (case,))
            selected_modes.add(automatic)
            oracle.call(0x35F28, PEN_STATE, PRESSURE_REPORT, FRAME_INPUT, instruction_limit=50000)
            corrected = position_inputs_from_records(parsed_records, parsed_window, edge_gains[automatic])
            if corrected is None:
                raise ValueError(f"synthetic position frame {case} is missing corrected powers")
            compare("corrected powers after edge mode selection",
                    struct.unpack("<36I", cpu.mem_read(PEN_STATE + 5264, 144)),
                    tuple(power for row in corrected for power in row["powers"]), (case,))
            check_edge_baselines(oracle, signal, case, parsed_window, corrected, ranges,
                                 receiver_config, scales, native_scales)
            continue
        primary = expected[:2]
        model_id = (0, 8, 0x10, 0x13)[case // 4 % 4]
        model_class = pen_model_class(model_id)
        compare("position model tuning", signal.init_pen_position_model(receiver_config, model_id),
                model_class, (case, model_id))
        receiver_state = (case // 2) % 2
        evidence = (PositionEvidence(True), PositionEvidence(True))
        _, native_state = signal.select_position_state(
            evidence, 1, receiver_state, True, False, bool(receiver_config[1249]),
        )
        mode, _, _ = select_position_mode(receiver_state, True, False, bool(receiver_config[1249]), evidence)
        compare("position centroid mode", native_state[0], mode, (case, receiver_state))
        exponents = standard_position_exponents(receiver_config, model_class)
        native_powers = struct.unpack("<18I", cpu.mem_read(PEN_STATE + 5264, 72))
        ring_rows = struct.unpack("<18I", cpu.mem_read(PEN_STATE + 5264 + 72, 72))
        ring_powers = (list(ring_rows[:9]), list(ring_rows[9:]))
        rings = compare_ring_position(signal, ring_powers, ring_powers,
                                      [row["peak_antenna"] for row in expected[2:]], ranges, (False, False), case)
        peaks = list(cpu.mem_read(PEN_STATE + 5552, 2))
        native_centroids = signal.standard_tip_centroids(
            [native_powers[:9], native_powers[9:]],
            [peak - row["first_antenna"] for peak, row in zip(peaks, primary)],
            peaks, native_state[0],
        )
        tip_centroids = []
        for axis, row in enumerate(primary):
            position = standard_tip_position(
                row["powers"], row["first_antenna"], row["peak_antenna"],
                exponents[mode][axis], scales[axis],
            )
            if position is None:
                raise ValueError(f"synthetic interior tip position is invalid: {case}, bank {axis}")
            centroid, units = position
            tip_centroids.append(centroid)
            if not math.isclose(native_centroids[axis], centroid, abs_tol=2e-12, rel_tol=1e-12):
                compare("standard tip centroid", native_centroids[axis], centroid, (case, axis, mode))
            compare("single-panel position scaling",
                    signal.scale_panel_position(native_centroids[axis], axis, native_scales[axis]),
                    units, (case, axis, mode))
        if all(ring.centroid != -1.0 for ring in rings):
            limits = ((ranges[0], ranges[1]), (ranges[2], ranges[3]))
            flip_x, flip_y = bool(case & 16), bool(case & 32)
            native_tilt = report.tilt_from_ring(native_centroids, rings, ring_powers, limits, receiver_config,
                                                native_pitch, model_id, flip_x, flip_y)
            compare("standard angles from wire centroids", native_tilt,
                    standard_tilt_from_ring((tip_centroids[0], tip_centroids[1]), rings, ring_powers,
                                            limits, tilt_margins, pitch, model_id, flip_x=flip_x, flip_y=flip_y),
                    (case, model_id))
            tilt_cases += 1
            accepted_tilts += native_tilt[0] != 0xFFFF
    print("Position preparation: both banks and both groups matched on 128 interior and 128 edge wire frames")
    compare("covered automatic edge modes", selected_modes, {0, 1, 2}, ())
    print("Position edge selection: 72 threshold cases and 128 wire frames matched in all three modes")
    print("Interior tip position: both centroids and single-panel unit conversion matched on 128 wire frames")
    print("Edge position: both baseline-corrected banks and prepared tip centroids matched on 128 wire frames")
    print("Ring position: initial estimates matched on 256 wire frames and conditioned estimates on 128")
    if not accepted_tilts:
        raise ValueError("wire fixtures must include an accepted standard tilt")
    print(f"Standard tilt from wire centroids: {tilt_cases} frames matched ({accepted_tilts} accepted)")


def check_edge_baselines(
    oracle: WindowsPenOracle, signal: WindowsSignalOracle, case: int, window: dict, corrected: list[dict],
    ranges: tuple[int, int, int, int], receiver_config: bytes,
    scales: tuple[float, float], native_scales: tuple[float, float],
) -> None:
    selectors = [row["frequency_row"] for row in corrected]
    peaks = [row["peak_antenna"] for row in corrected]
    centers = [peak - row["first_antenna"] for peak, row in zip(peaks[:2], corrected)]
    anchors = peaks.copy()
    flips = bool(case & 4), bool(case & 8)
    inputs, native_inputs = [], []
    native_powers = struct.unpack("<36I", oracle.cpu.mem_read(PEN_STATE + 5264, 144))
    native_measured = struct.unpack("<36I", oracle.cpu.mem_read(PEN_STATE + 5408, 144))
    for index, row in enumerate(corrected):
        band = window[f"bank{row['bank']}_bins"][row["frequency_row"]]
        real, imaginary = band["real"], band["imaginary"]
        # Standard capture replay evaluates power independently from the native parser.
        inputs.append(PositionBaseline(real, imaginary, tuple(row["powers"]), tuple(row["measured_powers"])))
        start = index * 9
        native_inputs.append(PositionBaseline(real, imaginary, native_powers[start:start + 9],
                                              native_measured[start:start + 9]))
    native_rows = signal.position_baselines(native_inputs, selectors, peaks, centers, anchors, ranges, flips)
    rows = []
    for i, row in enumerate(inputs):
        bank = i % 2
        bounds = (ranges[2 * bank], ranges[2 * bank + 1])
        adjusted = adjust_position_baseline(row, peaks[i], centers[bank], anchors[i], bounds,
                                            secondary=i >= 2, flip_edges=flips[bank])
        compare("position baseline after edge gain selection", native_rows[i], adjusted, (case, i))
        rows.append(adjusted)

    model = (0, 8, 0x10, 0x13)[case // 4 % 4]
    mode = (case // 2) % 2
    signal.init_pen_position_model(receiver_config, model)
    windows_position = signal.standard_tip_centroids(
        [row.measured_powers for row in native_rows[:2]], centers, peaks[:2], mode,
    )
    exponents = standard_position_exponents(receiver_config, pen_model_class(model))[mode]
    for bank, row in enumerate(rows[:2]):
        centroid = centroid_3pt_power(row.measured_powers, centers[bank], peaks[bank], exponents[bank])
        if not math.isclose(windows_position[bank], centroid, abs_tol=2e-12, rel_tol=1e-12):
            compare("edge tip centroid", windows_position[bank], centroid, (case, bank))
        if centroid >= 0:
            compare("edge tip panel units",
                    signal.scale_panel_position(windows_position[bank], bank, native_scales[bank]),
                    scale_pen_antenna_centroid(centroid, scales[bank]), (case, bank))

    ring_powers = [row.powers for row in native_inputs[2:]]
    ring_measured = [row.measured_powers for row in native_inputs[2:]]
    ring_conditioned = [row.powers for row in native_rows[2:]]
    allow_edge = bool(case & 16), bool(case & 32)
    compare_ring_position(signal, ring_powers, ring_measured, peaks[2:], ranges, allow_edge, case)
    compare_ring_position(signal, ring_powers, ring_measured, peaks[2:], ranges, allow_edge, case, ring_conditioned)


def check_shifted_baseline_centers(signal: WindowsSignalOracle) -> None:
    rng = random.Random(0x32B00)
    limits = (0, 45), (3, 67)
    for case in range(512):
        centers = tuple(rng.randrange(3, 6) for _ in limits)
        flips = bool(case & 1), bool(case & 2)
        rows, peaks = [], []
        for axis in range(4):
            low, high = limits[axis % 2]
            peak = rng.choice((low, low + 1, low + 2, 20, high - 2, high - 1, high))
            real = tuple(rng.randint(-32768, 32767) for _ in range(9))
            imaginary = tuple(rng.randint(-32768, 32767) for _ in range(9))
            powers = tuple(r * r + i * i for r, i in zip(real, imaginary))
            measured = tuple(power if low <= peak - 4 + index <= high else 0
                             for index, power in enumerate(powers))
            rows.append(PositionBaseline(real, imaginary, powers, measured))
            peaks.append(peak)
        actual = signal.position_baselines(rows, (0, 0, 1, 1), peaks, centers, peaks,
                                           limits[0] + limits[1], flips)
        for axis, row in enumerate(rows):
            bank = axis % 2
            expected = adjust_position_baseline(row, peaks[axis], centers[bank], peaks[axis], limits[bank],
                                                secondary=axis >= 2, flip_edges=flips[bank])
            compare("baseline with shifted centers", actual[axis], expected, (case, axis))
    print("Position baseline with shifted centers: 2,048 synthetic rows matched")


def check_pressure_masks(
    oracle: WindowsPenOracle, rng: random.Random, pressure_signals: list[PressureSignal], tuning: bytes,
) -> None:
    """Check JNR extraction, coarse pressure, and refinement routing from raw DFT."""
    from unicorn import UC_HOOK_CODE

    bank_values = ()
    digital_bins = None
    full_pressure = False

    def memset(cpu, _address, _size, _data):
        address = cpu.reg_read(oracle.reg.UC_ARM64_REG_X0)
        value = cpu.reg_read(oracle.reg.UC_ARM64_REG_X1) & 0xFF
        count = cpu.reg_read(oracle.reg.UC_ARM64_REG_X2)
        if count not in (280, 576):
            raise ValueError(f"unexpected JNR mask memset length {count}")
        cpu.mem_write(address, bytes((value,)) * count)
        cpu.reg_write(oracle.reg.UC_ARM64_REG_PC, cpu.reg_read(oracle.reg.UC_ARM64_REG_LR))

    def after_pressure_copy(cpu, _address, _size, _data):
        if not full_pressure:
            cpu.reg_write(oracle.reg.UC_ARM64_REG_PC, STOP)

    def after_ccp_dispatch(cpu, _address, _size, _data):
        cpu.reg_write(oracle.reg.UC_ARM64_REG_PC, STOP)

    def before_pressure_merge(cpu, _address, _size, _data):
        nonlocal bank_values
        stack = cpu.reg_read(oracle.reg.UC_ARM64_REG_SP)
        bank_values = struct.unpack("<HBxHB", cpu.mem_read(stack + 8, 7))

    def digital_receiver(cpu, _address, _size, _data):
        nonlocal digital_bins
        window = cpu.reg_read(oracle.reg.UC_ARM64_REG_X2)
        digital_bins = tuple(cpu.mem_read(window + 689, 2))
        # Record dispatch while leaving the separate digital demodulator unexecuted.
        cpu.reg_write(oracle.reg.UC_ARM64_REG_PC, cpu.reg_read(oracle.reg.UC_ARM64_REG_LR))

    hooks = ((0x7EB158, memset), (AFTER_CCP_DISPATCH, after_ccp_dispatch), (0x36AB0, after_pressure_copy),
             (0x35B28, before_pressure_merge), (0x2F078, digital_receiver))
    for rva, callback in hooks:
        address = oracle.base + rva
        oracle.cpu.hook_add(UC_HOOK_CODE, callback, begin=address, end=address)

    cpu = oracle.cpu
    cpu.mem_write(PANEL, struct.pack("<HH76x", 46, 68))
    cpu.mem_write(PANEL + 0x100, struct.pack("<fBB", PRESSURE_THRESHOLD, 0, 5))
    cpu.mem_write(PEN_STATE + 8, struct.pack("<Q", PANEL))
    cpu.mem_write(FSK_CONFIG, tuning)
    cpu.mem_write(REPLAY_STATE + 35, struct.pack("<Q", FRAME_AREA))
    cpu.mem_write(REPLAY_STATE + 59, struct.pack("<Q", PANEL))
    # The single-threaded emulator supplies no-op callbacks for the Windows synchronization object.
    return_stub = METADATA_CALLBACKS + 0x40
    cpu.mem_write(return_stub, bytes.fromhex("c0035fd6"))
    cpu.mem_write(METADATA_CALLBACKS,
                  struct.pack("<4Q", METADATA_CALLBACKS + 8, return_stub, return_stub, return_stub))
    cpu.mem_write(REPLAY_STATE + 0x666E, struct.pack("<Q", METADATA_CALLBACKS))
    cpu.mem_write(oracle.base + 0x7F6480, struct.pack("<Q", return_stub))
    pressure_tuning = PressureFskTuning(
        carrier_pairs(tuning, 5), tuning[TUNING_FIELDS["fsk_power_gain"]],
        tuning[TUNING_FIELDS["single_carrier_floor_scale"]],
    )
    count = 0
    for kind in READ_JNR:
        size = 96 if kind == 0x58 else 100
        for payload in (bytes(size), b"\xff" * size, *(rng.randbytes(size) for _ in range(126))):
            full_pressure = False
            signal_index = count // 2
            signal = pressure_signals[signal_index % len(pressure_signals)] if count % 2 else None
            if signal is not None:
                _, layout, mask_offset, mode_offset = JNR_RECORDS[kind]
                payload = bytearray(size)
                struct.pack_into(layout, payload, mask_offset, 0xFFFF, 0xFFFF)
                payload[mode_offset] = 3
            packet = struct.pack("<BBH", kind, 0, len(payload)) + payload
            jnr = parse_vendor(packet)[0]
            fields = jnr.fields
            expected = fields["bank0_frequency_mask"], fields["bank1_frequency_mask"]
            powers = [[rng.randrange(2**32) for _ in range(6)] for _ in range(2)]
            dft_payload = make_pressure_payload(powers, signal, count)
            wire_records = assemble_pressure_frame(oracle, packet, dft_payload, signal, count)
            masks = struct.unpack("<II", cpu.mem_read(FRAME_INPUT + 0xA4, 8))
            compare("JNR frequency masks", masks, expected, (kind, count))
            receiver_mode = cpu.mem_read(FRAME_INPUT + 172, 1)[0]
            compare("JNR digital receiver mode", receiver_mode, fields["digital_receiver_mode"], (kind, count))
            oracle.call(0x36A58, PEN_STATE, PANEL, PANEL, PRESSURE_INPUT, FRAME_INPUT)
            pressure_masks = struct.unpack("<II", cpu.mem_read(PRESSURE_INPUT + 52, 8))
            compare("pressure receiver masks", pressure_masks, expected, (kind, count))

            cpu.mem_write(PRESSURE_INPUT + 656, struct.pack("<Q", FRAME_INPUT + 0x54C))
            cpu.mem_write(PRESSURE_INPUT + 772, b"\x01")
            cpu.mem_write(PRESSURE_STATE, bytes(96))
            previous = rng.randrange(257), rng.randrange(257)
            cpu.mem_write(PRESSURE_STATE + 52, struct.pack("<HH", *previous))
            cpu.mem_write(PRESSURE_STATE + 64, struct.pack("<Q", PANEL + 0x100))
            raw_dft = dft_fields(dft_payload)
            expected_banks = tuple(
                estimate_pressure_bank(raw_dft[f"bank{bank}_power"][:6], mask,
                                       previous_index=previous[bank]) if mask & 0x7F else None
                for bank, mask in enumerate(expected)
            )
            expected_values = tuple(
                value for bank in expected_banks for value in ((bank.index, bank.peak_bin) if bank else (0, 0))
            )
            for digital_only in (False, True):
                cpu.mem_write(PRESSURE_INPUT + 774, bytes((digital_only,)))
                bank_values = ()
                digital_bins = None
                oracle.call(0x359C0, PRESSURE_STATE, PRESSURE_RESULT, PRESSURE_INPUT)
                compare("per-bank pressure from wire", bank_values, expected_values, (kind, count))
                index, = struct.unpack("<H", cpu.mem_read(PRESSURE_RESULT, 2))
                expected_index, selected_bin = select_pressure_refinement(*expected_banks, digital_only=digital_only)
                compare("merged pressure index", index, expected_index, (kind, count, digital_only))
                expected_bins = (selected_bin, selected_bin) if selected_bin is not None else None
                compare("digital pressure dispatch", digital_bins, expected_bins, (kind, count, digital_only))
            # Pass the correlation block and frame state at the original pressure entry.
            frame_kind = (0, 1, 2, 3, 4, 5, 255)[count % 7]
            mode = (count // 7) % 3
            window_present = bool((count // 21) % 2)
            if signal is not None:
                decode_frame_pressure_symbols(oracle, signal)
                decoded = decode_pressure_records(wire_records, dft_fields(dft_payload, include_bins=True),
                                                  pressure_tuning)
                compare("packet-backed pressure FSK", decoded, (signal.bits, signal.strengths), (kind, count))
                bits, correlations = decoded
            else:
                correlations = (
                    [8, -8, 8, -8, 8, -8],
                    [8, -8, 4, -8, 8, -8],
                    [0, 4, -4, 0, 4, -4],
                    [rng.randrange(-8, 9) for _ in range(6)],
                )[signal_index % 4]
                bits = [rng.randrange(2) for _ in range(6)]
                cpu.mem_write(PRESSURE_SIGNAL, struct.pack("<6i8x6B14x", *correlations, *bits))
            cpu.mem_write(PEN_STATE + 91, bytes((frame_kind,)))
            cpu.mem_write(PEN_STATE + 104, bytes((mode,)))
            cpu.mem_write(PEN_STATE + 5560, bytes((window_present,)))
            cpu.mem_write(HOST_PRESSURE_STATE, bytes(96))
            cpu.mem_write(HOST_PRESSURE_STATE + 52, struct.pack("<HH", *previous))
            cpu.mem_write(HOST_PRESSURE_STATE + 64, struct.pack("<Q", PANEL + 0x100))
            full_pressure = True
            oracle.call(0x36CB8, PEN_STATE, FRAME_INPUT, PRESSURE_REPORT, PRESSURE_SIGNAL,
                        instruction_limit=12000)
            actual, = struct.unpack("<H", cpu.mem_read(PRESSURE_REPORT + 116, 2))
            coarse = 0
            if mode == 0 and frame_kind not in (2, 3, 4):
                coarse, _ = select_pressure_refinement(*expected_banks)
            refined = combine_hybrid_pressure_10bit(
                coarse, bits, pressure_symbol_confidence(correlations, PRESSURE_THRESHOLD),
                digital_only_6bit=mode == 1, digital_window_present=window_present,
            )
            compare("final pressure", actual, scale_pressure_internal(refined), (kind, count, mode))
            count += 1
    print(f"Pressure and refinement routing: {count} synthetic wire frames matched in both modes")
    print(f"Final pressure: {count} wire frames matched, {count // 2} with FSK decoded from the same DFT frame")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dll", type=Path)
    parser.add_argument("--ucrt", type=Path, help="local ARM64 Windows ucrtbase.dll for the pow import")
    args = parser.parse_args()
    try:
        oracle = WindowsPenOracle(args.dll)
        # The Windows decoder keeps its wire slots and assembled frame in separate objects.
        oracle.cpu.mem_map(SCRATCH + 0x10000, 0x2000)
        oracle.cpu.mem_map(FRAME_AREA, 0x10000)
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
        check_detection_routing(oracle, rng)
        check_position_peak_agreement(oracle)
        check_registered_handlers(oracle)
        check_lift_frames(oracle)
        check_lift_reset(oracle)
        tuning = read_pen_tuning(args.dll)
        pressure_signals = check_fsk_pressure(WindowsFskOracle(args.dll), tuning)
        check_pressure_masks(oracle, rng, pressure_signals, tuning)
        panel_config = read_position_panel_config(args.dll)
        receiver_config = read_position_receiver_config(args.dll)
        check_position_tracking_from_wire(oracle, panel_config, receiver_config)
        signal = WindowsSignalOracle(args.dll, args.ucrt)
        check_position_rows(oracle, signal, WindowsReportOracle(args.dll, args.ucrt), rng,
                            receiver_config, read_position_edge_gains(args.dll),
                            read_position_edge_thresholds(args.dll),
                            panel_config)
        check_shifted_baseline_centers(signal)
        check_disabled_position_edge_gate(oracle, panel_config)
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
