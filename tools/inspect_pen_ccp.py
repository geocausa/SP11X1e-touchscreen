#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Inspect SP11 CCP records and replay the verified OLED pressure FSK path.

Independent protocol inspection from the local SP11 research notes. No OEM
implementation or vendor coefficients are included. Inputs stay local.
"""
from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import struct
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.analyze_spb_etw_csv import iter_buffers
from tools.pen_hasta_prototype import (
    FskTone, PositionEvidence, PositionTracking, SlotAllocator, decode_pressure_fsk,
    estimate_provisional_ring_position, parse_ccp_magnitude_section, position_peak_matches,
    position_row_powers, select_position_edge_mode, select_position_mode,
)

HEAT_REPORT_IDS = frozenset((0x07, 0x08, 0x0A, 0x0B, 0x0C, 0x0D, 0x12, 0x1A, 0x1C))
MAX_BYTES = 8192
MAX_RECORDS = 100
DFT_HEADER_BYTES = 12
DFT_BIN = struct.Struct("<II18h4b")
MAX_DFT_BINS = 16
ROUTED_RECORDS = frozenset((0x5A, 0x5C, 0x5F, 0x62))
JNR_RECORDS = {0x58: (0x60, "<HH", 50, 92), 0x80: (0x64, "<II", 52, 98)}
JNR_POSITION_OFFSET = {0x58: 54, 0x80: 60}
REFERENCE_ARRAYS = {0x59: ("reference_amplitudes", struct.Struct("<32H")),
                    0x81: ("reference_thresholds", struct.Struct("<8H"))}
REFERENCE_RECORDS = REFERENCE_ARRAYS.keys() | {0x5A}
RECORD_NAMES = {
    0x57: "pen_general", 0x58: "pen_jnr", 0x59: "pen_noise",
    0x5A: "pen_selection", 0x5B: "pen_magnitude", 0x5C: "pen_dft",
    0x5D: "pen_regions", 0x5E: "pen_antennas", 0x5F: "pen_window",
    0x62: "pen_detection", 0x63: "pen_lift", 0x80: "pen_jnr_v2", 0x81: "pen_thresholds",
}


@dataclass(frozen=True)
class Record:
    offset: int
    kind: int
    flags: int
    size: int
    name: str
    fields: dict[str, object]


@dataclass(frozen=True)
class PressureFskTuning:
    carriers: tuple[tuple[int | None, int | None], ...]
    gain: int
    lone_power_scale: int

    @classmethod
    def from_json(cls, data: object) -> PressureFskTuning:
        if not isinstance(data, dict) or data.get("project_id") != 0x0C83:
            raise ValueError("expected pressure tuning for OLED project 0x0C83")
        try:
            carriers = tuple(tuple(pair) for pair in data["carrier_pairs_by_role"]["5"])
            settings = data["settings"]
            gain = settings["fsk_power_gain"]
            scale = settings["single_carrier_floor_scale"]
        except (KeyError, TypeError) as exc:
            raise ValueError("incomplete OLED pressure tuning") from exc
        if (len(carriers) != 6 or any(len(pair) != 2 for pair in carriers)
                or any(row is not None and (type(row) is not int or not 0 <= row < 16)
                       for pair in carriers for row in pair)
                or any(type(value) is not int or not 0 <= value <= 255 for value in (gain, scale))):
            raise ValueError("invalid OLED pressure tuning")
        return cls(carriers, gain, scale)


def dft_fields(payload: bytes, *, include_bins: bool = False) -> dict[str, object]:
    """Read the dual-bank layout in PEN_HASTA_RECEIVER_SPEC.md."""
    if len(payload) < DFT_HEADER_BYTES:
        return {}
    timestamp, bins, window, status, meta, window_type = struct.unpack_from(
        "<IBBHBB", payload,
    )
    bank_bytes = bins * DFT_BIN.size
    if bins > MAX_DFT_BINS or len(payload) != DFT_HEADER_BYTES + 2 * bank_bytes:
        return {}
    fields: dict[str, object] = dict(timestamp=timestamp, frequency_bins=bins,
                                     window=window, status=status, meta=meta,
                                     window_type=window_type)
    for bank in range(2):
        start = DFT_HEADER_BYTES + bank * bank_bytes
        end = start + bank_bytes
        fields[f"bank{bank}_power"] = [
            struct.unpack_from("<I", payload, pos + 4)[0]
            for pos in range(start, end, DFT_BIN.size)
        ]
        if include_bins:
            fields[f"bank{bank}_bins"] = [
                dict(frequency=row[0], power=row[1], real=row[2:11],
                     imaginary=row[11:20], antenna_indices=row[20:24])
                for row in DFT_BIN.iter_unpack(payload[start:end])
            ]
    return fields


def parse_vendor(data: bytes, *, include_dft_bins: bool = False) -> list[Record]:
    """Parse a vendor payload after its seven-byte CapImg section header.

    Offset/size checks precede every field access. Unknown records and flags
    remain visible. Structural validity does not imply a valid pen sample.
    """
    if len(data) > MAX_BYTES:
        raise ValueError("vendor payload exceeds input bound")
    records = []
    offset = 0
    while offset < len(data):
        if data[offset] == 0xFF:
            return records
        if len(data) - offset < 4:
            raise ValueError(f"truncated CCP header at {offset}")
        kind, flags, size = struct.unpack_from("<BBH", data, offset)
        # Type-zero metadata may carry nonzero flags and an empty body.
        if kind == 0 and flags == 0 and size == 0:
            return records
        if len(records) >= MAX_RECORDS:
            raise ValueError("more than 100 CCP records")
        start = offset + 4
        end = start + size
        if end > len(data):
            raise ValueError(f"CCP payload overruns section at {offset}")
        fields = {}
        if kind == 0x57:
            if size != 0x40:
                raise ValueError("unsupported pen general payload size")
            frame, timestamp, cycle, lf, hf = struct.unpack_from("<IIHBB", data, start)
            fields = dict(frame=frame, timestamp=timestamp, cycle=cycle, lf_gain=lf, hf_gain=hf)
        elif kind in JNR_RECORDS:
            supported_size, layout, mask_offset, mode_offset = JNR_RECORDS[kind]
            if size == supported_size:
                bank0, bank1 = struct.unpack_from(layout, data, start + mask_offset)
                position = start + JNR_POSITION_OFFSET[kind]
                flags = data[position:position + 12]
                evidence = [asdict(PositionEvidence(
                    primary_present=bool(flags[bank]),
                    primary_rejected=bool(flags[bank + 4]),
                    secondary_present=bool(flags[bank + 2]),
                    secondary_rejected=bool(flags[bank + 6]),
                    refresh_hold=bool(flags[bank + 8]),
                    keep_secondary=bool(flags[bank + 10]),
                )) for bank in range(2)]
                fields = dict(bank0_frequency_mask=bank0, bank1_frequency_mask=bank1,
                              digital_receiver_mode=data[start + mode_offset], position_evidence=evidence)
        elif kind in REFERENCE_ARRAYS:
            name, layout = REFERENCE_ARRAYS[kind]
            if size == layout.size:
                fields = {name: layout.unpack_from(data, start)}
        elif kind == 0x5A and size == 0x94:
            selection, window_type, window = struct.unpack_from("<BBB", data, start + 144)
            fields = dict(selection=selection, window=window, window_type=window_type,
                          reference_powers=struct.unpack_from("<32I", data, start),
                          position_rows=struct.unpack_from("<4B", data, start + 136))
        elif kind == 0x5B:
            try:
                magnitude = parse_ccp_magnitude_section(data[offset:end])
            except ValueError:
                pass  # Retain unfamiliar layouts for capture inventory.
            else:
                fields = dict(mode_flags=magnitude.mode_flags,
                              short_axis=magnitude.short_axis,
                              long_axis=magnitude.long_axis)
        elif kind == 0x5C:
            fields = dft_fields(data[start:end], include_bins=include_dft_bins)
        elif kind == 0x5D and size == 12:
            low0, high0, low1, high1 = struct.unpack_from("<4B", data, start + 4)
            fields = dict(antenna_ranges=((low0, high0), (low1, high1)))
        elif kind == 0x5F and size == 0x10:
            meta, window, window_type, aux0, aux1 = struct.unpack_from("<IBBBB", data, start)
            fields = dict(meta=meta, window=window, window_type=window_type,
                          aux0=aux0, aux1=aux1)
        elif kind == 0x62:
            if size != 0x10:
                raise ValueError("unsupported pen detection payload size")
            chip, window, window_type = struct.unpack_from("<BBB", data, start + 12)
            fields = dict(chip=chip, window=window, window_type=window_type,
                          payload_prefix=tuple(data[start:start + 12]))
        elif kind == 0x63:
            if size != 4:
                raise ValueError("unsupported pen lift payload size")
            reason = data[start]
            fields = dict(reason=reason, lift=reason == 1)
        records.append(Record(offset, kind, flags, size, RECORD_NAMES.get(kind, "unknown"), fields))
        offset = end
    return records


def inspect_report(data: bytes, *, include_dft_bins: bool = False) -> dict:
    """Inspect one report ID + scan time + CapImg container.

    Transfer padding after the declared container is counted, never parsed.
    Only the raw report envelope is accepted; no guessed byte scanning.
    """
    if len(data) > MAX_BYTES:
        raise ValueError("report exceeds input bound")
    if len(data) < 10 or data[0] not in HEAT_REPORT_IDS:
        raise ValueError("expected a complete Col02 HEAT report with report ID")
    scan_time = struct.unpack_from("<H", data, 1)[0]
    length, kind, version = struct.unpack_from("<IHB", data, 3)
    if length < 7 or length > len(data) - 3:
        raise ValueError("invalid CapImg container length")
    if kind != 0 or version != 0:
        raise ValueError("unsupported CapImg container type/version")
    end = 3 + length
    offset = 10
    sections = []
    while offset < end:
        if end - offset < 7:
            raise ValueError("truncated CapImg section header")
        size, section_kind, section_version = struct.unpack_from("<IHB", data, offset)
        if size < 7 or size > end - offset:
            raise ValueError("invalid CapImg section length")
        section_end = offset + size
        item = dict(kind=section_kind, version=section_version, size=size)
        if include_dft_bins:
            item["offset"] = offset
        if section_kind == 0xFF00:
            records = parse_vendor(data[offset + 7:section_end], include_dft_bins=include_dft_bins)
            item["records"] = [asdict(record) for record in records]
        sections.append(item)
        offset = section_end
    return dict(report_id=data[0], scan_time=scan_time, sections=sections,
                trailing_bytes=len(data) - end, pen_receiver_implemented=False)


def iter_spb_heat(buffers: Iterable[tuple[int, str, bytes]]) -> Iterator[tuple[int, bytes | None]]:
    """Yield Col02 data bodies and the offsets of empty panel reset responses."""
    for line, direction, body in buffers:
        if direction != "rx":
            continue
        if body[:3] == b"\x03\x00\x00":
            yield line, None
        elif len(body) >= 4 and body[0] == 1 and body[3] in HEAT_REPORT_IDS:
            yield line, body


def inspect_spb_body(body: bytes, *, include_dft_bins: bool = False) -> dict:
    end = 4 + struct.unpack_from("<H", body, 1)[0]
    if end > len(body) or len(body) > MAX_BYTES:
        raise ValueError("invalid HID-over-SPI body length")
    return inspect_report(body[3:end], include_dft_bins=include_dft_bins)


def last_pen_lift_record(records: list[dict]) -> dict | None:
    """The last lift notification in a CCP block supplies its lift flag."""
    return next((record for record in reversed(records) if record["kind"] == 0x63), None)


def has_pen_lift(records: list[dict]) -> bool:
    record = last_pen_lift_record(records)
    return record is not None and record["fields"]["lift"]


def route_windows(report: dict, slots: SlotAllocator) -> list[dict]:
    """Route in wire order. A capture can begin partway through a pen cycle."""
    windows = []
    for section in report["sections"]:
        records = section.get("records", [])
        for record in records:
            kind = record["kind"]
            if kind not in ROUTED_RECORDS:
                continue
            fields = record["fields"]
            if not fields:
                slots.reset()
                continue
            slot = slots.slot_for(fields["window_type"], fields["window"])
            if kind == 0x5C:
                windows.append(dict(slot=slot if slot != 7 else None,
                                    section_offset=section["offset"], record_offset=record["offset"],
                                    **fields))
        if has_pen_lift(records):
            slots.reset()
    return windows


def decode_pressure_records(
    records: list[dict], window: dict, tuning: PressureFskTuning,
) -> tuple[list[int], list[int]] | None:
    """Decode a complete, unambiguous pressure window within one CCP section."""
    if window["window_type"] != 11 or window["frequency_bins"] != MAX_DFT_BINS:
        return None
    if has_pen_lift(records):
        return None
    frame_fields = {}
    for kinds in ({0x58, 0x80}, {0x59}, {0x5E}, {0x81}):
        matching = [record for record in records if record["kind"] in kinds]
        if len(matching) != 1:
            return None
        record = matching[0]
        if record["kind"] == 0x5E:
            if record["size"] != 28:
                return None
        elif not record["fields"]:
            return None
        frame_fields.update(record["fields"])
    for kind in (0x5A, 0x5C, 0x5F, 0x62):
        matching = [record["fields"] for record in records
                    if record["kind"] == kind and record["fields"].get("window") == window["window"]
                    and record["fields"].get("window_type") == 11]
        if len(matching) != 1 or (kind == 0x62 and matching[0]["chip"] >= 9):
            return None
        if kind == 0x5A:
            frame_fields.update(matching[0])

    if frame_fields["digital_receiver_mode"] != 3:
        return None
    carrier_rows = {row for pair in tuning.carriers for row in pair if row is not None}
    required = sum(1 << row for row in carrier_rows)
    if any(frame_fields[f"bank{bank}_frequency_mask"] & required != required for bank in range(2)):
        return None
    first, second = tuning.carriers[0]
    if first is None or second is None:
        return None
    bank0, bank1 = window["bank0_bins"], window["bank1_bins"]
    banks = tuple([FskTone(row["antenna_indices"][0], row["real"], row["imaginary"]) for row in bank]
                  for bank in (bank0, bank1))
    peaks = tuple((bank[first]["antenna_indices"][2], bank[second]["antenna_indices"][2])
                  for bank in (bank0, bank1))
    centers = [bank[row].power_at(4) for bank in banks for row in (first, second)]
    # Stay within the verified branch with aligned peaks and two usable carriers.
    if any(first_peak != second_peak for first_peak, second_peak in peaks) or 4 * min(centers) < max(centers):
        return None
    return decode_pressure_fsk(banks, peaks, tuning.carriers, frame_fields["reference_powers"],
                               frame_fields["reference_amplitudes"], frame_fields["reference_thresholds"],
                               gain=tuning.gain, lone_power_scale=tuning.lone_power_scale)


def position_edge_gains_from_json(data: object, mode: int) -> tuple[tuple[float, float], tuple[float, float]]:
    if not isinstance(data, dict) or data.get("project_id") != 0x0C83:
        raise ValueError("expected position edge tuning for OLED project 0x0C83")
    try:
        banks = tuple(tuple(bank) for bank in data["position_edge_gains_by_mode"][str(mode)])
    except (KeyError, TypeError) as exc:
        raise ValueError(f"missing OLED position edge gains for mode {mode}") from exc
    if (len(banks) != 2 or any(len(bank) != 2 for bank in banks)
            or any(type(gain) not in (int, float) or not 0 <= gain <= 2**32
                   for bank in banks for gain in bank)):
        raise ValueError("invalid OLED position edge gains")
    return banks[0], banks[1]


def position_inputs_from_records(
    records: list[dict], window: dict,
    edge_gains: tuple[tuple[float, float], tuple[float, float]] | None = None,
    *, include_ring: bool = True,
) -> list[dict] | None:
    """Extract the selected tip rows and, when enabled, the ring rows."""
    if window["window_type"] not in (7, 8) or has_pen_lift(records):
        return None
    selection = [record["fields"] for record in records if record["kind"] == 0x5A
                 and record["fields"].get("window") == window["window"]
                 and record["fields"].get("window_type") == window["window_type"]]
    regions = [record["fields"] for record in records if record["kind"] == 0x5D]
    if len(selection) != 1 or len(regions) != 1 or not regions[0]:
        return None
    ranges = regions[0]["antenna_ranges"]
    inputs = []
    groups = selection[0]["position_rows"] if include_ring else selection[0]["position_rows"][:2]
    for index, frequency in enumerate(groups):
        bank = index % 2
        bank_rows = window[f"bank{bank}_bins"]
        if frequency >= len(bank_rows):
            return None
        row = bank_rows[frequency]
        first, last, peak, _ = row["antenna_indices"]
        low, high = ranges[bank]
        if last - first != 8:
            return None
        row_powers = position_row_powers(row["real"], row["imaginary"], first, peak, low, high,
                                         None if edge_gains is None else edge_gains[bank])
        if row_powers is None:
            return None
        powers, measured = row_powers
        entry = dict(bank=bank, frequency_row=frequency, first_antenna=first,
                     peak_antenna=peak, powers=powers)
        if first < low or last > high:
            entry["measured_powers"] = measured
        inputs.append(entry)
    return inputs


@dataclass(frozen=True)
class PositionFrameEvidence:
    banks: tuple[PositionEvidence, PositionEvidence]
    receiver_state: int
    chip: int
    ring_code: int

    def observe_ring(self, codes: dict[int, int]) -> bool | None:
        codes[self.chip] = self.ring_code
        code = codes.get(self.receiver_state)
        return None if code is None else code not in (2, 3, 4)


def position_tracking_inputs(records: list[dict], window: dict) -> PositionFrameEvidence | None:
    """Find the evidence for a complete type-7 or type-8 CCP block."""
    if window["window_type"] not in (7, 8) or window["frequency_bins"] == 0 or has_pen_lift(records):
        return None
    jnr = [record["fields"] for record in records if record["kind"] in JNR_RECORDS]
    if len(jnr) != 1 or not jnr[0]:
        return None
    routed = {}
    for kind in (0x5A, 0x5C, 0x5F, 0x62):
        matching = [record["fields"] for record in records if record["kind"] == kind]
        if (len(matching) != 1 or matching[0].get("window") != window["window"]
                or matching[0].get("window_type") != window["window_type"]
                or (kind == 0x62 and matching[0]["chip"] >= 9)):
            return None
        routed[kind] = matching[0]
    detection = routed[0x62]
    bank0, bank1 = (PositionEvidence(**fields) for fields in jnr[0]["position_evidence"])
    return PositionFrameEvidence((bank0, bank1), window["window_type"] - 6,
                                 detection["chip"], detection["payload_prefix"][10])


@dataclass(frozen=True)
class PositionReplayTuning:
    edge_gains: tuple[tuple[tuple[float, float], tuple[float, float]], ...]
    edge_thresholds: tuple[int, int]
    prefer_ring: bool

    @classmethod
    def from_json(cls, data: object) -> PositionReplayTuning:
        gains = tuple(position_edge_gains_from_json(data, mode) for mode in range(3))
        try:
            upper, lower = (data["position_edge_thresholds"][name] for name in ("upper", "lower"))
            prefer_ring = data["position_prefer_ring"]
        except (KeyError, TypeError) as exc:
            raise ValueError("missing OLED position receiver settings") from exc
        if (type(upper) is not int or type(lower) is not int
                or not 0 <= lower <= upper <= 0xFFFFFFFF or type(prefer_ring) is not bool):
            raise ValueError("invalid OLED position receiver settings")
        return cls(gains, (upper, lower), prefer_ring)


def replay_windows(
    buffers: Iterable[tuple[int, str, bytes]], *, pressure_tuning: PressureFskTuning | None = None,
    position_edge_gains: tuple[tuple[float, float], tuple[float, float]] | None = None,
    position_tuning: PositionReplayTuning | None = None,
) -> Iterator[dict]:
    """Return DFT windows and pen receiver metadata with their capture locations."""
    slots = SlotAllocator()
    tracking = PositionTracking()
    ring_codes: dict[int, int] = {}
    for line, body in iter_spb_heat(buffers):
        if body is None:
            slots.reset()
            tracking.reset()
            ring_codes.clear()
            yield dict(line=line, reset=True)
            continue
        try:
            report = inspect_spb_body(body, include_dft_bins=True)
        except ValueError as exc:
            slots.reset()
            tracking.reset()
            ring_codes.clear()
            yield dict(line=line, error=str(exc))
            continue
        windows = route_windows(report, slots)
        sections = {section["offset"]: section["records"] for section in report["sections"]
                    if "records" in section}
        by_section = {}
        for window in windows:
            by_section.setdefault(window["section_offset"], []).append(window)
        for offset, records_in_section in sections.items():
            section_windows = by_section.get(offset, [])
            if (has_pen_lift(records_in_section)
                    or any(record["kind"] in ROUTED_RECORDS and not record["fields"] for record in records_in_section)):
                tracking.reset()
                ring_codes.clear()
            for window in section_windows:
                inputs = position_tracking_inputs(records_in_section, window)
                ring_available = None
                gains = position_edge_gains
                if inputs is None:
                    ring_codes.clear()
                    if window["window_type"] in (7, 8):
                        tracking.reset()
                else:
                    ring_available = inputs.observe_ring(ring_codes)
                    effective = tracking.update(inputs.banks, inputs.receiver_state)
                    window["position_tracking"] = dict(receiver_state=inputs.receiver_state,
                                                       hold=tracking.hold, ring_available=ring_available,
                                                       evidence=[asdict(bank) for bank in effective])
                    if position_tuning is not None:
                        center_powers = tuple(window[f"bank{bank}_bins"][0]["real"][4] ** 2
                                              + window[f"bank{bank}_bins"][0]["imaginary"][4] ** 2
                                              for bank in range(2))
                        edge_mode = select_position_edge_mode(center_powers, inputs.receiver_state,
                                                              *position_tuning.edge_thresholds)
                        gains = position_tuning.edge_gains[edge_mode]
                        window["position_edge_mode"] = edge_mode
                position = position_inputs_from_records(records_in_section, window, gains,
                                                        include_ring=ring_available is not False)
                if position is not None:
                    window["position_inputs"] = position
                    window["primary_peaks_match"] = all(
                        position_peak_matches(row["powers"], row["first_antenna"], row["peak_antenna"])
                        for row in position[:2]
                    )
                    if inputs is not None and ring_available is not None and position_tuning is not None:
                        mode_inputs = (
                            inputs.receiver_state, window["primary_peaks_match"], ring_available,
                            position_tuning.prefer_ring,
                        )
                        mode, x_state, y_state = select_position_mode(*mode_inputs, effective)
                        if (mode, x_state, y_state) == select_position_mode(*mode_inputs, inputs.banks):
                            initial_position = dict(centroid_mode=mode, bank_states=(x_state, y_state))
                            if ring_available and x_state != 5:
                                ring = estimate_provisional_ring_position(
                                    (position[2]["powers"], position[3]["powers"]),
                                    (position[0]["first_antenna"], position[1]["first_antenna"]),
                                )
                                initial_position["provisional_ring"] = ring
                                initial_position["bank_states_after_ring"] = (6, 6) if ring is None else (x_state, y_state)
                            window["initial_position"] = initial_position
                if pressure_tuning is not None:
                    decoded = decode_pressure_records(records_in_section, window, pressure_tuning)
                    if decoded is not None:
                        bits, strengths = decoded
                        window["pressure_fsk"] = dict(bits=bits, strengths=strengths)
        records = [(section["offset"], record) for section in report["sections"]
                   for record in section.get("records", [])]
        jnr = [dict(kind=record["kind"], section_offset=offset, record_offset=record["offset"],
                    **record["fields"])
               for offset, record in records if record["kind"] in JNR_RECORDS and record["fields"]]
        reference = [dict(kind=record["kind"], section_offset=offset, record_offset=record["offset"],
                          **record["fields"])
                     for offset, record in records if record["kind"] in REFERENCE_RECORDS and record["fields"]]
        regions = [dict(section_offset=offset, record_offset=record["offset"], **record["fields"])
                   for offset, record in records if record["kind"] == 0x5D and record["fields"]]
        detections = [dict(section_offset=offset, record_offset=record["offset"], **record["fields"])
                      for offset, record in records if record["kind"] == 0x62]
        lift_notifications = []
        for offset, section_records in sections.items():
            notification = last_pen_lift_record(section_records)
            if notification is not None:
                lift_notifications.append(dict(section_offset=offset, record_offset=notification["offset"],
                                               **notification["fields"]))
        if not (windows or jnr or reference or regions or detections or lift_notifications):
            continue
        frame_counter = next((record["fields"]["frame"] for _, record in records
                              if record["kind"] == 0x57), None)
        event = dict(line=line, scan_time=report["scan_time"], report_id=report["report_id"],
                     frame_counter=frame_counter,
                     finger_section=any(s["kind"] == 0x0100 for s in report["sections"]),
                     windows=windows)
        if jnr:
            event["jnr"] = jnr
        if reference:
            event["reference"] = reference
        if regions:
            event["antenna_regions"] = regions
        if detections:
            event["detections"] = detections
        if lift_notifications:
            event["lift_notifications"] = lift_notifications
        yield event


def summarize_spb(buffers: Iterable[tuple[int, str, bytes]]) -> dict:
    """Inspect complete Col02 data responses from a WPA SPB trace in order."""
    reports: Counter[str] = Counter()
    records: Counter[str] = Counter()
    window_types: Counter[str] = Counter()
    unfamiliar_layouts: Counter[str] = Counter()
    errors: Counter[str] = Counter()
    first_error_line = None
    finger_sections = pen_records = shared_reports = 0
    for line, body in iter_spb_heat(buffers):
        if body is None:
            continue
        try:
            report = inspect_spb_body(body)
        except ValueError as exc:
            errors[str(exc)] += 1
            if first_error_line is None:
                first_error_line = line
            continue
        reports[f"0x{report['report_id']:02x}"] += 1
        has_heatmap = False
        has_pen_record = False
        for section in report["sections"]:
            has_heatmap |= section["kind"] == 0x0100
            for item in section.get("records", []):
                kind = item["kind"]
                if kind not in RECORD_NAMES:
                    continue
                has_pen_record = True
                records[f"0x{kind:02x}"] += 1
                fields = item["fields"]
                if (kind in (0x5B, 0x5C, 0x5D, 0x5F) or kind in JNR_RECORDS
                        or kind in REFERENCE_RECORDS) and not fields:
                    unfamiliar_layouts[f"0x{kind:02x}/{item['size']}"] += 1
                if "window_type" in fields:
                    window_types[f"0x{kind:02x}/{fields['window_type']}"] += 1
        finger_sections += has_heatmap
        pen_records += has_pen_record
        shared_reports += has_heatmap and has_pen_record
    return dict(
        reports_by_id=dict(sorted(reports.items())),
        reports_with_finger_section=finger_sections,
        reports_with_pen_related_record=pen_records,
        reports_with_both=shared_reports,
        pen_records_by_id=dict(sorted(records.items())),
        pen_window_types_by_record=dict(sorted(window_types.items())),
        unfamiliar_pen_layouts_by_id_and_size=dict(sorted(unfamiliar_layouts.items())),
        errors=dict(sorted(errors.items())), first_error_line=first_error_line,
        pen_receiver_implemented=False,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="local binary or WPA SPB export")
    parser.add_argument("--format", choices=("report", "vendor", "spb-csv", "spb-windows"),
                        default="report")
    parser.add_argument("--pressure-tuning", type=Path,
                        help="add decoded pressure FSK signals to spb-windows using local OLED tuning JSON")
    parser.add_argument("--position-edge-tuning", type=Path,
                        help="correct edge rows in spb-windows using local OLED tuning JSON")
    parser.add_argument("--position-edge-mode", type=int, choices=range(4),
                        help="select the recorded Windows edge tuning mode (0–3)")
    parser.add_argument("--position-tuning", type=Path,
                        help="replay initial position selection using local OLED tuning JSON")
    args = parser.parse_args()
    if args.pressure_tuning is not None and args.format != "spb-windows":
        parser.error("--pressure-tuning requires --format spb-windows")
    if (args.position_edge_tuning is None) != (args.position_edge_mode is None):
        parser.error("--position-edge-tuning and --position-edge-mode must be used together")
    if args.position_edge_tuning is not None and args.format != "spb-windows":
        parser.error("--position-edge-tuning requires --format spb-windows")
    if args.position_tuning is not None:
        if args.format != "spb-windows":
            parser.error("--position-tuning requires --format spb-windows")
        if args.position_edge_tuning is not None:
            parser.error("--position-tuning selects edge tuning automatically")
    try:
        if args.format == "spb-windows":
            tuning = None
            if args.pressure_tuning is not None:
                tuning = PressureFskTuning.from_json(json.loads(args.pressure_tuning.read_text()))
            gains = None
            if args.position_edge_tuning is not None:
                gains = position_edge_gains_from_json(json.loads(args.position_edge_tuning.read_text()),
                                                     args.position_edge_mode)
            position_tuning = None
            if args.position_tuning is not None:
                position_tuning = PositionReplayTuning.from_json(json.loads(args.position_tuning.read_text()))
            pen_data_found = errors_found = False
            for entry in replay_windows(iter_buffers(args.input), pressure_tuning=tuning,
                                        position_edge_gains=gains, position_tuning=position_tuning):
                pen_data_found |= "windows" in entry
                errors_found |= "error" in entry
                print(json.dumps(entry))
            return 1 if errors_found or not pen_data_found else 0
        if args.format == "spb-csv":
            result = summarize_spb(iter_buffers(args.input))
            print(json.dumps(result, indent=2))
            return 1 if result["errors"] or not result["reports_by_id"] else 0
        with args.input.open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
        if args.format == "vendor":
            result = dict(records=[asdict(r) for r in parse_vendor(data)],
                          pen_receiver_implemented=False)
        else:
            result = inspect_report(data)
    except (OSError, ValueError) as exc:
        parser.exit(2, f"{exc}\n")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
