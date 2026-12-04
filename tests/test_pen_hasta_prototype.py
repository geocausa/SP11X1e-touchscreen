#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Synthetic unit tests for the offline MPP 2.6 ("Hasta") pen receiver prototype.

NOTE: These tests exercise the documented offline mathematical pipeline with
synthetic inputs. They do not substitute for live physical Surface Pen testing.
"""

from __future__ import annotations

import math
from pathlib import Path
import struct
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import pen_hasta_prototype as hp  # noqa: E402


class PenHastaPrototypeTests(unittest.TestCase):
    def test_slot_allocator_window_types_and_dual_type10(self) -> None:
        alloc = hp.SlotAllocator()
        self.assertEqual(alloc.slot_for(6, 0x10), 0)
        self.assertEqual(alloc.slot_for(7, 0x11), 1)
        self.assertEqual(alloc.slot_for(9, 0x12), 2)
        self.assertEqual(alloc.slot_for(10, 0x20), 3)
        self.assertEqual(alloc.slot_for(10, 0x20), 3)
        self.assertEqual(alloc.slot_for(10, 0x21), 4)
        self.assertEqual(alloc.slot_for(11, 0x30), 5)
        self.assertEqual(alloc.slot_for(8, 0x40), 6)
        self.assertEqual(alloc.slot_for(5, 0x00), 7)  # invalid
        # WindowType 6 resets dual-slot type-10 latch for next cycle
        self.assertEqual(alloc.slot_for(6, 0x50), 0)
        self.assertEqual(alloc.slot_for(10, 0x99), 3)
        self.assertEqual(alloc.slot_for(10, 0x9A), 4)

    def test_ccp_magnitude_section_full_and_half_res(self) -> None:
        # Full resolution: (46 + 68 + 2) * 4 = 464 bytes
        short_vals = [100 + i for i in range(46)]
        long_vals = [500 + i for i in range(68)]
        payload = struct.pack("<IBBBB", 0x11223344, 0x05, 0, 0, 0) + struct.pack(
            f"<46I68I", *short_vals, *long_vals
        )
        sec = struct.pack("<BBH", 0x5B, 0x01, len(payload)) + payload
        parsed = hp.parse_ccp_magnitude_section(sec)
        self.assertEqual(parsed.mode_flags, 0x05)
        self.assertEqual(parsed.short_axis, short_vals)
        self.assertEqual(parsed.long_axis, long_vals)

        # Half resolution: (23 + 34 + 2) * 4 = 236 bytes
        half_payload = struct.pack("<IBBBB", 0, 0x02, 0, 0, 0) + struct.pack(
            "<23I34I", *range(23), *range(34)
        )
        half_sec = struct.pack("<BBH", 0x5B, 0x01, len(half_payload)) + half_payload
        parsed_half = hp.parse_ccp_magnitude_section(half_sec)
        self.assertEqual(len(parsed_half.short_axis), 23)
        self.assertEqual(len(parsed_half.long_axis), 34)

        with self.assertRaises(ValueError):
            hp.parse_ccp_magnitude_section(struct.pack("<BBH", 0x5B, 0, 100) + bytes(100))

    def test_antenna_centroid_estimators(self) -> None:
        # Symmetric 3-pt peak -> exact integer peak
        self.assertAlmostEqual(
            hp.centroid_3pt_power([10, 100, 10], peak_idx=1, peak_ant=20, exponent_p=2.0),
            20.0,
            places=6,
        )
        # Asymmetric right-shifted 3-pt peak -> shifted right of peak_ant
        pos = hp.centroid_3pt_power([10, 100, 55], peak_idx=1, peak_ant=20, exponent_p=2.0)
        # w_L=0, w_C=90, w_R=45 -> 20 + 45/135 = 20.333333
        self.assertAlmostEqual(pos, 20.0 + 1.0 / 3.0, places=6)

        # Flat noise -> invalid (-1.0)
        self.assertEqual(hp.centroid_3pt_power([50, 50, 50], 1, 10), -1.0)

        # 5-pt ring squared-amplitude centroid
        ring_amps = [0.0, 0.0, 1.0, 2.0, 4.0, 2.0, 1.0, 0.0, 0.0]
        self.assertAlmostEqual(hp.centroid_5pt_ring_sq(ring_amps, 4, 15), 15.0, places=6)

        # 5-pt hover sqrt(P) centroid
        hover_p = [100, 400, 900, 400, 100]  # sqrt: [10, 20, 30, 20, 10]
        self.assertAlmostEqual(hp.centroid_5pt_sqrt_hover(hover_p, 2, 30), 30.0, places=6)

    def test_standard_tip_position(self) -> None:
        position = hp.standard_tip_position([0, 0, 0, 10, 100, 55, 0, 0, 0], 16, 20, 2.0, 101.0)
        self.assertIsNotNone(position)
        centroid, units = position
        self.assertAlmostEqual(centroid, 20.0 + 1.0 / 3.0)
        self.assertEqual(units, 2054)
        self.assertEqual(hp.standard_tip_position([0, 0, 4, 16, 1, 0, 0, 0, 0], 31, 34, 1.0, 200.0),
                         (33.75, 6750))
        self.assertIsNone(hp.standard_tip_position([3] * 9, 16, 20, 2.0, 101.0))
        self.assertIsNone(hp.standard_tip_position([0] * 8 + [30], 16, 24, 2.0, 101.0))
        self.assertEqual(hp.standard_tip_position([0, 0, 0, 10, 100, 10, 0, 0, 0], -3, 1, 2.0, 100.0),
                         (1.0, 100))

    def test_position_baseline_removes_linear_drift_and_edge_reference(self) -> None:
        real = (1, 2, 3, 4, 15, 6, 7, 8, 9)
        imaginary = tuple(range(-4, 5))
        powers = tuple(r * r + i * i for r, i in zip(real, imaginary))
        row = hp.PositionBaseline(real, imaginary, powers, powers)
        interior = hp.adjust_position_baseline(row, 16, 4, 16, (0, 45))
        self.assertEqual(interior.real, (0, 0, 0, 0, 10, 0, 0, 0, 0))
        self.assertEqual(interior.imaginary, (0,) * 9)
        self.assertEqual(interior.powers, (0, 0, 0, 0, 100, 0, 0, 0, 0))
        self.assertEqual(interior.measured_powers, interior.powers)

        row = hp.PositionBaseline(tuple(range(1, 10)), (0,) * 9, tuple(v * v for v in range(1, 10)),
                                  (0, 0, 9, 16, 25, 36, 49, 64, 81))
        edge = hp.adjust_position_baseline(row, 2, 4, 2, (0, 45))
        self.assertEqual(edge.powers, (0, 4, 25, 16, 9, 4, 1, 0, 0))
        self.assertEqual(edge.measured_powers, (0, 0, 25, 16, 9, 4, 1, 0, 0))
        boundary_row = hp.PositionBaseline(row.real, row.imaginary, row.powers, (0, 0, 0, 0, 25, 36, 49, 64, 81))
        boundary = hp.adjust_position_baseline(boundary_row, 0, 4, 0, (0, 45))
        self.assertEqual(boundary.powers, (0, 0, 0, 0, 9, 4, 1, 0, 1))
        self.assertEqual(boundary.measured_powers, boundary.powers)

    def test_ring_position_chooses_first_maximum_and_switches_edge_inputs(self) -> None:
        corrected = (0.0, 1.0, 2.0, 4.0, 5.0, 4.0, 2.0, 1.0, 0.0)
        measured = (0.0, 0.0, 0.0, 2.0, 5.0, 4.0, 2.0, 1.0, 0.0)
        powers = (0, 1, 4, 16, 25, 16, 4, 1, 0)
        self.assertEqual(hp.estimate_ring_position(powers, corrected, measured, 22, (0, 45),
                                                   allow_edge_fit=True),
                         hp.RingPosition(4, 22, 22.0, False))
        self.assertEqual(hp.estimate_ring_position(powers, corrected, measured, 0, (0, 45),
                                                   allow_edge_fit=False),
                         hp.RingPosition(4, 0, -1.0, False))
        edge = hp.estimate_ring_position(powers, corrected, measured, 0, (0, 45), allow_edge_fit=True)
        self.assertTrue(edge.measured_fit)
        self.assertAlmostEqual(edge.centroid, 20.0 / 49.0)
        self.assertEqual(hp.estimate_ring_position([1] * 9, corrected, measured, 22, (0, 45),
                                                   allow_edge_fit=True),
                         hp.RingPosition(1, 19, -1.0, False))

    def test_prepared_pen_sample_flags_and_release(self) -> None:
        previous = hp.PreparedPenSample((500, 600), 120, (300, 400), 15, hp.PEN_IN_RANGE, 7)
        sample = dict(coordinates=(-30, 40), pressure=150, polar_tilt=(500, 600), scan_time=16,
                      button=3, eraser_switch=1, status=9)
        hover = hp.prepare_pen_sample(hp.PenReceiverSample(**sample, sample_kind=4, contact_state=0), previous)
        self.assertEqual(hover, hp.PreparedPenSample((0, 40), 0, (0, 0), 16, hp.PEN_IN_RANGE | hp.PEN_INVERT, 9))
        contact = hp.prepare_pen_sample(hp.PenReceiverSample(**sample, sample_kind=4, contact_state=1), previous)
        self.assertEqual(contact, hp.PreparedPenSample((0, 40), 150, (500, 600), 16,
                                                        hp.PEN_IN_RANGE | hp.PEN_ERASER | hp.PEN_INVERT, 9))
        released = hp.prepare_pen_sample(hp.PenReceiverSample(**sample, sample_kind=0, contact_state=1), previous)
        self.assertEqual(released, hp.PreparedPenSample((500, 600), 0, (0, 0), 15, 0, 7))

    def test_standard_tilt_uses_ring_or_tip_margin_and_rejects_large_center_shifts(self) -> None:
        center = hp.RingPosition(4, 4, 4.0, False)
        powers = (0, 1, 4, 16, 25, 16, 4, 1, 0)
        bounds = ((0, 45), (0, 45))
        pitch = (4.0, 4.0)
        self.assertEqual(hp.standard_tilt_from_ring((4.0, 4.0), (center, center), (powers, powers), bounds,
                                                   (4.0, 4.0), pitch, 0), (0xFFFF, 0xFFFF))
        self.assertEqual(hp.standard_tilt_from_ring((5.0, 5.0), (center, center), (powers, powers), bounds,
                                                   (4.0, 4.0), pitch, 0),
                         hp.calculate_standard_polar_tilt_azimuth(-1.0, -1.0, 0, *pitch))
        distant = hp.RingPosition(7, 20, 20.0, False)
        self.assertEqual(hp.standard_tilt_from_ring((20.0, 20.0), (distant, center), (powers, powers), bounds,
                                                   (2.0, 2.0), pitch, 0), (0xFFFF, 0xFFFF))

    def test_position_evidence_hold_and_mode(self) -> None:
        tracking = hp.PositionTracking()
        good = hp.PositionEvidence(primary_present=True)
        missing = hp.PositionEvidence()
        banks = tracking.update((good, missing), 1)
        self.assertEqual(tracking.hold, (20, 0))
        self.assertEqual(hp.select_position_mode(1, True, True, False, banks), (1, 1, 1))
        self.assertEqual(hp.select_position_mode(1, True, True, True, banks), (1, 2, 2))
        tracking.update((missing, missing), 0)
        self.assertEqual(tracking.hold, (20, 0))
        for _ in range(20):
            banks = tracking.update((missing, missing), 2)
            self.assertTrue(banks[0].valid_primary and banks[0].secondary_present)
            self.assertEqual(banks[1], missing)
        banks = tracking.update((missing, missing), 2)
        self.assertEqual(banks, (missing, missing))
        self.assertEqual(hp.select_position_mode(1, True, True, False, banks), (1, 2, 2))
        self.assertEqual(hp.select_position_mode(1, False, True, False, banks), (1, 5, 5))
        self.assertEqual(hp.select_position_mode(5, True, False, False, banks), (0, 4, 4))

    def test_position_edge_modes_use_stronger_bank_and_strict_thresholds(self) -> None:
        self.assertEqual(hp.select_position_edge_mode((0, 41), 1, 40, 20), 0)
        self.assertEqual(hp.select_position_edge_mode((40, 0), 2, 40, 20), 1)
        self.assertEqual(hp.select_position_edge_mode((20, 20), 1, 40, 20), 2)
        self.assertEqual(hp.select_position_edge_mode((0, 11), 0, 42, 23), 0)
        self.assertEqual(hp.select_position_edge_mode((5, 0), 0, 42, 23), 2)

    def test_polar_tilt_azimuth_and_cartesian_hid_projection(self) -> None:
        # 30-degree tilt along +X for default model (L = 1/0.13919821 = 7.184 mm)
        # sin(30 deg) = 0.5 -> dist = 3.592 mm -> dx_ant = 3.592 / pitch_x
        dx_ant = (0.5 / hp.PEN_MODEL_GEOMETRY[0][0]) / hp.SP11_PITCH_X_MM
        tilt_cd, az_cd = hp.calculate_polar_tilt_azimuth(dx_ant, 0.0, model_id=0)
        self.assertAlmostEqual(tilt_cd, 3000, delta=2)
        self.assertEqual(az_cd, 0)

        # Saturation above L_tip_ring clamps at 80.0 deg (8000 centidegrees)
        sat_tilt, _ = hp.calculate_polar_tilt_azimuth(5.0, 5.0, model_id=0)
        self.assertEqual(sat_tilt, 8000)

        # Polar -> Cartesian HID tilt round-trip at 45 deg azimuth, 30 deg tilt
        xt, yt = hp.polar_to_cartesian_tilt_centideg(3000, 4500, swap_xy=False)
        self.assertEqual(abs(xt), abs(yt))
        self.assertGreater(abs(xt), 2000)
        self.assertLess(abs(xt), 2400)

        # Invalid sentinel 0xFFFF -> (0, 0)
        self.assertEqual(hp.polar_to_cartesian_tilt_centideg(0xFFFF, 1000), (0, 0))

        # Monotonic ScanTime guard
        self.assertEqual(hp.enforce_monotonic_scantime(100, 105), 106)
        self.assertEqual(hp.enforce_monotonic_scantime(100, 500), 100)  # wrap/jump >= 150

    def test_pressure_coarse_frequency_and_hybrid_10bit_unwrap(self) -> None:
        # Light touch near bin 5/4 (~23.5 kHz -> low coarse index)
        light_bins = [0, 0, 0, 100, 9000, 10000]
        p_light = hp.calculate_coarse_pressure_index(light_bins)
        # Heavy touch near bin 3/2 (higher effective frequency -> higher index)
        heavy_bins = [0, 2000, 12000, 15000, 100, 0]
        p_heavy = hp.calculate_coarse_pressure_index(heavy_bins)
        self.assertGreaterEqual(p_light, 1)
        self.assertLessEqual(p_heavy, 256)
        self.assertGreater(p_heavy, p_light)

        # Hybrid 10-bit saturation: coarse=256, all 6 bits = 1 -> 1024
        self.assertEqual(
            hp.combine_hybrid_pressure_10bit(256, [1, 1, 1, 1, 1, 1]), 1024
        )
        # Hybrid phase-unwrap across 16-step bucket boundary:
        # coarse = 33 (0x21), fine4 = 0xF (15) -> nearest 16-step match is 31 (0x1F)
        # p10 = (31 << 2) | 0b10 = 126
        self.assertEqual(
            hp.combine_hybrid_pressure_10bit(33, [1, 1, 1, 1, 1, 0]), (31 << 2) | 2
        )
        # 6-bit digital-only mode
        self.assertEqual(
            hp.combine_hybrid_pressure_10bit(10, [1, 0, 1, 0, 1, 0], digital_only_6bit=True),
            0b1010100000,
        )
        # User pressure curves
        self.assertEqual(hp.apply_pressure_curve(500.0, 0), 500.0)
        self.assertEqual(hp.apply_pressure_curve(100.0, 1, a=4, b=10), 410.0)
        self.assertEqual(hp.apply_pressure_curve(100.0, 2, a=1, b=0, c=0, d=0), 1023.0)

    def test_pressure_reuses_the_bank_cache_when_a_window_loses_bins(self) -> None:
        self.assertEqual(hp.calculate_coarse_pressure_index([0] * 6), 0)
        self.assertEqual(hp.calculate_coarse_pressure_index([0, 150, 0, 240, 0, 0],
                                                            previous_index=123), 123)
        self.assertEqual(hp.calculate_coarse_pressure_index([9] * 6, valid_mask=0b000100,
                                                            previous_index=45), 45)
        self.assertEqual(hp.select_pressure_bins([2, 8, 2, 0, 0, 0]), (1, 0))

    def test_pressure_refinement_requires_the_banks_to_agree(self) -> None:
        bank0 = hp.PressureBank(74, 2)
        bank1 = hp.PressureBank(219, 2)
        self.assertEqual(hp.select_pressure_refinement(bank0, bank1), (74, 2))
        self.assertEqual(hp.select_pressure_refinement(bank0, hp.PressureBank(120, 3)), (74, None))
        self.assertEqual(hp.select_pressure_refinement(bank0, hp.PressureBank(120, 4)), (0, None))
        self.assertEqual(hp.select_pressure_refinement(bank0, None), (74, None))
        self.assertEqual(hp.select_pressure_refinement(None, bank1), (219, None))
        self.assertEqual(hp.select_pressure_refinement(None, None), (0, None))
        self.assertEqual(hp.select_pressure_refinement(hp.PressureBank(0, 2), bank1), (0, None))

    def test_digital_only_pressure_dispatch_uses_bin_six(self) -> None:
        bank0 = hp.PressureBank(0, 0)
        bank1 = hp.PressureBank(219, 5)
        self.assertEqual(hp.select_pressure_refinement(bank0, bank1, digital_only=True), (0, 6))
        self.assertEqual(hp.select_pressure_refinement(bank0, None, digital_only=True), (0, None))
        self.assertEqual(hp.select_pressure_refinement(None, bank1, digital_only=True), (0, None))

    def test_frequency_rounds_like_the_windows_arm64_routine(self) -> None:
        powers = [1719956368, 3361096348, 1911287632, 1401883489, 1790695720, 2808115266]
        self.assertEqual(hp.calculate_coarse_pressure_index(powers), 184)

    def test_hybrid_pressure_stops_at_first_low_confidence_bit(self) -> None:
        self.assertEqual(hp.combine_hybrid_pressure_10bit(0, [0] * 6,
                         [True, False, False, False, False, False]), 16)

    def test_digital_only_pressure_reports_zero_when_no_window_arrives(self) -> None:
        self.assertEqual(hp.combine_hybrid_pressure_10bit(
            0, [1] * 6, [False] * 6, digital_only_6bit=True, digital_window_present=False,
        ), 0)
        self.assertEqual(hp.combine_hybrid_pressure_10bit(
            0, [1] * 6, [False] * 6, digital_only_6bit=True,
        ), 0xFFFF)

    def test_hybrid_pressure_preserves_values_above_1023_before_scaling(self) -> None:
        self.assertEqual(hp.combine_hybrid_pressure_10bit(255, [0, 1, 1, 0, 1, 1]), 1051)
        self.assertEqual(hp.combine_hybrid_pressure_10bit(256, [1] * 6, [False] * 6), 1027)

    def test_pressure_scaling_keeps_invalid_and_clips_internal_full_scale(self) -> None:
        self.assertEqual(hp.scale_pressure_internal(0xFFFF), 0xFFFF)
        self.assertEqual(hp.scale_pressure_internal(1051), 4096)
        self.assertEqual(hp.scale_pressure_internal(512), 2048)
        polynomial = ((10.0, 0.0, 0.0, 0.0, 0.0), (40.0, 0.0, 0.0, 0.0, 0.0))
        curve = (1, 2, 1, 0, 1)
        self.assertEqual(hp.scale_pressure_internal(511, curve, factory_curve=polynomial), 84)
        self.assertEqual(hp.scale_pressure_internal(512, curve, factory_curve=polynomial), 324)
        with self.assertRaisesRegex(ValueError, "factory polynomials"):
            hp.scale_pressure_internal(512, curve)

    def test_digital_deinterleave_hamming_crc4_and_messages(self) -> None:
        # Encode a barrel button message (msg_type=0x06, payload=[1, 0, 0, 0, 0, 0])
        word = hp.encode_hamming16_11_odd(0x06, [1, 0, 0, 0, 0, 0])
        self.assertTrue(hp.verify_hamming16_11_odd(word))

        # Verify de-interleaving matches inverse of WindowType 6 & 7 layout
        win6 = [word[15], word[14], word[13], word[12], word[7], word[6], word[5], word[4]]
        win7 = [word[11], word[10], word[9], word[8], word[3], word[2], word[1], word[0]]
        self.assertEqual(hp.deinterleave_downlink_windows(win6, win7), word)

        mtype, payload = hp.parse_digital_word(word)
        self.assertEqual(mtype, 0x06)
        btns = hp.decode_buttons_payload(payload)
        self.assertTrue(btns["barrel"])
        self.assertFalse(btns["eraser"])

        # Windows accepts bad overall parity, while strict verification rejects it.
        for flip_pos in range(16):
            corrupted = list(word)
            corrupted[flip_pos] ^= 1
            self.assertFalse(
                hp.verify_hamming16_11_odd(corrupted),
                f"bit flip at {flip_pos} was not detected",
            )
            self.assertEqual(
                hp.verify_hamming16_11_odd(corrupted, require_overall=False),
                flip_pos == 0,
            )

        # Battery status (msg_type=0x02, sub=1, lvl=0 -> mapped to 5)
        self.assertEqual(hp.decode_status_battery([0, 0, 1, 0, 0, 0]), 5)
        self.assertEqual(hp.decode_status_battery([0, 0, 1, 1, 1, 0]), 6)
        self.assertIsNone(hp.decode_status_battery([0, 1, 0, 1, 1, 1]))

        # Local ID (msg_type=0x05 -> bit2=1, payload=[1,0,...] -> 0b110 = 6)
        self.assertEqual(hp.decode_local_id(0x05, [1, 0, 0, 0, 0, 0]), 6)

        # The marker is separate from the six CRC and ID payloads.
        pen_id = 0x1234ABCD
        id_bits = [(pen_id >> (31 - i)) & 1 for i in range(32)]
        crc = hp.compute_crc4_itut(id_bits)
        bits_36 = crc + id_bits
        self.assertTrue(hp.check_crc4_itut(bits_36))

        asm = hp.PenIdAssembler()
        self.assertIsNone(asm.feed(0x17, [1] * 6, cycle=99))
        for idx in range(6):
            chunk = bits_36[idx * 6 : (idx + 1) * 6]
            w = hp.encode_hamming16_11_odd(0x16, chunk)
            self.assertTrue(hp.verify_hamming16_11_odd(w))
            parsed_mt, parsed_chunk = hp.parse_digital_word(w)
            result = asm.feed(parsed_mt, parsed_chunk, cycle=100 + idx)
            self.assertEqual(result, pen_id if idx == 5 else None)

        # Corrupted CRC-4 must be rejected
        bad_36 = list(bits_36)
        bad_36[0] ^= 1
        self.assertFalse(hp.check_crc4_itut(bad_36))

    def test_pen_id_wraps_at_marker_and_tracks_button_cycle(self) -> None:
        pen_id = 0x1234ABCD
        payload = [(pen_id >> shift) & 1 for shift in range(31, -1, -1)]
        bits = hp.compute_crc4_itut(payload) + payload
        chunks = [bits[index:index + 6] for index in range(0, 36, 6)]
        assembler = hp.PenIdAssembler()
        events = [(0x16, chunks[4]), (0x16, chunks[5]), (0x17, [1] * 6),
                  (0x16, chunks[0]), (0x06, [0] * 6)]
        events += [(0x16, chunk) for chunk in chunks[1:4]]
        for index, (kind, chunk) in enumerate(events):
            cycle = (0xFFFFFFFC + index) & 0xFFFFFFFF
            self.assertEqual(assembler.feed(kind, chunk, cycle),
                             pen_id if index == len(events) - 1 else None)

    def test_downlink_confidence_can_preserve_the_upper_half(self) -> None:
        word = hp.encode_hamming16_11_odd(0x06, [1, 0, 0, 0, 0, 0])
        strengths = [-9 if bit else 11 for bit in word]
        self.assertEqual(hp.classify_downlink_word(word, strengths, 81, 121), "full")
        strengths[:4] = [0] * 4
        self.assertEqual(hp.count_weak_downlink_bits(word, strengths, 81, 121), (4, 0))
        self.assertEqual(hp.classify_downlink_word(word, strengths, 81, 121), "upper")
        strengths[8] = 0
        self.assertEqual(hp.classify_downlink_word(word, strengths, 81, 121), "invalid")

    def test_fsk_strength_uses_the_selected_row_origin_and_strict_lone_tone_floor(self) -> None:
        zero_tone = hp.FskTone(40, [3, 4] + [0] * 7, [0] * 9)
        one_tone = hp.FskTone(41, [9, 10] + [0] * 7, [0] * 9)
        settings = dict(divisors=(1, 2), power_minima=(0, 0), lone_power_scale=9)
        self.assertEqual(hp.fsk_symbol_strength(zero_tone, one_tone, 41, origin_tone=0, **settings), 34)
        self.assertEqual(hp.fsk_symbol_strength(zero_tone, one_tone, 41, origin_tone=1, **settings), 31)
        self.assertEqual(hp.fsk_symbol_strength(zero_tone, None, 40, origin_tone=1, **settings), 48879)
        self.assertEqual(hp.fsk_symbol_strength(zero_tone, None, 41, origin_tone=1, **settings), -48879)
        self.assertEqual(hp.fsk_symbol_strength(zero_tone, one_tone, 39, origin_tone=0, **settings), 0)

    def test_coherent_strength_uses_only_unblocked_samples_in_the_row(self) -> None:
        zero_tone = hp.FskTone(20, [4] * 9, [0] * 9)
        one_tone = hp.FskTone(20, [8] * 9, [0] * 9)
        settings = dict(thresholds=(2, 2), radius=1, reference_tone=1)
        self.assertEqual(hp.coherent_carrier_strength(zero_tone, one_tone, 2, **settings), 33)
        self.assertEqual(hp.coherent_carrier_strength(zero_tone, one_tone, 2, blocked_antennas={22},
                                                      **settings), 21)
        self.assertIsNone(hp.coherent_carrier_strength(zero_tone, one_tone, 8, **settings))

    def test_normalised_strength_scales_by_the_opposing_carrier(self) -> None:
        self.assertEqual(hp.normalised_carrier_strength(100, 300, (5, 5), 10), 10)
        self.assertEqual(hp.normalised_carrier_strength(300, 100, (5, 5), 10), -10)
        self.assertEqual(hp.normalised_carrier_strength(0, 300, (5, 5), 10), 2**31 - 1)
        self.assertEqual(hp.normalised_carrier_strength(0, 0, (5, 5), 10), 0)

    def test_fsk_reference_requires_a_strict_power_floor_and_keeps_the_first_tie(self) -> None:
        powers = ((200, 500), (500, 500))
        amplitudes = ((30, 30), (30, 30))
        peaks = ((10, 11), (20, 21))
        floors = ((200, 100), (100, 100))
        self.assertEqual(hp.select_fsk_reference(powers, amplitudes, peaks, floors),
                         hp.FskReference(0, 1, 11, (200, 200)))
        self.assertEqual(hp.select_fsk_reference(powers, amplitudes, peaks, floors,
                                                 allowed_banks=(False, True)),
                         hp.FskReference(1, 0, 20, (200, 200)))
        self.assertIsNone(hp.select_fsk_reference(powers, amplitudes, peaks, powers))

    def test_output_pen_report_handles_rounding_orientation_and_scan_reset(self) -> None:
        self.assertEqual(hp.polar_to_cartesian_tilt_centideg(6484, 16050), (-3539, -6351))
        settings = dict(orientation=(True, False, True), axis_maxima=(9600, 7200))
        flags_set = hp.prepare_pen_report((250, 400), 4096, (0, 0), 1, 130, 135, **settings)
        self.assertEqual(flags_set, hp.PenReport(1, 400, 9350, 4095, 0, 0, 136))
        self.assertEqual(flags_set.next_scan_time, 136)
        flags_clear = hp.prepare_pen_report((250, 400), 0, (0xFFFF, 0), 0, 65535, 65535, **settings)
        self.assertEqual(flags_clear, hp.PenReport(0, 250, 400, 0, 0, 0, 0))
        self.assertEqual(flags_clear.next_scan_time, 0)

    def test_standard_ring_path_preserves_the_windows_azimuth_boundary(self) -> None:
        tilt, azimuth = hp.calculate_standard_polar_tilt_azimuth(1.0, 0.0)
        self.assertGreater(tilt, 0)
        self.assertEqual(azimuth, 36000)
        self.assertEqual(hp.calculate_standard_polar_tilt_azimuth(1.0, 0.0, flip_x=True),
                         (tilt, 18000))

    def test_dft_peak_preserves_first_tie_and_uses_signed_components(self) -> None:
        self.assertEqual(hp.find_dft_peak([-30, 3, 4], [40, -4, 3], 1, 3), (1, 25))
        self.assertEqual(hp.find_dft_peak([-32768], [-32768], 0, 1), (0, 2**31))
        self.assertEqual(hp.find_dft_peak([0, 0], [0, 0], 1, 2), (1, 0))
        with self.assertRaises(ValueError):
            hp.find_dft_peak([0], [0], 0, 2)

    def test_pen_azimuth_sector_radial_palm_rejection(self) -> None:
        # Pen at (100, 100) mm tilted toward azimuth=0 deg (trailing palm at +X, 0 deg)
        # Palm at (150, 110) mm (~11 deg, dist ~51 mm) -> rejected
        self.assertTrue(
            hp.is_touch_in_pen_palm_sector(
                100.0, 100.0, 150.0, 110.0, tilt_centideg=3000, azimuth_centideg=0
            )
        )
        # Wraparound across 350 deg / 0 deg: palm at (150, 90) mm (~349 deg) -> rejected
        self.assertTrue(
            hp.is_touch_in_pen_palm_sector(
                100.0, 100.0, 150.0, 90.0, tilt_centideg=3000, azimuth_centideg=0
            )
        )
        # Intentional opposite-hand finger at (40, 100) mm (180 deg) -> NOT rejected
        self.assertFalse(
            hp.is_touch_in_pen_palm_sector(
                100.0, 100.0, 40.0, 100.0, tilt_centideg=3000, azimuth_centideg=0
            )
        )
        # Far outside radial limit (200 mm away) -> NOT rejected
        self.assertFalse(
            hp.is_touch_in_pen_palm_sector(
                100.0, 100.0, 260.0, 100.0, tilt_centideg=3000, azimuth_centideg=0
            )
        )


if __name__ == "__main__":
    unittest.main()
