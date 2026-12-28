#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Check DFT power extraction and selected-carrier signal scores against Windows."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path
import random
import struct
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.check_pen_pressure_oracle import (
    BANK, CONFIG, SCRATCH, STATE, STOP, TEMP, WindowsPenOracle, compare,
)
from tools.check_pen_signal_oracle import WindowsSignalOracle, bits
from tools.pen_hasta_prototype import (
    FskReference, FskTone, classify_downlink_word, coherent_carrier_strength, count_weak_downlink_bits,
    decode_pressure_fsk, deinterleave_downlink_windows, encode_hamming16_11_odd, fsk_symbol_strength,
    normalised_carrier_strength, select_fsk_reference,
)
from tools.read_pen_tuning import ROLE_TABLES, TUNING_FIELDS, carrier_pairs, read_pen_tuning

DESCRIPTOR = TEMP + 0x100
CARRIERS = TEMP + 0x200
FRAME = TEMP + 0x400
TABLE = TEMP + 0x600
SYMBOL = TEMP + 0x700
ANTENNA_MASK = TEMP + 0x800
TONE_POWERS = TEMP + 0x900
TONE_AMPLITUDES = TEMP + 0xA00
PEN_WINDOW = TEMP + 0xB00


class WindowsFskOracle(WindowsPenOracle):
    def __init__(self, dll: Path):
        from unicorn import UC_HOOK_CODE

        super().__init__(dll)
        self.cache_only = False
        after_power_cache = self.base + 0x26A8C
        self.cpu.hook_add(UC_HOOK_CODE, self.stop_after_power_cache,
                          begin=after_power_cache, end=after_power_cache)

    def stop_after_power_cache(self, cpu, _address, _size, _data):
        # Symbol selection after this boundary needs the pen state and tuning table.
        if self.cache_only:
            cpu.reg_write(self.reg.UC_ARM64_REG_PC, STOP)

    def project_tuning(self, tuning: bytes) -> None:
        self.cpu.mem_write(STATE, bytes(1500))
        self.cpu.mem_write(CONFIG, tuning)
        self.call(0x262C0, STATE, FRAME, CONFIG, 0, 0)
        for name, native in (("fsk_power_gain", 1454), ("normalised_score_scale", 1458),
                             ("single_carrier_floor_scale", 1459), ("correlation_power_gain", 1460),
                             ("normalised_reference_divisor_scale", 1461)):
            compare(name, self.cpu.mem_read(STATE + native, 1)[0], tuning[TUNING_FIELDS[name]], ())

        self.cpu.mem_write(PEN_WINDOW, bytes(0x1308))
        for role in range(6):
            self.cpu.mem_write(PEN_WINDOW + 24, bytes((role,)))
            self.call(0x26830, STATE, PEN_WINDOW, FRAME, DESCRIPTOR)
            rows = carrier_pairs(tuning, role)
            compare("carrier count", self.cpu.mem_read(DESCRIPTOR + 64, 1)[0], len(rows), (role,))
            self.cpu.mem_write(SYMBOL, bytes(8))
            self.call(0x25FC0, STATE, DESCRIPTOR, SYMBOL)
            pointer, = struct.unpack("<Q", self.cpu.mem_read(SYMBOL, 8))
            expected = CONFIG + ROLE_TABLES[role][0] if rows else 0
            compare("project carrier table pointer", pointer, expected, (role,))
            for index, pair in enumerate(rows):
                native = bytes(self.cpu.mem_read(pointer + 12 * index + 4, 2))
                compare("project carrier pair", native,
                        bytes(row if row is not None else 255 for row in pair), (role, index))
        print("OLED project tuning: verified the six role counts, selected tables and five gain fields")

    def load_banks(self, banks: tuple[list[FskTone], list[FskTone]]) -> None:
        self.cpu.mem_write(STATE, bytes(1500))
        self.cpu.mem_write(DESCRIPTOR, struct.pack("<Q57xB22xB27x", BANK, 4, len(banks[0])))
        for bank, tones in enumerate(banks):
            rows = b"".join(struct.pack("<8x18h4b", *tone.real, *tone.imaginary,
                                        tone.first_antenna, tone.first_antenna + 8,
                                        tone.first_antenna + 4, 0) for tone in tones)
            self.cpu.mem_write(BANK + 768 * bank, rows.ljust(768, b"\0"))

    def cache_powers(self, banks: tuple[list[FskTone], list[FskTone]]) -> None:
        self.load_banks(banks)
        self.cache_only = True
        try:
            self.call(0x26910, STATE, SYMBOL, DESCRIPTOR)
        finally:
            self.cache_only = False

    def fsk_window(
        self, banks: tuple[list[FskTone], list[FskTone]], tuning: bytes, *, pressure: PressureSignal | None = None,
    ) -> tuple[list[int], list[int]]:
        # The descriptor holds the second wire bank first.
        self.load_banks((banks[1], banks[0]))
        self.cpu.mem_write(CONFIG, tuning)
        self.cpu.mem_write(FRAME, bytes(96))
        self.call(0x262C0, STATE, FRAME, CONFIG, 0, 0)
        self.cpu.mem_write(STATE + 1448, struct.pack("<I", 3))

        role = 5 if pressure is not None else 4
        count = len(carrier_pairs(tuning, role))
        self.cpu.mem_write(DESCRIPTOR + 64, bytes((count, role)))
        for offset, pointer in ((24, TONE_POWERS), (40, ANTENNA_MASK), (48, ANTENNA_MASK),
                                (56, TONE_AMPLITUDES), (80, ANTENNA_MASK), (96, TABLE)):
            self.cpu.mem_write(DESCRIPTOR + offset, struct.pack("<Q", pointer))
        self.cpu.mem_write(ANTENNA_MASK, bytes(128))
        if pressure is not None:
            # Supply the prepared JNR carrier masks and the FSK receiver mode.
            self.cpu.mem_write(ANTENNA_MASK + 52, struct.pack("<IIB", 0xFFFF, 0xFFFF, 3))
            thresholds = pressure.thresholds
            amplitudes = pressure.amplitudes
            powers = pressure.powers
        else:
            thresholds = [1] * 8
            amplitudes = [30] * 32
            powers = [row.power_at(4) for bank in banks for row in bank]
        self.cpu.mem_write(TABLE, struct.pack("<8H", *thresholds))
        self.cpu.mem_write(TONE_AMPLITUDES, struct.pack("<32H", *amplitudes))
        self.cpu.mem_write(TONE_POWERS, struct.pack("<32I", *powers))

        self.call(0x26910, STATE, SYMBOL, DESCRIPTOR, instruction_limit=50000)
        compare("digital symbols returned", bytes(self.cpu.mem_read(SYMBOL + 40, 9)),
                struct.pack("<B3xIB", count, 3, 1), (role,))
        strengths = list(struct.unpack(f"<{count}i", self.cpu.mem_read(SYMBOL, count * 4)))
        return list(self.cpu.mem_read(SYMBOL + 32, count)), strengths

    def cached_row(self, bank: int, row: int) -> tuple[int, ...]:
        start = STATE + (0x124 if bank == 1 else 0x148) + 72 * row
        return struct.unpack("<9I", self.cpu.mem_read(start, 36))

    def strength(self, carriers: tuple[int, int], bank: int, antenna: int,
                 origin_tone: int, divisors: tuple[int, int], thresholds: tuple[int, int],
                 gain: int, lone_power_scale: int, reference_floor: int) -> int:
        self.cpu.mem_write(STATE, struct.pack("<QQ", FRAME, CONFIG))
        self.cpu.mem_write(STATE + 1454, bytes((gain,)))
        self.cpu.mem_write(STATE + 1459, bytes((lone_power_scale,)))
        self.cpu.mem_write(FRAME, bytes(96))
        self.cpu.mem_write(CONFIG, bytes(512))
        self.cpu.mem_write(CONFIG + 264 + 4 * (1 - bank), struct.pack("<I", reference_floor))
        self.cpu.mem_write(CONFIG + 292, b"\x01")
        self.cpu.mem_write(DESCRIPTOR + 65, b"\x01" if reference_floor else b"\x04")
        self.cpu.mem_write(DESCRIPTOR + 96, struct.pack("<Q", TABLE))
        self.cpu.mem_write(CARRIERS, struct.pack("<4xBB6x", *carriers))
        self.cpu.mem_write(TABLE, struct.pack("<8H", *(thresholds * 4)))
        self.cpu.mem_write(SYMBOL, struct.pack("<b3xIBB2xII", antenna, 1 - bank,
                                               0, origin_tone, *divisors))
        self.call(0x27620, STATE, DESCRIPTOR, SYMBOL, 0, CARRIERS, int(bool(reference_floor)))
        bits = self.cpu.reg_read(self.reg.UC_ARM64_REG_W0)
        return struct.unpack("<i", struct.pack("<I", bits))[0]

    def correlation(self, bank: int, antenna: int, origin: int,
                    thresholds: tuple[int, int], radius: int, *, normalised: bool,
                    scale: int, prefer_origin: bool, blocked: set[int]) -> int:
        self.cpu.mem_write(STATE, struct.pack("<QQ", FRAME, CONFIG))
        self.cpu.mem_write(STATE + 1453, b"\0")
        self.cpu.mem_write(STATE + 1458, bytes((scale, 4, 2, 1)))
        self.cpu.mem_write(FRAME, bytes(96))
        self.cpu.mem_write(CONFIG, bytes(512))
        self.cpu.mem_write(CONFIG + 294, bytes((radius, radius)))
        self.cpu.mem_write(DESCRIPTOR + 40, struct.pack("<QQ", ANTENNA_MASK, ANTENNA_MASK))
        self.cpu.mem_write(DESCRIPTOR + 96, struct.pack("<Q", TABLE))
        self.cpu.mem_write(ANTENNA_MASK, bytes(int(index - 6 in blocked) for index in range(128)))
        self.cpu.mem_write(CARRIERS, struct.pack("<4xBB6x", 0, 1))
        self.cpu.mem_write(TABLE, struct.pack("<8H", *(thresholds * 4)))
        self.cpu.mem_write(SYMBOL, struct.pack("<b3xIBB10x", antenna, 1 - bank, 0, origin))
        self.cpu.mem_write(SCRATCH + 0x8000, bytes((prefer_origin,)))
        self.cpu.reg_write(self.reg.UC_ARM64_REG_X7, 0)
        self.call(0x27998, STATE, DESCRIPTOR, SYMBOL, 0, CARRIERS, 1 - bank, int(normalised))
        value = self.cpu.reg_read(self.reg.UC_ARM64_REG_W0)
        return struct.unpack("<i", struct.pack("<I", value))[0]

    def reference(self, powers, amplitudes, peaks, levels, mode: int, gain: int,
                  role: int, row_indices: tuple[int, int]) -> tuple[FskReference, int] | None:
        tone = FskTone(20, (0,) * 9, (0,) * 9)
        self.cache_powers(([tone] * 16, [tone] * 16))
        self.cpu.mem_write(STATE + 8, struct.pack("<Q", CONFIG))
        # This case checks reference selection with the optional divisor adjustment inactive.
        self.cpu.mem_write(STATE + 224, bytes((role,)))
        self.cpu.mem_write(STATE + 1444, struct.pack("<I", mode))
        self.cpu.mem_write(STATE + 1454, bytes((gain,)))
        for offset, pointer in ((24, TONE_POWERS), (56, TONE_AMPLITUDES),
                                (80, ANTENNA_MASK), (96, TABLE)):
            self.cpu.mem_write(DESCRIPTOR + offset, struct.pack("<Q", pointer))
        self.cpu.mem_write(DESCRIPTOR + 65, bytes((role,)))
        self.cpu.mem_write(TONE_POWERS, bytes(128))
        self.cpu.mem_write(TONE_AMPLITUDES, bytes(64))
        self.cpu.mem_write(ANTENNA_MASK, bytes(64))
        self.cpu.mem_write(CARRIERS, struct.pack("<4xBB6x", *row_indices))
        self.cpu.mem_write(TABLE, struct.pack("<8H", *levels[0], *levels[1], *levels[0], *levels[1]))
        self.cpu.mem_write(SYMBOL, bytes(32))
        for bank in range(2):
            for carrier, row_index in enumerate(row_indices):
                if row_index == 255:
                    continue
                reference_row = row_index + {0: 8, 2: 4}.get(role, 0)
                pos = 16 * bank + reference_row
                self.cpu.mem_write(BANK + 768 * (1 - bank) + 48 * row_index + 46,
                                   struct.pack("<b", peaks[bank][carrier]))
                self.cpu.mem_write(TONE_POWERS + 4 * pos, struct.pack("<I", powers[bank][carrier]))
                self.cpu.mem_write(TONE_AMPLITUDES + 2 * pos,
                                   struct.pack("<H", amplitudes[bank][carrier]))
        self.cpu.reg_write(self.reg.UC_ARM64_REG_X7, 0)
        self.call(0x270E0, STATE, DESCRIPTOR, SYMBOL, 0, SYMBOL + 32, CARRIERS, 0)
        if not self.cpu.reg_read(self.reg.UC_ARM64_REG_W0):
            return None
        antenna, bank, row, carrier, zero_divisor, one_divisor = struct.unpack(
            "<b3xIBB2x2I", self.cpu.mem_read(SYMBOL, 20),
        )
        return FskReference(bank, carrier, antenna, (zero_divisor, one_divisor)), row


def check_fsk(oracle: WindowsFskOracle) -> None:
    rng = random.Random(0x0C83)
    cached = symbols = 0
    for trial in range(128):
        banks = ([], [])
        limit = (32, 256, 2048, 32768)[trial % 4]
        for bank in banks:
            for _ in range(16):
                real = tuple(rng.randrange(-limit, limit) for _ in range(9))
                imaginary = tuple(rng.randrange(-limit, limit) for _ in range(9))
                bank.append(FskTone(rng.randrange(34, 37), real, imaginary))
        banks[0][0] = FskTone(34, (-32768,) * 9, (-32768,) * 9)
        oracle.cache_powers(banks)
        for bank, tones in enumerate(banks):
            for row, tone in enumerate(tones):
                powers = tuple(tone.power_at(offset) for offset in range(9))
                compare("DFT power cache", oracle.cached_row(bank, row), powers, (trial, bank, row))
                cached += len(powers)
            index = (trial + bank) % 15
            for carriers in ((index, index + 1), (index, 255), (255, index + 1), (255, 255)):
                for origin_tone in (0, 1):
                    antenna = rng.randrange(33, 46)
                    divisors = rng.randrange(32), rng.randrange(32)
                    thresholds = rng.randrange(2, 500), rng.randrange(2, 500)
                    gain = rng.randrange(1, 8)
                    scale = rng.randrange(64)
                    reference_floor = rng.choice((0, 800000, 10000)) if origin_tone else 0
                    expected = fsk_symbol_strength(
                        *(tones[row] if row != 255 else None for row in carriers), antenna,
                        origin_tone=origin_tone, divisors=divisors,
                        power_minima=tuple(2 * gain * threshold for threshold in thresholds),
                        lone_power_scale=scale, reference_floor=reference_floor,
                    )
                    actual = oracle.strength(carriers, bank, antenna, origin_tone, divisors,
                                             thresholds, gain, scale, reference_floor)
                    compare("FSK strength", actual, expected, (trial, bank, carriers, antenna,
                                                                origin_tone, divisors, reference_floor))
                    symbols += 1
    print(f"DFT power cache: {cached:,} complex samples matched")
    print(f"FSK strength: {symbols:,} selected-carrier cases matched")


def check_fsk_button(oracle: WindowsFskOracle, dispatcher: WindowsSignalOracle, tuning: bytes) -> None:
    first_half = (15, 14, 13, 12, 7, 6, 5, 4)
    second_half = (11, 10, 9, 8, 3, 2, 1, 0)
    pairs = tuple((zero, one) for zero, one in carrier_pairs(tuning, 4)
                  if zero is not None and one is not None)
    if len(pairs) != 8:
        raise ValueError("the reviewed project must provide both carriers in the digital window")
    gain = tuning[TUNING_FIELDS["fsk_power_gain"]]
    floor_scale = tuning[TUNING_FIELDS["single_carrier_floor_scale"]]
    rng = random.Random(0x0C83)
    for payload in range(64):
        word = encode_hamming16_11_odd(0x06, bits(payload, 6))
        native_windows = []
        recovered = []
        ordered_strengths = [0] * 16
        for half in (first_half, second_half):
            rows = [FskTone(20, (0,) * 9, (0,) * 9)] * 16
            for pair, index in zip(pairs, half):
                lower, higher = rng.randrange(85, 100), rng.randrange(120, 140)
                amplitudes = (lower, higher) if word[index] else (higher, lower)
                for row, amplitude in zip(pair, amplitudes):
                    rows[row] = FskTone(20, (amplitude,) * 9, (0,) * 9)
            native_bits, native_strengths = oracle.fsk_window((rows, rows), tuning)
            candidate_bits, candidate_strengths = [], []
            reference = None
            for symbol, (pair, index) in enumerate(zip(pairs, half)):
                zero, one = pair
                minima = 2 * gain, 2 * gain
                if symbol in (0, 4):
                    powers = rows[zero].power_at(4), rows[one].power_at(4)
                    reference = select_fsk_reference((powers, powers), ((30, 30),) * 2,
                                                     ((24, 24),) * 2, (minima, minima))
                if reference is None:
                    raise ValueError("the synthetic window did not produce a reference signal")
                strength = fsk_symbol_strength(rows[zero], rows[one], reference.antenna,
                                               origin_tone=reference.carrier, divisors=reference.divisors,
                                               power_minima=minima,
                                               lone_power_scale=floor_scale)
                candidate_strengths.append(strength)
                candidate_bits.append(int(strength > 0))
                ordered_strengths[index] = strength
            compare("FSK window", (native_bits, native_strengths),
                    (candidate_bits, candidate_strengths), (payload, half))
            native_windows.append((native_bits, native_strengths))
            recovered.append(candidate_bits)
        assembled = deinterleave_downlink_windows(*recovered)
        weak, upper_weak = count_weak_downlink_bits(assembled, ordered_strengths, 100, 100)
        validity = classify_downlink_word(assembled, ordered_strengths, 100, 100)
        compare("synthetic FSK button word", bytes(assembled), bytes(word), (payload,))
        compare("FSK button dispatch", dispatcher.downlink_pair(native_windows, 100, 100),
                (bytes(assembled), weak, upper_weak, validity), (payload,))
    print("FSK to button dispatch: all 64 synthetic payloads matched using the OLED carrier map")


@dataclass(frozen=True)
class PressureSignal:
    banks: tuple[list[FskTone], list[FskTone]]
    powers: list[int]
    amplitudes: list[int]
    thresholds: list[int]
    bits: list[int]
    strengths: list[int]


def check_fsk_pressure(oracle: WindowsFskOracle, tuning: bytes) -> list[PressureSignal]:
    """Check the six-symbol pressure window and return its verified signal blocks."""
    pairs = carrier_pairs(tuning, 5)
    if len(pairs) != 6 or any(zero is None or one is None for zero, one in pairs[:3]):
        raise ValueError("expected three paired carriers at the start of the six-symbol pressure window")
    if any(zero is not None or one is None for zero, one in pairs[3:]):
        raise ValueError("expected three single carriers at the end of the pressure window")
    gain = tuning[TUNING_FIELDS["fsk_power_gain"]]
    floor_scale = tuning[TUNING_FIELDS["single_carrier_floor_scale"]]
    rng = random.Random(0x0C83)
    signals = []
    for payload in range(64):
        pattern = list(bits(payload, 6))
        active_bank = payload % 2
        starts = 16 + payload % 5, 30 - payload % 7
        banks = ([FskTone(starts[0], (0,) * 9, (0,) * 9)] * 16,
                 [FskTone(starts[1], (0,) * 9, (0,) * 9)] * 16)
        for bank, rows in enumerate(banks):
            for (zero, one), bit in zip(pairs, pattern):
                if bank != active_bank:
                    bit ^= 1
                if zero is None:
                    amplitude = 90 if bit else 1
                    rows[one] = FskTone(starts[bank], (amplitude,) * 9, (0,) * 9)
                else:
                    lower, higher = rng.randrange(85, 95), rng.randrange(135, 145)
                    amplitudes = (lower, higher) if bit else (higher, lower)
                    for carrier, amplitude in zip((zero, one), amplitudes):
                        rows[carrier] = FskTone(starts[bank], (amplitude,) * 9, (0,) * 9)
        powers = [tone.power_at(4) // (1 if bank == active_bank else 8)
                  for bank, rows in enumerate(banks) for tone in rows]
        amplitudes = [rng.randrange(25, 36) for _ in range(32)]
        thresholds = [rng.randrange(1, 5) for _ in range(8)]
        peaks = (starts[0] + 4,) * 2, (starts[1] + 4,) * 2
        decoded = decode_pressure_fsk(banks, peaks, pairs, powers, amplitudes, thresholds,
                                      gain=gain, lone_power_scale=floor_scale)
        if decoded is None:
            raise ValueError("the synthetic pressure window did not produce a reference signal")
        decoded_bits, strengths = decoded
        compare("synthetic pressure pattern", decoded_bits, pattern, (payload,))
        signal = PressureSignal(banks, powers, amplitudes, thresholds, pattern, strengths)
        native = oracle.fsk_window(banks, tuning, pressure=signal)
        compare("pressure FSK window", native, decoded, (payload,))
        signals.append(signal)
    print("Pressure FSK: all 64 six-bit patterns matched")
    return signals


def check_correlation(oracle: WindowsFskOracle) -> None:
    rng = random.Random(0x0C83)
    for case in range(2048):
        limit = (8, 30, 500, 32768)[case % 4]
        tones = [FskTone(rng.randrange(20, 23), tuple(rng.randrange(-limit, limit) for _ in range(9)),
                         tuple(rng.randrange(-limit, limit) for _ in range(9))) for _ in range(2)]
        if case % 16 == 0:
            tones[case % 3 % 2] = FskTone(20, (0,) * 9, (0,) * 9)
        oracle.cache_powers((tones, tones))
        radius, origin = rng.randrange(5), rng.randrange(2)
        center = rng.randrange(-1, 9 - radius)
        antenna = tones[origin].first_antenna + center
        thresholds = rng.randrange(2, 500), rng.randrange(2, 500)
        scale, prefer_origin = rng.randrange(256), bool(rng.randrange(2))
        blocked = set(rng.sample(range(20, 32), rng.randrange(8)))
        wanted_coherent = wanted_normalised = 0
        if center >= 0:
            zero_power, one_power = (tone.power_at(center) for tone in tones)
            wanted_normalised = normalised_carrier_strength(zero_power, one_power, thresholds, scale)
            if zero_power >= 4 * thresholds[0] or one_power >= 4 * thresholds[1]:
                reference = origin if prefer_origin else int(one_power >= zero_power)
                wanted_coherent = coherent_carrier_strength(
                    *tones, center, thresholds=thresholds, radius=radius, reference_tone=reference,
                    blocked_antennas=blocked,
                )
        for mode, expected in ((False, wanted_coherent), (True, wanted_normalised)):
            actual = oracle.correlation(case % 2, antenna, origin, thresholds, radius,
                                        normalised=mode, scale=scale,
                                        prefer_origin=prefer_origin, blocked=blocked)
            compare("alternate carrier score", actual, expected, (case, mode, center, thresholds, scale))
    print("Alternate carrier scores: 2,048 coherent and 2,048 normalised cases matched")


def check_reference(oracle: WindowsFskOracle) -> None:
    rng = random.Random(0x0C83)

    def tones(minimum: int, limit: int):
        return tuple((rng.randrange(minimum, limit), rng.randrange(minimum, limit)) for _ in range(2))

    for case in range(2048):
        powers = tones(0, 5000 if case % 4 else 2**32)
        amplitudes, peaks, levels = tones(0, 65536), tones(20, 29), tones(2, 40)
        mode, gain, role = rng.randrange(4), rng.randrange(1, 50), rng.randrange(6)
        rows = ((1, 2), (3, 7), (255, 1), (1, 255))[case % 4]
        if case % 32 == 0:
            powers, amplitudes, levels = ((4000, 4000),) * 2, ((30, 30),) * 2, ((2, 2),) * 2
        floors = tuple((2 * gain * zero, 2 * gain * one) for zero, one in levels)
        selected = None if 255 in rows else select_fsk_reference(
            powers, amplitudes, peaks, floors, allowed_banks=(mode != 0, mode != 1),
        )
        expected = None if selected is None else (selected, rows[selected.carrier] + {0: 8, 2: 4}.get(role, 0))
        actual = oracle.reference(powers, amplitudes, peaks, levels, mode, gain, role, rows)
        compare("FSK reference", actual, expected, (case, mode, role, rows, powers, amplitudes))
    print("FSK reference selection: 2,048 cases matched")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dll", type=Path)
    args = parser.parse_args()
    try:
        oracle = WindowsFskOracle(args.dll)
        tuning = read_pen_tuning(args.dll)
        oracle.project_tuning(tuning)
        check_fsk(oracle)
        check_fsk_button(oracle, WindowsSignalOracle(args.dll), tuning)
        check_fsk_pressure(oracle, tuning)
        check_correlation(oracle)
        check_reference(oracle)
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
