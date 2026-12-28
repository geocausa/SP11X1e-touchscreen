# SPDX-License-Identifier: GPL-2.0
"""Synthetic parser safety cases; these are not pen receiver acceptance."""
import json
from pathlib import Path
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from tools.inspect_pen_ccp import (
    HEAT_REPORT_IDS, PositionReplayTuning, PressureFskTuning, inspect_report, parse_vendor, replay_windows,
)
from tools.read_pen_tuning import (
    carrier_pairs, position_panel_geometry, position_report_geometry, standard_position_exponents,
)


def record(kind, data=b"", flags=0):
    return struct.pack("<BBH", kind, flags, len(data)) + data


def report(vendor, rid=0x12):
    section = struct.pack("<IHB", len(vendor) + 7, 0xFF00, 0) + vendor
    return bytes([rid]) + struct.pack("<HIHB", 42, len(section) + 7, 0, 0) + section


def dft_record(window_type, window_id):
    header = struct.pack("<IBBHBBxx", 17, 1, window_id, 0x1234, 8, window_type)
    row = struct.pack("<II18h4b", 20000, 123, *range(-9, 9), -2, 7, 2, 0)
    return record(0x5C, header + row + row)


def lift_record(reason):
    return record(0x63, bytes((reason, 0, 0, 0)))


def spb_body(vendor):
    raw = report(vendor)
    return b"\x01" + struct.pack("<H", len(raw) - 1) + raw


class PenCcpTests(unittest.TestCase):
    def test_position_exponents_keep_model_mode_and_bank_order(self):
        config = bytearray(1250)
        for model in range(4):
            struct.pack_into("<4f", config, 284 + model * 300, model + 1, model + 2, model + 3, model + 4)
        self.assertEqual(standard_position_exponents(config, 0), ((1, 2), (3, 4)))
        self.assertEqual(standard_position_exponents(config, 3), ((4, 5), (6, 7)))
        with self.assertRaisesRegex(ValueError, "model tuning"):
            standard_position_exponents(config, 4)

    def test_single_panel_geometry_keeps_axes_and_trim_separate(self):
        config = bytearray(0x77A)
        config[0x38] = 1
        struct.pack_into("<H", config, 60, 9)
        struct.pack_into("<2I", config, 84, 640, 100)
        struct.pack_into("<H", config, 0xDA, 8)
        struct.pack_into("<I", config, 0x100, 1)
        config[0x109] = 4
        config[0x779] = 1
        geometry = position_panel_geometry(config)
        self.assertEqual(geometry.antenna_counts, (5, 9))
        self.assertEqual(geometry.logical_extents, (100, 640))
        self.assertEqual(geometry.edge_trim, (8, 0))
        self.assertEqual(geometry.scales(), (23.0, 80.0))
        struct.pack_into("<I", config, 0x100, 2)
        with self.assertRaisesRegex(ValueError, "single-panel"):
            position_panel_geometry(config)

    def test_pen_report_geometry_uses_the_selected_panel_and_global_tilt_order(self):
        config = bytearray(0x77A)
        config[0x38] = 2
        struct.pack_into("<I", config, 0x100, 1)
        panel = 52
        struct.pack_into("<2I", config, panel + 104, 499, 799)
        config[panel + 70:panel + 73] = bytes((1, 2, 1))
        geometry = position_report_geometry(config)
        self.assertEqual(geometry.axis_maxima, (799, 499))
        self.assertEqual(geometry.orientation, (False, True, True))
        self.assertFalse(geometry.swap_tilt_axes)
        config[72] = 1
        self.assertTrue(position_report_geometry(config).swap_tilt_axes)

    def test_tuning_keeps_role_row_order_and_missing_carrier(self):
        tuning = bytearray(298)
        tuning[8:10] = bytes((15, 2))
        tuning[20:22] = bytes((0, 255))
        self.assertEqual(carrier_pairs(tuning, 4)[:2], ((15, 2), (0, None)))
        self.assertEqual(carrier_pairs(tuning, 3), ())
        tuning[20] = 16
        with self.assertRaisesRegex(ValueError, "outside the DFT bank"):
            carrier_pairs(tuning, 4)
        with self.assertRaisesRegex(ValueError, "truncated carrier table"):
            carrier_pairs(tuning[:32], 4)

    def test_general_and_detection_offsets_are_payload_relative(self):
        general = struct.pack("<IIHBB", 1234, 5678, 6, 9, 10) + bytes(52)
        detection = struct.pack("<4xBBB5xBBBB", 9, 80, 11, 2, 3, 6, 0)
        records = parse_vendor(record(0x57, general) + record(0x62, detection))
        self.assertEqual(records[0].fields, dict(frame=1234, timestamp=5678, cycle=6, lf_gain=9, hf_gain=10))
        self.assertEqual(records[1].fields, dict(chip=2, window=3, window_type=6,
                                                 payload_prefix=tuple(detection[:12])))

    def test_replay_preserves_detection_without_dft(self):
        first = record(0x62, bytes(range(12)) + bytes((2, 3, 7, 0)))
        second = record(0x62, bytes(range(1, 13)) + bytes((1, 3, 7, 0)))
        event, = replay_windows([(1, "rx", spb_body(first + second))])
        self.assertEqual(event["windows"], [])
        self.assertEqual(event["detections"], [
            dict(section_offset=10, record_offset=0, chip=2, window=3, window_type=7,
                 payload_prefix=tuple(range(12))),
            dict(section_offset=10, record_offset=len(first), chip=1, window=3, window_type=7,
                 payload_prefix=tuple(range(1, 13))),
        ])

    def test_unknown_records_preserve_flags_and_size(self):
        records = parse_vendor(record(0x95, b"abc", flags=19) + lift_record(7))
        self.assertEqual((records[0].name, records[0].flags, records[0].size), ("unknown", 19, 3))
        self.assertEqual(records[1].offset, 7)
        self.assertEqual(records[1].fields, {"reason": 7, "lift": False})

    def test_all_heat_report_ids_and_seven_byte_sections(self):
        for rid in HEAT_REPORT_IDS:
            result = inspect_report(report(b"", rid))
            self.assertEqual(result["sections"][0]["records"], [])
            self.assertEqual(result["scan_time"], 42)
            self.assertFalse(result["pen_receiver_implemented"])

    def test_padding_and_zero_terminator(self):
        self.assertEqual(parse_vendor(b"\xff"), [])
        self.assertEqual(parse_vendor(b"\x00\x00\x00\x00garbage"), [])
        self.assertEqual(len(parse_vendor(record(0x5B, b"abcd") + b"\xff")), 1)

    def test_rejects_truncated_header_or_payload(self):
        for data in (b"\x57", b"\x57\x00\x40", b"\x57\x00\x40\x00" + bytes(63)):
            with self.assertRaises(ValueError):
                parse_vendor(data)

    def test_rejects_unsupported_known_lengths(self):
        for kind, payload in ((0x57, bytes(63)), (0x62, bytes(15)), (0x63, b""), (0x63, b"\x01")):
            with self.assertRaises(ValueError):
                parse_vendor(record(kind, payload))

    def test_record_count_bound(self):
        item = record(0x5B)
        self.assertEqual(len(parse_vendor(item * 100 + b"\xff")), 100)
        with self.assertRaisesRegex(ValueError, "100"):
            parse_vendor(item * 101)

    def test_byte_bound(self):
        with self.assertRaises(ValueError):
            parse_vendor(bytes(8193))
        with self.assertRaises(ValueError):
            inspect_report(bytes(8193))

    def test_report_trailing_bytes_are_not_ccp(self):
        result = inspect_report(report(lift_record(3)) + b"\x57\x00\x40\x00")
        self.assertEqual(result["trailing_bytes"], 4)
        self.assertEqual(len(result["sections"][0]["records"]), 1)

    def test_container_and_section_boundaries(self):
        valid = report(record(0x5C, b"1234"))
        for end in range(len(valid)):
            with self.assertRaises(ValueError):
                inspect_report(valid[:end])
        for offset, value in ((3, 6), (3, 0xFFFFFFFF), (10, 6), (10, 999)):
            malformed = bytearray(valid)
            struct.pack_into("<I", malformed, offset, value)
            with self.assertRaises(ValueError):
                inspect_report(bytes(malformed))

    def test_unsupported_envelopes(self):
        for offset, value in ((0, 1), (7, 1), (9, 1)):
            malformed = bytearray(report(b""))
            malformed[offset] = value
            with self.assertRaises(ValueError):
                inspect_report(bytes(malformed))

    def test_empty_metadata_with_flags_does_not_hide_following_pen_records(self):
        parsed = parse_vendor(record(0, flags=4) + lift_record(7))
        self.assertEqual([(r.kind, r.flags) for r in parsed], [(0, 4), (0x63, 0)])

    def test_dft_power_stays_in_its_wire_bank_and_bin(self):
        header = struct.pack("<IBBHBBxx", 0x10203040, 2, 9, 0x1234, 8, 11)
        bins = b"".join(struct.pack("<4xI40x", power) for power in (101, 202, 303, 404))
        parsed = parse_vendor(record(0x5C, header + bins))[0]
        self.assertEqual(parsed.fields, dict(timestamp=0x10203040, frequency_bins=2,
                                             window=9, status=0x1234, meta=8, window_type=11,
                                             bank0_power=[101, 202], bank1_power=[303, 404]))
        self.assertEqual(parse_vendor(record(0x5C, header + bins[:-1]))[0].fields, {})

    def test_jnr_retains_full_frequency_masks_and_the_digital_receiver_mode(self):
        legacy = struct.pack("<50xHH38xB3x", 0x9234, 0x5678, 3)
        current = struct.pack("<52xII38xBx", 0xA1234567, 0xB9876543, 2)
        parsed = parse_vendor(record(0x58, legacy) + record(0x80, current))
        for item, expected in zip(parsed, ((0x9234, 0x5678, 3), (0xA1234567, 0xB9876543, 2))):
            self.assertEqual(tuple(item.fields[key] for key in
                                   ("bank0_frequency_mask", "bank1_frequency_mask", "digital_receiver_mode")),
                             expected)
            self.assertTrue(all(not any(bank.values()) for bank in item.fields["position_evidence"]))
        self.assertEqual(parse_vendor(record(0x80, legacy))[0].fields, {})

    def test_position_tracking_uses_both_jnr_layouts_and_clears_at_boundaries(self):
        def frame(cycle, *, present=False, kind=0x58, window_type=7, complete=True):
            general = record(0x57, struct.pack("<10x2B52x", cycle, 6))
            size, start = (96, 54) if kind == 0x58 else (100, 60)
            jnr = bytearray(size)
            if present:
                jnr[start] = 1
                jnr[start + 9] = 255
            selection = record(0x5A, struct.pack("<145xBBx", window_type, 9))
            meta = record(0x5F, struct.pack("<4xBB10x", 9, window_type))
            detection = record(0x62, struct.pack("<12xBBBx", 0, 9, window_type)) if complete else b""
            return spb_body(general + record(kind, jnr) + selection + meta + detection + dft_record(window_type, 9))

        start = frame(1, present=True)
        carry = frame(0, kind=0x80, window_type=8)
        events = list(replay_windows([
            (1, "rx", start), (2, "rx", carry), (3, "rx", frame(2)),
            (4, "rx", start), (5, "rx", spb_body(lift_record(1))), (6, "rx", carry),
            (7, "rx", start), (8, "rx", frame(0, complete=False)), (9, "rx", carry),
            (10, "rx", start), (11, "rx", b"\x03\x00\x00"), (12, "rx", carry),
        ]))
        tracked = {event["line"]: event["windows"][0].get("position_tracking")
                   for event in events if event.get("windows")}
        self.assertEqual(tracked[1]["hold"], (20, 20))
        self.assertTrue(tracked[1]["evidence"][0]["primary_present"])
        self.assertTrue(tracked[1]["evidence"][1]["refresh_hold"])
        self.assertEqual(tracked[2]["receiver_state"], 2)
        self.assertEqual(tracked[2]["hold"], (19, 19))
        self.assertTrue(all(bank["secondary_present"] for bank in tracked[2]["evidence"]))
        # A change in the raw gain byte leaves the position hold running.
        self.assertEqual(tracked[3]["hold"], (18, 18))
        for line in (6, 9, 12):
            self.assertEqual(tracked[line]["hold"], (0, 0))
            self.assertFalse(any(bank["primary_present"] for bank in tracked[line]["evidence"]))
        self.assertIsNone(tracked[8])

    def test_tuned_position_replay_selects_tip_ring_and_signal_loss(self):
        data = {
            "project_id": 0x0C83,
            "position_edge_gains_by_mode": {str(mode): [[1, 1], [1, 1]] for mode in range(3)},
            "position_edge_thresholds": {"upper": 200, "lower": 50},
            "position_prefer_ring": True,
        }
        tuning = PositionReplayTuning.from_json(data)

        def frame(chip, code, *, peak=14, include_ring=True, flat_ring=False):
            selectors = (0, 0, 1, 1) if include_ring else (0, 0, 255, 255)
            selection = record(0x5A, struct.pack("<136x4B5xBBx", *selectors, 7, 9))
            regions = record(0x5D, struct.pack("<4x4B4x", 0, 45, 0, 67))
            meta = record(0x5F, struct.pack("<4xBB10x", 9, 7))
            detection = record(0x62, struct.pack("<10xBxBBBx", code, chip, 9, 7))
            header = struct.pack("<IBBHBB2x", 1, 2, 9, 0, 0, 7)
            samples = [0] * 4 + [10] + [0] * 4
            primary = struct.pack("<II18h4b", 0, 0, *samples, *([0] * 9), 10, 18, peak, 0)
            ring = struct.pack("<II18h4b", 0, 0, *samples, *([0] * 9), 20, 28, 24, 0)
            ring_y = bytes(44) + bytes((20, 28, 24, 0)) if flat_ring else ring
            return spb_body(record(0x80, bytes(100)) + regions + selection + meta + detection
                            + record(0x5C, header + primary + ring + primary + ring_y))

        tip = frame(1, 3, include_ring=False)
        ring = frame(1, 5)
        inherited = frame(0, 3)
        no_signal = frame(1, 5, peak=13)
        empty_ring = frame(1, 5, flat_ring=True)
        events = list(replay_windows([
            (1, "rx", tip), (2, "rx", ring), (3, "rx", inherited), (4, "rx", no_signal),
            (5, "rx", empty_ring), (6, "rx", spb_body(lift_record(1))), (7, "rx", inherited),
        ], position_tuning=tuning))
        windows = [event["windows"][0] for event in events if event["windows"]]
        self.assertEqual([window["position_tracking"]["ring_available"] for window in windows],
                         [False, True, True, True, True, None])
        self.assertEqual([window["initial_position"]["bank_states"] for window in windows[:-1]],
                         [(1, 1), (2, 2), (2, 2), (5, 5), (2, 2)])
        self.assertEqual([len(window["position_inputs"]) for window in windows[:-1]], [2, 4, 4, 4, 4])
        self.assertEqual([window["position_edge_mode"] for window in windows], [1] * 6)
        self.assertEqual(windows[1]["initial_position"]["provisional_ring"], (14.0, 14.0))
        self.assertEqual(windows[2]["initial_position"]["bank_states_after_ring"], (2, 2))
        self.assertNotIn("provisional_ring", windows[3]["initial_position"])
        self.assertIsNone(windows[4]["initial_position"]["provisional_ring"])
        self.assertEqual(windows[4]["initial_position"]["bank_states_after_ring"], (6, 6))
        self.assertNotIn("initial_position", windows[-1])

        with TemporaryDirectory() as temp:
            path = Path(temp) / "capture.csv"
            path.write_text("IoSpbPayloadTdStart,FromDevice\nIoSpbPayloadTdBuffer,0x" + tip.hex())
            config = Path(temp) / "pen-tuning.json"
            config.write_text(json.dumps(data))
            tool = Path(__file__).resolve().parents[1] / "tools/inspect_pen_ccp.py"
            run = subprocess.run(
                [sys.executable, str(tool), "--format", "spb-windows", "--position-tuning", str(config), str(path)],
                capture_output=True, text=True, check=True,
            )
        self.assertEqual(json.loads(run.stdout)["windows"][0]["initial_position"]["bank_states"], [1, 1])

    def test_replay_preserves_jnr_metadata_at_its_source_report(self):
        jnr = record(0x58, struct.pack("<50xHH38xB3x", 0b001101, 0b110010, 3))
        events = list(replay_windows([
            (1, "rx", spb_body(jnr)),
            (2, "rx", spb_body(dft_record(11, 1))),
            (3, "rx", spb_body(dft_record(11, 1) + jnr)),
        ]))
        self.assertEqual(events[0]["windows"], [])
        self.assertEqual(events[0]["jnr"][0]["bank1_frequency_mask"], 0b110010)
        self.assertNotIn("jnr", events[1])
        self.assertEqual(events[2]["jnr"][0]["record_offset"], len(dft_record(11, 1)))
        self.assertEqual(events[2]["jnr"][0]["bank0_frequency_mask"], 0b001101)
        self.assertEqual(events[2]["jnr"][0]["digital_receiver_mode"], 3)

    def test_replay_preserves_reference_tables_at_their_source_records(self):
        amplitudes = tuple(range(0xFFE0, 0x10000))
        powers = tuple(range(0xFFFF_FFE0, 0x1_0000_0000))
        thresholds = (1, 4096, 0xFFFF, 32768, 255, 256, 128, 0)
        noise = record(0x59, struct.pack("<32H", *amplitudes))
        selection = record(0x5A, struct.pack("<32I16xBBBx", *powers, 7, 11, 12))
        limits = record(0x81, struct.pack("<8H", *thresholds))
        before, after = replay_windows([
            (1, "rx", spb_body(noise + limits)),
            (2, "rx", spb_body(selection + dft_record(11, 12))),
        ])
        self.assertEqual(before["windows"], [])
        self.assertEqual(before["reference"][0]["reference_amplitudes"], amplitudes)
        self.assertEqual(before["reference"][1]["record_offset"], len(noise))
        self.assertEqual(before["reference"][1]["reference_thresholds"], thresholds)
        self.assertEqual(len(after["reference"]), 1)
        self.assertEqual(after["reference"][0]["reference_powers"], powers)
        self.assertEqual(after["reference"][0]["window"], 12)
        self.assertEqual(after["windows"][0]["slot"], 5)
        for kind, size in ((0x59, 64), (0x5A, 148), (0x81, 16)):
            self.assertEqual(parse_vendor(record(kind, bytes(size - 1)))[0].fields, {})

    def test_replay_decodes_position_inputs_in_wire_bank_order(self):
        regions = record(0x5D, struct.pack("<4x4B4x", 2, 45, 10, 67))
        selection = record(0x5A, struct.pack("<136x4B4xBBBx", 0, 1, 2, 3, 0, 7, 9))
        dft_header = struct.pack("<IBBHBB2x", 1, 4, 9, 0, 0, 7)
        banks = b"".join(struct.pack("<II18h4b", 0, 0, *([level] * 9), *([1] * 9),
                                     first, first + 8, first + 4, 0)
                         for first, start in ((5, 1), (12, 11)) for level in range(start, start + 4))
        dft = record(0x5C, dft_header + banks)
        events = list(replay_windows([
            (1, "rx", spb_body(regions)),
            (2, "rx", spb_body(selection + dft)),
            (3, "rx", spb_body(regions + selection + dft)),
        ]))
        self.assertEqual(events[0]["antenna_regions"][0]["antenna_ranges"], ((2, 45), (10, 67)))
        self.assertNotIn("position_inputs", events[1]["windows"][0])
        position = events[2]["windows"][0]["position_inputs"]
        self.assertEqual([(row["bank"], row["frequency_row"]) for row in position],
                         [(0, 0), (1, 1), (0, 2), (1, 3)])
        self.assertEqual([row["peak_antenna"] for row in position], [9, 16, 9, 16])
        self.assertEqual([row["powers"] for row in position], [[value] * 9 for value in (2, 145, 10, 197)])
        self.assertFalse(events[2]["windows"][0]["primary_peaks_match"])

        # On equal powers Windows accepts the first sample.
        tied_rows = bytearray(banks)
        tied_rows[46] = 5
        tied_rows[5 * 48 + 46] = 12
        tied_dft = record(0x5C, dft_header + tied_rows)
        tied, = replay_windows([(4, "rx", spb_body(regions + selection + tied_dft))])
        self.assertTrue(tied["windows"][0]["primary_peaks_match"])
        self.assertEqual(parse_vendor(record(0x5D, bytes(11)))[0].fields, {})

    def test_replay_ties_windows_to_wire_order_and_drops_latch_on_resets(self):
        selection = record(0x5A, bytes(144) + bytes((0, 6, 5, 0)))
        meta = record(0x5F, struct.pack("<IBBBB4xBBBx", 10, 44, 10, 2, 0, 8, 99, 8))
        first = spb_body(dft_record(10, 44))
        general = record(0x57, struct.pack("<I60x", 1234))
        later = spb_body(general + selection + meta + dft_record(10, 45) + dft_record(10, 44))
        invalid = first[:10]
        events = list(replay_windows([
            (1, "rx", first), (2, "rx", later), (3, "rx", invalid),
            (4, "rx", first), (5, "rx", later), (6, "rx", b"\x03\x00\x00"),
            (7, "rx", first), (8, "rx", later),
            (9, "rx", spb_body(lift_record(1) + dft_record(10, 44))),
            (10, "rx", spb_body(dft_record(10, 44))),
        ]))
        self.assertIsNone(events[0]["windows"][0]["slot"])
        self.assertEqual([item["slot"] for item in events[1]["windows"]], [4, 3])
        self.assertEqual(events[1]["frame_counter"], 1234)
        self.assertEqual(events[2]["error"], "invalid HID-over-SPI body length")
        self.assertIsNone(events[3]["windows"][0]["slot"])
        self.assertTrue(events[5]["reset"])
        self.assertIsNone(events[6]["windows"][0]["slot"])
        self.assertEqual(events[8]["windows"][0]["slot"], 3)
        self.assertIsNone(events[9]["windows"][0]["slot"])
        row = events[1]["windows"][0]["bank0_bins"][0]
        self.assertEqual(row["real"], tuple(range(-9, 0)))
        self.assertEqual(row["imaginary"], tuple(range(9)))
        self.assertEqual(row["antenna_indices"], (-2, 7, 2, 0))

    def test_lift_only_report_retains_effective_notification_and_resets_routing(self):
        captured = (
            (1, dft_record(6, 4) + dft_record(10, 20)),
            (2, lift_record(1) + lift_record(0)),
            (3, dft_record(10, 20)),
            (4, lift_record(0) + lift_record(1)),
            (5, dft_record(10, 20)),
        )
        events = list(replay_windows((line, "rx", spb_body(data)) for line, data in captured))
        self.assertEqual(events[1]["windows"], [])
        self.assertEqual(events[1]["lift_notifications"],
                         [{"section_offset": 10, "record_offset": 8, "reason": 0, "lift": False}])
        self.assertEqual(events[2]["windows"][0]["slot"], 3)
        self.assertEqual(events[3]["lift_notifications"],
                         [{"section_offset": 10, "record_offset": 8, "reason": 1, "lift": True}])
        self.assertIsNone(events[4]["windows"][0]["slot"])

    def test_spb_windows_cli_outputs_one_json_record_per_report(self):
        body = spb_body(dft_record(9, 1) + dft_record(11, 2))
        with TemporaryDirectory() as temp:
            path = Path(temp) / "capture.csv"
            path.write_text("IoSpbPayloadTdStart,FromDevice\nIoSpbPayloadTdBuffer,0x" + body.hex())
            tool = Path(__file__).resolve().parents[1] / "tools/inspect_pen_ccp.py"
            run = subprocess.run([sys.executable, str(tool), "--format", "spb-windows", str(path)],
                                 capture_output=True, text=True, check=True)
        entry = json.loads(run.stdout)
        self.assertEqual(entry["line"], 2)
        self.assertEqual([window["slot"] for window in entry["windows"]], [2, 5])

    def test_spb_windows_cli_replays_low_and_high_position_edges(self):
        regions = record(0x5D, struct.pack("<4x4B4x", 0, 45, 0, 67))
        selection = record(0x5A, struct.pack("<136x4B4xBBBx", 0, 0, 1, 1, 0, 7, 9))
        low = struct.pack("<II18h4b", 0, 0, *range(5, 14), *([0] * 9), -2, 6, 2, 0)
        high = struct.pack("<II18h4b", 0, 0, *range(1, 10), *([0] * 9), 63, 71, 67, 0)
        dft = record(0x5C, struct.pack("<IBBHBB2x", 1, 2, 9, 0, 0, 7) + low * 2 + high * 2)
        body = spb_body(regions + selection + dft)
        config = {"project_id": 0x0C83, "position_edge_gains_by_mode": {"2": [[1.0, 0.0], [0.0, 0.5]]}}
        default = next(replay_windows([(1, "rx", body)]))
        self.assertNotIn("position_inputs", default["windows"][0])
        with TemporaryDirectory() as temp:
            path = Path(temp) / "capture.csv"
            path.write_text("IoSpbPayloadTdStart,FromDevice\nIoSpbPayloadTdBuffer,0x" + body.hex())
            tuning_path = Path(temp) / "pen-tuning.json"
            tuning_path.write_text(json.dumps(config))
            tool = Path(__file__).resolve().parents[1] / "tools/inspect_pen_ccp.py"
            command = [sys.executable, str(tool), "--format", "spb-windows", "--position-edge-tuning",
                       str(tuning_path), str(path)]
            missing = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(missing.returncode, 2)
            self.assertIn("must be used together", missing.stderr)
            run = subprocess.run(command + ["--position-edge-mode", "2"],
                                 capture_output=True, text=True, check=True)
        low_row, high_row, _, _ = json.loads(run.stdout)["windows"][0]["position_inputs"]
        self.assertEqual(low_row["powers"][:3], [24, 49, 49])
        self.assertEqual(low_row["measured_powers"][:3], [0, 0, 49])
        self.assertEqual(high_row["powers"][4:], [25, 12, 6, 3, 1])
        self.assertEqual(high_row["measured_powers"][4:], [25, 0, 0, 0, 0])

    def test_pressure_replay_decodes_complete_same_section_frames(self):
        rows = [[0, 1], [2, 3], [4, 5], [None, 6], [None, 7], [None, 8]]
        config = {
            "project_id": 0x0C83, "carrier_pairs_by_role": {"5": rows},
            "settings": {"fsk_power_gain": 10, "single_carrier_floor_scale": 10},
        }
        tuning = PressureFskTuning.from_json(config)
        samples = (85, 130, 130, 85, 85, 130, 80, 1, 80) + (0,) * 7
        dft_banks = b"".join(struct.pack("<II18h4b", 0, value ** 2, *([value] * 9),
                                         *([0] * 9), 20, 28, 24, 0) for value in samples)
        dft = record(0x5C, struct.pack("<IBBHBB2x", 1, 16, 12, 0, 0, 11) + dft_banks * 2)
        power = tuple(value ** 2 for value in samples) * 2
        vendor = (
            record(0x80, struct.pack("<52xII38xBx", 0xFFFF, 0xFFFF, 3))
            + record(0x59, struct.pack("<32H", *([30] * 32)))
            + record(0x5A, struct.pack("<32I16xBBBx", *power, 0, 11, 12))
            + record(0x5E, bytes(28))
            + record(0x5F, struct.pack("<4xBB10x", 12, 11))
            + record(0x62, struct.pack("<12xBBBx", 0, 12, 11))
            + dft
        )
        thresholds = record(0x81, struct.pack("<8H", *([1] * 8)))
        rows_to_replay = [(1, "rx", spb_body(thresholds)), (2, "rx", spb_body(vendor)),
                          (3, "rx", spb_body(vendor + thresholds))]
        events = list(replay_windows(rows_to_replay, pressure_tuning=tuning))
        self.assertNotIn("pressure_fsk", events[1]["windows"][0])
        self.assertEqual(events[2]["windows"][0]["pressure_fsk"]["bits"], [1, 0, 1, 1, 0, 1])
        with TemporaryDirectory() as temp:
            path = Path(temp) / "capture.csv"
            path.write_text("IoSpbPayloadTdStart,FromDevice\nIoSpbPayloadTdBuffer,0x" + spb_body(
                vendor + thresholds,
            ).hex())
            tuning_path = Path(temp) / "pen-tuning.json"
            tuning_path.write_text(json.dumps(config))
            tool = Path(__file__).resolve().parents[1] / "tools/inspect_pen_ccp.py"
            run = subprocess.run(
                [sys.executable, str(tool), "--format", "spb-windows", "--pressure-tuning",
                 str(tuning_path), str(path)],
                capture_output=True, text=True, check=True,
            )
        self.assertEqual(json.loads(run.stdout)["windows"][0]["pressure_fsk"],
                         events[2]["windows"][0]["pressure_fsk"])

    def test_dft_limit_matches_two_nonoverlapping_windows(self):
        header = struct.pack("<IBBHBBxx", 0, 17, 9, 0, 0, 11)
        self.assertEqual(parse_vendor(record(0x5C, header + bytes(96 * 17)))[0].fields, {})

    def test_magnitude_layout_keeps_sensor_axes_separate(self):
        axes = list(range(23 + 34))
        payload = struct.pack("<4xB3x57I", 3, *axes)
        parsed = parse_vendor(record(0x5B, payload))[0]
        self.assertEqual(parsed.fields, dict(mode_flags=3, short_axis=axes[:23], long_axis=axes[23:]))

    def test_spb_csv_cli_replays_only_declared_device_data(self):
        vendor = record(0, flags=4) + record(0x5F, struct.pack("<IBB10x", 10, 9, 11))
        finger = struct.pack("<IHBB", 8, 0x0100, 1, 8)
        raw = report(vendor, rid=0x0C) + finger
        raw = raw[:3] + struct.pack("<I", len(raw) - 3) + raw[7:]
        body = b"\x01" + struct.pack("<H", len(raw) - 1) + raw + b"\xff\xff"
        truncated = b"\x01" + struct.pack("<H", len(raw)) + raw
        rows = [
            'IoSpbPayloadTdStart,ToDevice',
            'IoSpbPayloadTdBuffer,0x' + body.hex(),
            'IoSpbPayloadTdStart,FromDevice',
            'IoSpbPayloadTdBuffer,0x' + body.hex(),
            'IoSpbPayloadTdBuffer,0x' + truncated.hex(),
        ]
        with TemporaryDirectory() as temp:
            path = Path(temp) / "capture.csv"
            path.write_text("\n".join(rows))
            tool = Path(__file__).resolve().parents[1] / "tools/inspect_pen_ccp.py"
            run = subprocess.run([sys.executable, str(tool), "--format", "spb-csv", str(path)],
                                 capture_output=True, text=True)
        self.assertEqual(run.returncode, 1, run.stderr)
        summary = json.loads(run.stdout)
        self.assertEqual(summary["reports_by_id"], {"0x0c": 1})
        self.assertEqual(summary["reports_with_both"], 1)
        self.assertEqual(summary["pen_window_types_by_record"], {"0x5f/11": 1})
        self.assertEqual(summary["errors"], {"invalid HID-over-SPI body length": 1})
        self.assertEqual(summary["first_error_line"], 5)

    def test_pen_metadata_is_not_position_or_pressure(self):
        parsed = parse_vendor(record(0x5B, bytes(24)) + record(0x5C, bytes(32)))
        self.assertEqual([r.name for r in parsed], ["pen_magnitude", "pen_dft"])
        self.assertEqual([r.fields for r in parsed], [{}, {}])
