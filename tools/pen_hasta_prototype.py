#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Offline clean-room MPP 2.6 ("Hasta") pen receiver prototype for SP11 OLED.

Implements the documented mathematical pipeline from docs/PEN_HASTA_RECEIVER_SPEC.md:
- CapImg 0xFF00 CCP section parsing (0x57, 0x5B, 0x5C, 0x5F, 0x62, 0x63)
- WindowType 6..11 role & 7-slot allocation
- 1D antenna centroid estimators (3-pt power-weighted, 5-pt ring, 5-pt sqrt hover)
- Tip-to-ring polar tilt & azimuth + HID Cartesian projection + monotonic ScanTime
- 10-entry frequency pressure interpolation + hybrid 10-bit digital unwrapping + curves
- Dual-window de-interleaving, Extended Hamming(16,11) odd-parity verification,
  ITU-T CRC-4 (x^4 + x + 1), buttons, local ID, battery, and 32-bit Pen ID reassembly
- Pen-aware azimuth-sector radial palm rejection

STATUS: Offline research prototype only. Not validated on a physical Surface Pen
and not wired into the Linux kernel touchscreen driver.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import math
import struct
from typing import Iterable, Literal, Sequence

# SP11 OLED physical geometry (from Feature 0x06: 46x68, 27389x18259 HIMETRIC)
SP11_SHORT_ANTENNAS = 46
SP11_LONG_ANTENNAS = 68
SP11_PITCH_X_MM = 273.89 / (SP11_LONG_ANTENNAS - 1)
SP11_PITCH_Y_MM = 182.59 / (SP11_SHORT_ANTENNAS - 1)

# Pen hardware geometry table: model_class -> (inv_L_mm^-1, neighbor_win, scale)
PEN_MODEL_GEOMETRY: dict[int, tuple[float, int, float]] = {
    0: (0.13919821, 2, 1.75),  # default (~7.184 mm)
    1: (0.13919821, 2, 1.75),  # models 0x08, 0x09, 0x2D
    2: (0.15174507, 2, 1.75),  # model 0x10 (~6.590 mm)
    3: (0.10991668, 3, 2.60),  # model 0x13 (~9.098 mm)
}

# Coarse frequency-to-pressure calibration table:
# (k0, k1): (base_bin, norm_mode, c0, c1, c2, c3_offset)
PRESSURE_FREQ_TABLE: dict[tuple[int, int], tuple[int, int, int, int, int, int]] = {
    (5, 4): (3, 1, 0, -525, 629, 22917),
    (4, 5): (3, 2, 0, 197, 873, 22203),
    (4, 3): (3, 1, 12652, 13845, 0, 8645),
    (3, 4): (3, 2, 268, 902, 0, 21059),
    (3, 2): (1, 1, 12505, 10806, 12282, 9147),
    (2, 3): (1, 2, -100, 319, 993, 19934),
    (2, 1): (0, 1, 5822, 4030, 5526, 14832),
    (1, 2): (0, 2, -113, 363, 1004, 18823),
    (1, 0): (0, 1, 8675, 9891, 0, 9399),
    (0, 1): (0, 2, -68, 680, 0, 18247),
}

PRESSURE_F0 = 945.0
PRESSURE_F1 = 22054884.0
TILT_MAX_DEG = 80.0
TILT_DIST_MIN_MM = 0.0001

WINDOW_TYPE_TO_ROLE: dict[int, int] = {
    6: 0,
    7: 1,
    8: 2,
    9: 3,
    10: 4,
    11: 5,
}


def pen_model_class(model_id: int) -> int:
    if model_id in (0x08, 0x09, 0x2D):
        return 1
    if model_id == 0x10:
        return 2
    if model_id == 0x13:
        return 3
    return 0


class SlotAllocator:
    """Maps (window_type, window_id) into the 7 per-frame pen window slots."""

    def __init__(self, initial_type10_id: int | None = None) -> None:
        self._expect_first_type10 = False
        self._first_type10_id = initial_type10_id

    def reset(self) -> None:
        """Forget the latch when starting a capture or encountering a gap."""
        self._expect_first_type10 = False
        self._first_type10_id = None

    def slot_for(self, window_type: int, window_id: int) -> int | None:
        if window_type == 6:
            self._expect_first_type10 = True
            return 0
        if window_type == 7:
            return 1
        if window_type == 9:
            return 2
        if window_type == 10:
            if self._expect_first_type10:
                self._first_type10_id = window_id
                self._expect_first_type10 = False
                return 3
            if self._first_type10_id is None:
                return None
            return 3 if window_id == self._first_type10_id else 4
        if window_type == 11:
            return 5
        if window_type == 8:
            return 6
        return 7  # invalid


# ---------------------------------------------------------------------------
# CCP 0xFF00 section parsers
# ---------------------------------------------------------------------------


@dataclass
class PenMagnitudeSection:
    mode_flags: int
    short_axis: list[int]
    long_axis: list[int]


def parse_ccp_magnitude_section(
    section_bytes: bytes,
    short_ant: int = SP11_SHORT_ANTENNAS,
    long_ant: int = SP11_LONG_ANTENNAS,
) -> PenMagnitudeSection:
    """Parse CCP section 0x5B starting at its 4-byte CCP header."""
    if len(section_bytes) < 12:
        raise ValueError("magnitude section truncated")
    sec_id, _flags, payload_len = struct.unpack_from("<BBH", section_bytes, 0)
    if sec_id != 0x5B:
        raise ValueError(f"unexpected section id 0x{sec_id:02x}")
    full_len = (short_ant + long_ant + 2) * 4
    half_len = ((short_ant >> 1) + (long_ant >> 1) + 2) * 4
    if payload_len == full_len:
        s_cnt, l_cnt = short_ant, long_ant
    elif payload_len == half_len:
        s_cnt, l_cnt = short_ant >> 1, long_ant >> 1
    else:
        raise ValueError(f"invalid magnitude payload_len={payload_len}")
    if len(section_bytes) < 4 + payload_len:
        raise ValueError("magnitude buffer shorter than payload_len")
    mode_flags = section_bytes[8]
    short_axis = list(struct.unpack_from(f"<{s_cnt}I", section_bytes, 12))
    long_axis = list(
        struct.unpack_from(f"<{l_cnt}I", section_bytes, 12 + s_cnt * 4)
    )
    return PenMagnitudeSection(mode_flags, short_axis, long_axis)


# ---------------------------------------------------------------------------
# 1D Antenna Centroid Estimators
# ---------------------------------------------------------------------------


def find_dft_peak(
    real: Sequence[int], imaginary: Sequence[int], start: int, stop: int
) -> tuple[int, int]:
    """Return the first strongest complex sample and its squared power in [start, stop)."""
    if not 0 <= start <= stop <= min(len(real), len(imaginary)):
        raise ValueError("DFT peak bounds exceed the supplied row")
    peak, power = start, 0
    for index in range(start, stop):
        sample_power = real[index] ** 2 + imaginary[index] ** 2
        if sample_power > power:
            peak, power = index, sample_power
    return peak, power


def centroid_3pt_power(
    powers: Sequence[int], peak_idx: int, peak_ant: int, exponent_p: float = 2.0
) -> float:
    """3-point power-weighted baseline-subtracted centroid (0x18002a5f8)."""
    if peak_idx < 1 or peak_idx + 1 >= len(powers):
        return -1.0
    e = exponent_p * 0.5
    v_l = float(powers[peak_idx - 1]) ** e
    v_c = float(powers[peak_idx]) ** e
    v_r = float(powers[peak_idx + 1]) ** e
    base = min(v_l, v_c, v_r)
    w_l, w_c, w_r = v_l - base, v_c - base, v_r - base
    total = w_l + w_c + w_r
    if total == 0.0:
        return -1.0
    return ((peak_ant - 1) * w_l + peak_ant * w_c + (peak_ant + 1) * w_r) / total


def scale_pen_antenna_centroid(centroid: float, units_per_antenna: float) -> int:
    """Convert a valid centroid to single-panel units before orientation."""
    return int(math.fma(centroid, _f32(units_per_antenna), 0.5))


def single_panel_position_scales(
    antenna_counts: tuple[int, int], logical_extents: tuple[int, int], edge_trim: tuple[int, int],
) -> tuple[float, float]:
    """Convert usable logical extents to logical units per antenna interval."""
    scales = []
    for count, extent, trim in zip(antenna_counts, logical_extents, edge_trim):
        if count < 2 or not 0 <= trim < extent:
            raise ValueError("invalid single-panel pen geometry")
        scales.append(_f32(_f32(extent - trim) / _f32(count - 1)))
    return scales[0], scales[1]


def position_row_powers(
    real: Sequence[int], imaginary: Sequence[int], first: int, peak: int,
    low: int, high: int, edge_gains: tuple[float, float] | None = None,
) -> tuple[list[int], list[int]] | None:
    """Return the corrected and measured power of a complete nine-antenna row."""
    last = first + 8
    if (len(real) != 9 or len(imaginary) != 9 or
            not (first <= peak <= last and low <= peak <= high)):
        return None
    powers = [r * r + i * i for r, i in zip(real, imaginary)]
    if low <= first and last <= high:
        return powers, powers.copy()
    if edge_gains is None:
        return None

    edge = low if first < low else high
    # The native reference sample uses a row index relative to the reported peak.
    reference_index = edge - peak + 4
    if not 0 <= reference_index < len(powers):
        return None
    reference = _f32(powers[reference_index])
    low_gain, high_gain = map(_f32, edge_gains)
    measured = powers.copy()
    for index, antenna in enumerate(range(first, last + 1)):
        if low <= antenna <= high:
            continue
        if antenna < low:
            gain, shift = low_gain, low - antenna - 1
        else:
            gain, shift = high_gain, antenna - peak - 1
        powers[index] = min(0xFFFFFFFF, int(_f32(_f32(gain / (1 << shift)) * reference)))
        measured[index] = 0
    return powers, measured


def position_peak_matches(powers: Sequence[int], first: int, reported_peak: int) -> bool:
    """Check the reported antenna against the first strongest sample in a position row."""
    if len(powers) != 9:
        raise ValueError("expected nine position powers")
    return first + max(range(9), key=powers.__getitem__) == reported_peak


def select_position_edge_mode(
    bank_powers: tuple[int, int], active_slot: int, upper_threshold: int, lower_threshold: int,
) -> int:
    """Choose the edge gain mode from the stronger row-zero center sample."""
    if active_slot not in (1, 2):
        upper_threshold >>= 2
        lower_threshold >>= 2
    power = max(bank_powers)
    if power > upper_threshold:
        return 0
    return 1 if power > lower_threshold else 2


@dataclass(frozen=True)
class PositionBaseline:
    real: tuple[int, ...]
    imaginary: tuple[int, ...]
    powers: tuple[int, ...]
    measured_powers: tuple[int, ...]


def _position_residual(sample: int, baseline: float) -> int:
    difference = sample - baseline
    rounded = int(difference + math.copysign(0.5, difference))
    return ((rounded + 0x8000) & 0xFFFF) - 0x8000


def adjust_position_baseline(
    row: PositionBaseline, peak: int, center: int, anchor: int,
    bounds: tuple[int, int], *, secondary: bool = False, flip_edges: bool = False,
) -> PositionBaseline:
    """Subtract the native complex baseline for a qualified position row on one panel."""
    radius = 4 if secondary else 3
    if secondary:
        center = 4
    first, last = center - radius, center + radius
    low, high = bounds
    antenna = peak + center - 4
    real, imaginary = list(row.real), list(row.imaginary)
    powers, measured = list(row.powers), list(row.measured_powers)

    clipped = low <= antenna < low + radius or high - radius < antenna <= high
    if not clipped:
        if not 0 <= first < last < 9:
            raise ValueError("position baseline ends are outside the row")
        real_baseline, imaginary_baseline = float(real[first]), float(imaginary[first])
        real_step = (real[last] - real_baseline) / (2 * radius)
        imaginary_step = (imaginary[last] - imaginary_baseline) / (2 * radius)
        for index in range(9):
            if first < index < last:
                real_baseline += real_step
                imaginary_baseline += imaginary_step
                real[index] = _position_residual(real[index], real_baseline)
                imaginary[index] = _position_residual(imaginary[index], imaginary_baseline)
            else:
                real[index] = imaginary[index] = 0
            powers[index] = measured[index] = real[index] ** 2 + imaginary[index] ** 2
    else:
        distance = radius - 1
        if ((anchor - distance) & 0xFF) in bounds:
            reference = last
        elif ((anchor + distance) & 0xFF) in bounds:
            reference = first
        else:
            near_low = low <= anchor <= low + 1
            near_high = high - 1 <= anchor <= high
            if not (near_low or near_high):
                return row
            reference = 7 if near_low != flip_edges else 1
            real_baseline, imaginary_baseline = real[reference], imaginary[reference]
            for index, power in enumerate(measured):
                if power:
                    real[index] = _position_residual(real[index], real_baseline)
                    imaginary[index] = _position_residual(imaginary[index], imaginary_baseline)
                    measured[index] = real[index] ** 2 + imaginary[index] ** 2
                powers[index] = measured[index]
            return PositionBaseline(tuple(real), tuple(imaginary), tuple(powers), tuple(measured))

        if not 0 <= first < last < 9:
            raise ValueError("position baseline reference is outside the row")
        for index in range(9):
            if first < index < last:
                real[index] = _position_residual(real[index], real[reference])
                imaginary[index] = _position_residual(imaginary[index], imaginary[reference])
                powers[index] = measured[index] = real[index] ** 2 + imaginary[index] ** 2
            elif index != first:
                powers[index] = measured[index] = 0
    return PositionBaseline(tuple(real), tuple(imaginary), tuple(powers), tuple(measured))


def standard_tip_position(
    powers: Sequence[int], first_antenna: int, peak_antenna: int,
    exponent: float, units_per_antenna: float,
) -> tuple[float, int] | None:
    """Evaluate one primary bank of the standard tip position from supplied settings."""
    if len(powers) != 9 or peak_antenna < 0 or first_antenna > peak_antenna:
        return None
    centroid = centroid_3pt_power(powers, peak_antenna - first_antenna, peak_antenna, _f32(exponent))
    if centroid < 0.0:
        return None
    return centroid, scale_pen_antenna_centroid(centroid, units_per_antenna)


@dataclass(frozen=True)
class PositionEvidence:
    """Prepared detection flags for a single antenna bank."""

    primary_present: bool = False
    primary_rejected: bool = False
    secondary_present: bool = False
    secondary_rejected: bool = False
    refresh_hold: bool = False
    keep_secondary: bool = False

    @property
    def valid_primary(self) -> bool:
        return self.primary_present and not self.primary_rejected


@dataclass
class PositionTracking:
    """Carry native position evidence across prepared windows."""

    hold: tuple[int, int] = (0, 0)
    cycle_armed: bool = False

    def reset(self) -> None:
        self.hold = (0, 0)
        self.cycle_armed = False

    def update(
        self, banks: tuple[PositionEvidence, PositionEvidence], window_state: int,
        *, cycle: int | None = None,
    ) -> tuple[PositionEvidence, PositionEvidence]:
        if window_state not in (1, 2):
            return banks
        if cycle == 1:
            self.cycle_armed = True
        elif cycle in (2, 3) and self.cycle_armed:
            self.reset()

        updated = []
        remaining = []
        for bank, hold in zip(banks, self.hold):
            if bank.valid_primary or bank.refresh_hold:
                remaining.append(20)
                updated.append(bank)
            elif hold:
                remaining.append(hold - 1)
                updated.append(replace(bank, primary_present=True, primary_rejected=False,
                                       secondary_present=True, secondary_rejected=False))
            else:
                remaining.append(0)
                if bank.keep_secondary:
                    bank = replace(bank, secondary_present=True, secondary_rejected=False)
                updated.append(bank)
        self.hold = remaining[0], remaining[1]
        return updated[0], updated[1]


def select_position_mode(
    receiver_state: int, signal_valid: bool, ring_available: bool, prefer_ring: bool,
    banks: tuple[PositionEvidence, PositionEvidence],
) -> tuple[int, int, int]:
    """Return the centroid tuning mode and the two initial position state codes."""
    if receiver_state in (1, 2):
        mode = 1
        state = 2 if ring_available and (prefer_ring or not any(bank.valid_primary for bank in banks)) else 1
    elif receiver_state in (0, 5):
        mode, state = 0, 4
    else:
        mode, state = 3, 5
    if not signal_valid:
        state = 5
    return mode, state, state


def centroid_5pt_ring_sq(
    amplitudes: Sequence[float], center_idx: int, peak_ant: int
) -> float:
    """5-point squared-amplitude interior ring centroid (0x18002a708)."""
    if center_idx < 2 or center_idx + 2 >= len(amplitudes):
        return -1.0
    sq = [float(a) * float(a) for a in amplitudes]
    base = min(sq[center_idx - 2], sq[center_idx + 2])
    num = 0.0
    den = 0.0
    for offset in range(-2, 3):
        w = sq[center_idx + offset] - base
        num += offset * w
        den += w
    if den == 0.0:
        return -1.0
    return peak_ant + (num / den)


@dataclass(frozen=True)
class RingPosition:
    center: int
    antenna: int
    centroid: float
    measured_fit: bool


def estimate_ring_position(
    search_powers: Sequence[int], corrected_amplitudes: Sequence[float],
    measured_amplitudes: Sequence[float], peak_antenna: int, bounds: tuple[int, int],
    *, allow_edge_fit: bool,
) -> RingPosition:
    """Select the ring center and the appropriate five-sample centroid input."""
    if len(search_powers) != 9 or len(corrected_amplitudes) != 9 or len(measured_amplitudes) != 9:
        raise ValueError("ring position requires nine samples")
    amplitudes = [math.sqrt(power) for power in search_powers]
    score = best_score = amplitudes[0] + amplitudes[1] + amplitudes[2]
    center = 1
    for candidate in range(2, 8):
        score = (score + amplitudes[candidate + 1]) - amplitudes[candidate - 2]
        if score > best_score:
            center, best_score = candidate, score

    antenna = peak_antenna + center - 4
    low, high = bounds
    if low + 2 <= antenna <= high - 2:
        centroid = centroid_5pt_ring_sq(corrected_amplitudes, center, antenna)
        return RingPosition(center, antenna, centroid, False)
    if allow_edge_fit:
        centroid = centroid_5pt_ring_sq(measured_amplitudes, center, antenna & 0xFF)
        return RingPosition(center, antenna, centroid, True)
    return RingPosition(center, antenna, -1.0, False)


def centroid_5pt_sqrt_hover(
    powers: Sequence[int], center_idx: int, peak_ant: int
) -> float:
    """5-point sqrt(P) min-subtracted wide-beam centroid (0x18002a900)."""
    if center_idx < 2 or center_idx + 2 >= len(powers):
        return -1.0
    amps = [math.sqrt(float(powers[center_idx + m])) for m in range(-2, 3)]
    base = min(amps)
    weights = [a - base for a in amps]
    den = sum(weights)
    if den == 0.0:
        return -1.0
    num = sum((peak_ant + m) * weights[m + 2] for m in range(-2, 3))
    return num / den


def estimate_provisional_ring_position(
    ring_powers: tuple[Sequence[int], Sequence[int]], primary_first: tuple[int, int],
) -> tuple[float, float] | None:
    """Estimate both ring axes before the receiver's conditioned position fit."""
    positions = []
    for powers, first in zip(ring_powers, primary_first):
        if len(powers) != 9:
            raise ValueError("expected nine ring powers per bank")
        amplitudes = [int(_f32(math.sqrt(_f32(power)))) for power in powers[2:7]]
        baseline = min(amplitudes)
        weights = [amplitude - baseline for amplitude in amplitudes]
        total = sum(weights)
        if not total:
            return None
        moment = 0.0
        for index, weight in enumerate(weights, 2):
            antenna = ((first + index + 128) & 255) - 128
            moment = _f32(moment + _f32(antenna * weight))
        positions.append(_f32(moment / _f32(total)))
    return positions[0], positions[1]


# ---------------------------------------------------------------------------
# Tilt & Azimuth + HID Cartesian Projection
# ---------------------------------------------------------------------------


def calculate_polar_tilt_azimuth(
    dx_ant: float,
    dy_ant: float,
    model_id: int = 0,
    pitch_x_mm: float = SP11_PITCH_X_MM,
    pitch_y_mm: float = SP11_PITCH_Y_MM,
    flip_x: bool = False,
    flip_y: bool = False,
) -> tuple[int, int]:
    """Compute polar (tilt_centideg [0..8000], azimuth_centideg [0..35999])."""
    inv_l, _, _ = PEN_MODEL_GEOMETRY[pen_model_class(model_id)]
    px_abs = dx_ant * pitch_x_mm
    py_abs = dy_ant * pitch_y_mm
    dist_mm = max(TILT_DIST_MIN_MM, math.hypot(px_abs, py_abs))
    sin_theta = dist_mm * inv_l
    if sin_theta > 1.0:
        tilt_deg = TILT_MAX_DEG
    else:
        tilt_deg = min(TILT_MAX_DEG, max(0.0, math.degrees(math.asin(sin_theta))))
    tilt_cdeg = int(round(tilt_deg * 100.0))

    sign_x = -1.0 if flip_x else 1.0
    sign_y = 1.0 if flip_y else -1.0
    az_deg = math.degrees(math.atan2(sign_y * py_abs, sign_x * px_abs))
    if az_deg < 0.0:
        az_deg += 360.0
    az_cdeg = int(round(az_deg * 100.0)) % 36000
    return tilt_cdeg, az_cdeg


def _standard_azimuth_degrees(x: float, y: float) -> float:
    """Approximate atan2 in the standard ring path with its original precision."""
    pi = _single(math.pi)
    ax, ay = abs(x), abs(y)
    if ax == ay:
        angle = 45.0
    else:
        ratio = _single(min(ax, ay) / max(ax, ay))
        linear = _single(ratio * _single(math.pi / 4.0))
        remainder = _single(ratio * _single(ratio - 1.0))
        radians = linear - remainder * (0.2447 + 0.0663 * ratio)
        degrees = radians * 180.0 / pi
        angle = _single(90.0 - degrees if ay > ax else degrees)
    if x <= 0.0:
        return _single(180.0 + angle if y < 0.0 else 180.0 - angle)
    return angle if y > 0.0 else _single(360.0 - angle)


def calculate_standard_polar_tilt_azimuth(
    dx_ant: float, dy_ant: float, model_id: int = 0,
    pitch_x_mm: float = SP11_PITCH_X_MM, pitch_y_mm: float = SP11_PITCH_Y_MM,
    flip_x: bool = False, flip_y: bool = False,
) -> tuple[int, int]:
    """Calculate the two angles after the standard ring centroid passes validation."""
    inverse_length = _single(PEN_MODEL_GEOMETRY[pen_model_class(model_id)][0])
    x = dx_ant * _single(pitch_x_mm)
    y = dy_ant * _single(pitch_y_mm)
    sin_tilt = max(TILT_DIST_MIN_MM, math.sqrt(x * x + y * y)) * inverse_length
    tilt = (TILT_MAX_DEG if sin_tilt > 1.0
            else min(TILT_MAX_DEG, max(0.0, math.asin(sin_tilt) * (180.0 / math.pi))))
    azimuth = _standard_azimuth_degrees(_single(-x if flip_x else x), _single(y if flip_y else -y))
    return int(tilt * 100.0), int(_single(azimuth * 100.0))


def standard_tilt_from_ring(
    tip: tuple[float, float], rings: tuple[RingPosition, RingPosition],
    ring_powers: tuple[Sequence[int], Sequence[int]],
    bounds: tuple[tuple[int, int], tuple[int, int]], margins: tuple[float, float],
    pitches_mm: tuple[float, float], model_id: int, *, flip_x: bool = False, flip_y: bool = False,
) -> tuple[int, int]:
    """Refit the ring coordinates used for tilt, then apply the receiver's margins."""
    unavailable = (0xFFFF, 0xFFFF)
    if any(abs(ring.center - 4) > 2 for ring in rings):
        return unavailable

    refitted = []
    for ring, powers, (low, high) in zip(rings, ring_powers, bounds):
        center, antenna = ring.center, ring.antenna & 0xFF
        if antenna == high:
            position = centroid_3pt_power(powers, center - 1, antenna - 1)
        elif antenna == low:
            position = centroid_3pt_power(powers, center + 1, antenna + 1)
        elif antenna in (low + 1, high - 1):
            position = centroid_3pt_power(powers, center, antenna)
        else:
            position = centroid_5pt_ring_sq([math.sqrt(power) for power in powers], center, antenna)
        refitted.append(position)

    if -1.0 in refitted:
        return unavailable
    for positions, margin in ((refitted, margins[0]), (tip, margins[1])):
        if all(_f32(low + _f32(margin)) < position < _f32(high - _f32(margin))
               for position, (low, high) in zip(positions, bounds)):
            return calculate_standard_polar_tilt_azimuth(
                refitted[0] - tip[0], refitted[1] - tip[1], model_id, *pitches_mm,
                flip_x=flip_x, flip_y=flip_y,
            )
    return unavailable


def polar_to_cartesian_tilt_centideg(
    tilt_centideg: int,
    azimuth_centideg: int,
    swap_xy: bool = False,
) -> tuple[int, int]:
    """Convert polar (tilt, azimuth) in centidegrees to HID Cartesian XTilt/YTilt."""
    if tilt_centideg == 0xFFFF or azimuth_centideg == 0xFFFF:
        return 0, 0
    clamped = min(tilt_centideg, 8999)
    t = math.tan(_single(clamped / 100.0) * math.pi / 180.0)
    az_hid = _single((36000.0 - azimuth_centideg) / 100.0) * math.pi / 180.0
    sine, cosine = math.sin(az_hid), math.cos(az_hid)
    xt, yt = (cosine, sine) if swap_xy else (sine, cosine)
    return (int((math.atan(xt * t) * 180.0 / math.pi) * 100.0),
            int((math.atan(yt * t) * 180.0 / math.pi) * 100.0))


def enforce_monotonic_scantime(new_scantime: int, last_scantime: int) -> int:
    """Enforce monotonic 16-bit ScanTime with 150-tick backward guard."""
    new_u16 = new_scantime & 0xFFFF
    if new_u16 <= last_scantime and (last_scantime - new_u16) < 150:
        return (last_scantime + 1) & 0xFFFF
    return new_u16


PEN_IN_RANGE = 0x01
PEN_TIP = 0x02
PEN_BARREL = 0x04
PEN_INVERT = 0x08
PEN_ERASER = 0x10


@dataclass(frozen=True)
class PenReceiverSample:
    coordinates: tuple[int, int]
    pressure: int
    polar_tilt: tuple[int, int]
    scan_time: int
    sample_kind: int
    contact_state: int
    button: int
    eraser_switch: int
    status: int


@dataclass(frozen=True)
class PreparedPenSample:
    coordinates: tuple[int, int]
    pressure: int
    polar_tilt: tuple[int, int]
    scan_time: int
    flags: int
    status: int


def prepare_pen_sample(
    sample: PenReceiverSample, previous: PreparedPenSample, report_mode: int = 0,
) -> PreparedPenSample:
    """Build the input to the host report formatter from prepared receiver fields."""
    if sample.sample_kind == 0:
        return replace(previous, pressure=0, polar_tilt=(0, 0), flags=0)

    x, y = sample.coordinates
    contact = sample.contact_state == 1 or (report_mode == 2 and sample.sample_kind != 4)
    flags = PEN_IN_RANGE
    if contact:
        flags |= PEN_ERASER if sample.button == 3 else PEN_TIP
    if sample.button == 2:
        flags |= PEN_BARREL
    elif sample.button == 3 and (sample.eraser_switch == 1 or sample.contact_state == 0):
        flags |= PEN_INVERT
    polar = sample.polar_tilt if sample.contact_state and sample.polar_tilt[0] != 0xFFFF else (0, 0)
    return PreparedPenSample((max(0, x), max(0, y)), sample.pressure if contact else 0, polar,
                             sample.scan_time, flags=flags, status=report_mode or sample.status)


@dataclass(frozen=True)
class PenReport:
    flags: int
    x: int
    y: int
    pressure: int
    x_tilt: int
    y_tilt: int
    scan_time: int

    @property
    def next_scan_time(self) -> int:
        return self.scan_time if self.flags else 0


def prepare_pen_report(
    coordinates: tuple[int, int], pressure: int, polar_tilt: tuple[int, int],
    flags: int, scan_time: int, previous_scan_time: int, *, swap_tilt_axes: bool = False,
    orientation: tuple[bool, bool, bool] | None = None, axis_maxima: tuple[int, int] = (0, 0),
) -> PenReport:
    """Prepare the Windows host pen report fields from an already decoded sample."""
    x, y = coordinates
    if orientation is not None and 0xFFFF not in polar_tilt:
        flip_x, flip_y, swap_position = orientation
        if flip_x:
            x = (axis_maxima[0] - x) & 0xFFFFFFFF
        if flip_y:
            y = (axis_maxima[1] - y) & 0xFFFFFFFF
        if swap_position:
            x, y = y, x
    x_tilt, y_tilt = polar_to_cartesian_tilt_centideg(*polar_tilt, swap_xy=swap_tilt_axes)
    return PenReport(flags, x, y, min(pressure, 4095), x_tilt, y_tilt,
                     enforce_monotonic_scantime(scan_time, previous_scan_time))


# ---------------------------------------------------------------------------
# Pressure: Frequency Interpolation + Hybrid 10-bit Digital Unwrap + Curves
# ---------------------------------------------------------------------------


def select_pressure_bins(
    bin_powers: Sequence[int], valid_mask: int = 0x3F
) -> tuple[int, int] | None:
    """Select two nonzero adjacent bins, preferring the lower bin on ties."""
    if len(bin_powers) != 6 or any(not 0 <= power <= 0xFFFFFFFF for power in bin_powers):
        raise ValueError("expected six unsigned 32-bit bin powers")
    enabled = [index for index in range(6) if (valid_mask >> index) & 1]
    if not enabled:
        return None
    peak = max(enabled, key=bin_powers.__getitem__)
    neighbors = [index for index in enabled if abs(index - peak) == 1]
    if not neighbors:
        return None
    adjacent = max(neighbors, key=bin_powers.__getitem__)
    if not bin_powers[peak] or not bin_powers[adjacent]:
        return None
    return peak, adjacent


def _f32(value: float) -> float:
    return struct.unpack("<f", struct.pack("<f", value))[0]


@dataclass(frozen=True)
class PressureBank:
    index: int
    peak_bin: int = 0


def estimate_pressure_bank(
    bin_powers: Sequence[int], valid_mask: int = 0x3F, *, previous_index: int = 0
) -> PressureBank:
    """Estimate pressure and retain the peak bin for the bank agreement check."""
    pair = select_pressure_bins(bin_powers, valid_mask)
    if pair is None:
        return PressureBank(previous_index)
    base_bin, norm_mode, c0, c1, c2, c3 = PRESSURE_FREQ_TABLE[pair]
    num = 0.0
    den = 0.0
    for j, coefficient in enumerate((c0, c1, c2)):
        if not coefficient:
            continue
        power = _f32(bin_powers[base_bin + j])
        magnitude = _f32(math.sqrt(power))
        num = _f32(math.fma(coefficient, magnitude, num))
        den = _f32(den + (power if norm_mode == 2 else magnitude))
    if norm_mode == 2:
        den = _f32(math.sqrt(den))
    if not den:
        return PressureBank(1, pair[0])
    frequency_denominator = _f32(math.fma(c3, den, num))
    if not frequency_denominator:
        return PressureBank(256, pair[0])
    ratio = _f32(den / frequency_denominator)
    raw_index = _f32(math.fma(ratio, PRESSURE_F1, -PRESSURE_F0))
    return PressureBank(max(1, min(256, int(raw_index + 0.5))), pair[0])


def calculate_coarse_pressure_index(
    bin_powers: Sequence[int], valid_mask: int = 0x3F, *, previous_index: int = 0
) -> int:
    """Interpolate a six-bin DFT window, or reuse this bank's cached index."""
    return estimate_pressure_bank(bin_powers, valid_mask, previous_index=previous_index).index


def select_pressure_refinement(
    bank0: PressureBank | None, bank1: PressureBank | None, *, digital_only: bool = False,
) -> tuple[int, int | None]:
    """Return the coarse index and the shared bin for digital refinement, if requested."""
    if digital_only:
        return 0, 6 if bank0 is not None and bank1 is not None else None
    if bank0 is None:
        return (bank1.index if bank1 is not None else 0), None
    if bank1 is None:
        return bank0.index, None
    difference = abs(bank0.peak_bin - bank1.peak_bin)
    if difference > 1:
        return 0, None
    return bank0.index, bank0.peak_bin if difference == 0 and bank0.index else None


def combine_hybrid_pressure_10bit(
    coarse_1_to_256: int,
    bits: Sequence[int],
    bit_valid: Sequence[bool] | None = None,
    digital_only_6bit: bool = False,
    *,
    digital_window_present: bool = True,
) -> int:
    """Refine coarse pressure before final scaling or clipping for HID."""
    if len(bits) != 6:
        raise ValueError("expected 6 digital pressure bits")
    valid = [True] * 6 if bit_valid is None else list(bit_valid)
    if len(valid) != 6:
        raise ValueError("expected six digital confidence flags")
    if digital_only_6bit:
        if not digital_window_present:
            return 0
        if not all(valid):
            return 0xFFFF
        val = 0
        for i in range(6):
            val |= (bits[i] & 1) << (9 - i)
        return val

    lsb = ((bits[4] & 1) << 1) | (bits[5] & 1)
    coarse = coarse_1_to_256
    if not any(valid[:3]):
        return (coarse << 2) | lsb

    fine = 0
    for index in range(4):
        shift = 3 - index
        if not valid[index]:
            fine |= 1 << shift
            break
        fine |= (bits[index] & 1) << shift
    if coarse == 256:
        if fine == 15 and lsb == 3:
            return 1024
        coarse = 255

    high = coarse & 0xE0
    candidates = (high + fine, (high ^ 0x10) + fine)
    candidate = min(candidates, key=lambda value: abs(value - coarse))
    if candidate - coarse > 7:
        candidate = candidate - 16 if candidate >= 16 else coarse
    elif candidate - coarse < -7:
        candidate += 16
    return (candidate << 2) | lsb


def pressure_symbol_confidence(strengths: Sequence[int], threshold: float) -> list[bool]:
    """Compare binary32 correlation magnitudes with the rounded square root."""
    threshold = _f32(threshold)
    cutoff = _f32(math.sqrt(threshold)) if threshold >= 0 else math.nan
    return [_f32(abs(value)) > cutoff for value in strengths]


def apply_pressure_curve(
    pressure: float,
    curve_type: int,
    a: int = 1,
    b: int = 0,
    c: int = 0,
    d: int = 1,
) -> float:
    """Apply user-defined pressure curve (0=identity, 1=linear, 2=rational)."""
    pressure = _f32(pressure)
    if curve_type == 1:
        return _f32(math.fma(a, pressure, b))
    if curve_type == 2:
        denom = int(_f32(math.fma(c, pressure, d)))
        if denom == 0:
            return 1023.0
        val = _f32(_f32(math.fma(a, pressure, b)) / _f32(denom))
        return float(min(0xFFFFFFFF, int(max(0.0, val))) & 0xFFFF)
    return pressure


def scale_pressure_internal(
    raw: int,
    curve: tuple[int, int, int, int, int] = (0, 1, 0, 0, 1),
    *,
    factory_curve: tuple[tuple[float, ...], tuple[float, ...]] | None = None,
) -> int:
    """Apply Windows' internal 0..4096 scaling, preserving its invalid sentinel.

    The factory polynomials are in increasing degree order and supplied by the
    caller when a custom curve is active. The final HID formatter clips again.
    """
    if raw == 0xFFFF:
        return raw
    if not 0 <= raw < 0x8000:
        raise ValueError("pressure is outside the signed receiver input range")
    if curve[0] == 0:
        return min(4096, raw * 4)
    if factory_curve is None or any(len(poly) != 5 for poly in factory_curve):
        raise ValueError("a custom pressure curve requires both factory polynomials")
    polynomial = factory_curve[0] if raw < 512 else factory_curve[1]
    constant, linear, *higher = polynomial
    power = float(raw)
    estimate = _f32(math.fma(power, linear, constant))
    for factor in higher:
        power = _f32(power * raw)
        estimate = _f32(math.fma(power, factor, estimate))
    scaled = _f32(min(1024.0, apply_pressure_curve(estimate, *curve)) * 4)
    return max(0, int(scaled + 0.5))


# ---------------------------------------------------------------------------
# Digital Downlink: De-Interleave, Extended Hamming(16,11), ITU-T CRC-4
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FskTone:
    """One selected DFT row for frequency-shift keying."""

    first_antenna: int
    real: Sequence[int]
    imaginary: Sequence[int]

    def __post_init__(self) -> None:
        if len(self.real) != 9 or len(self.imaginary) != 9:
            raise ValueError("a DFT tone needs nine complex samples")

    def power_at(self, offset: int) -> int:
        return self.real[offset] ** 2 + self.imaginary[offset] ** 2


def signed_32(value: int) -> int:
    return (value + 2**31) % 2**32 - 2**31


def _single(value: float) -> float:
    return struct.unpack("<f", struct.pack("<f", value))[0]


@dataclass(frozen=True)
class FskReference:
    bank: int
    carrier: int
    antenna: int
    divisors: tuple[int, int]


def select_fsk_reference(
    powers: tuple[tuple[int, int], tuple[int, int]],
    amplitudes: tuple[tuple[int, int], tuple[int, int]],
    peak_antennas: tuple[tuple[int, int], tuple[int, int]],
    floors: tuple[tuple[int, int], tuple[int, int]],
    *, allowed_banks: tuple[bool, bool] = (True, True),
) -> FskReference | None:
    """Choose the reference antenna from two prepared carriers in each bank."""
    best_score = 0.0
    reference = None
    for bank, allowed in enumerate(allowed_banks):
        if not allowed:
            continue
        amp0, amp1 = amplitudes[bank]
        divisors = (((2 * amp0**2) & 0xFFFFFFFF) // 9, ((2 * amp1**2) & 0xFFFFFFFF) // 9)
        for carrier, power in enumerate(powers[bank]):
            if power <= floors[bank][carrier]:
                continue
            score = _single(_single(power) / _single(divisors[carrier] + 1))
            if score > best_score:
                best_score = score
                reference = FskReference(bank, carrier, peak_antennas[bank][carrier], divisors)
    return reference


def fsk_symbol_strength(
    zero_tone: FskTone | None, one_tone: FskTone | None, antenna: int, *,
    origin_tone: Literal[0, 1], divisors: tuple[int, int], power_minima: tuple[int, int],
    lone_power_scale: int, reference_floor: int = 0,
) -> int:
    """Return the signed strength for a prepared pair of DFT carriers.

    A positive strength decodes to one, a negative one to zero. The caller
    selects the carriers, tuning parameters and reference antenna for a symbol.
    """
    origin = zero_tone
    if origin is None or (origin_tone == 1 and one_tone is not None):
        origin = one_tone
    if origin is None:
        return 0
    offset = (antenna - origin.first_antenna) & 0xFF
    if offset >= 9:
        return 0

    if zero_tone is None or one_tone is None:
        index = int(zero_tone is None)
        power = origin.power_at(offset)
        threshold = (lone_power_scale * divisors[index]) & 0xFFFFFFFF
        bit = index if power > threshold else 1 - index
        return 48879 if bit else -48879

    zero_power, one_power = zero_tone.power_at(offset), one_tone.power_at(offset)
    if zero_power < power_minima[0] and one_power < power_minima[1]:
        return 0
    zero_divisor, one_divisor = divisors
    if one_power < reference_floor:
        strength = -(zero_power // zero_divisor) if zero_divisor else 0
    elif zero_divisor and one_divisor:
        strength = one_power // one_divisor - zero_power // zero_divisor
    else:
        return 0
    return signed_32(strength)


def decode_pressure_fsk(
    banks: tuple[Sequence[FskTone], Sequence[FskTone]],
    reference_peaks: tuple[tuple[int, int], tuple[int, int]],
    carriers: Sequence[tuple[int | None, int | None]],
    reference_powers: Sequence[int],
    reference_amplitudes: Sequence[int],
    reference_thresholds: Sequence[int],
    *,
    gain: int,
    lone_power_scale: int,
) -> tuple[list[int], list[int]] | None:
    """Decode an OLED role-5 window in FSK mode with explicit thresholds and both banks usable."""
    if (any(len(bank) != 16 for bank in banks) or len(carriers) != 6
            or len(reference_powers) != 32 or len(reference_amplitudes) != 32
            or len(reference_thresholds) != 8):
        raise ValueError("invalid OLED pressure window dimensions")
    if any(row is not None and not 0 <= row < 16 for pair in carriers for row in pair):
        raise ValueError("pressure carrier row is outside the DFT bank")
    first, second = carriers[0]
    if first is None or second is None or any(value in (0, 0xFFFF) for value in reference_thresholds[:4]):
        return None

    floors = tuple(tuple(2 * gain * value for value in reference_thresholds[start:start + 2])
                   for start in (0, 2))
    powers = tuple((reference_powers[start + first], reference_powers[start + second]) for start in (0, 16))
    amplitudes = tuple((reference_amplitudes[start + first], reference_amplitudes[start + second])
                       for start in (0, 16))
    reference = select_fsk_reference(powers, amplitudes, reference_peaks, floors)
    if reference is None:
        return None

    bank = banks[reference.bank]
    strengths = [
        fsk_symbol_strength(
            bank[zero] if zero is not None else None,
            bank[one] if one is not None else None,
            reference.antenna, origin_tone=reference.carrier, divisors=reference.divisors,
            power_minima=floors[reference.bank], lone_power_scale=lone_power_scale,
        )
        for zero, one in carriers
    ]
    return [int(strength > 0) for strength in strengths], strengths


def coherent_carrier_strength(
    zero_tone: FskTone, one_tone: FskTone, center: int, *,
    thresholds: tuple[int, int], radius: int, reference_tone: Literal[0, 1],
    blocked_antennas: Iterable[int] = (),
) -> int | None:
    """Score a selected pair by summing the complex samples before squaring.

    Return None if the requested neighbourhood extends beyond the end of the
    nine-sample DFT row. Windows' adjacent-row behaviour is outside this helper.
    """
    if not 0 <= center < 9 or radius < 0:
        raise ValueError("invalid centre or radius for a DFT row")
    if center + radius >= 9:
        return None
    tones = zero_tone, one_tone
    reference = tones[reference_tone]
    quarter_power = reference.power_at(center) // 4
    blocked = set(blocked_antennas)
    samples = [index for index in range(max(0, center - radius), center + radius + 1)
               if reference.first_antenna + index not in blocked
               and (index == center or reference.power_at(index) > quarter_power)]
    estimates = []
    for tone, level in zip(tones, thresholds):
        real = sum(tone.real[index] for index in samples)
        imaginary = sum(tone.imaginary[index] for index in samples)
        power = signed_32(real * real + imaginary * imaginary)
        magnitude = abs(power) // (2 * len(samples) * level + 1)
        estimates.append(-magnitude if power < 0 else magnitude)
    return signed_32(estimates[1] - estimates[0])


def normalised_carrier_strength(
    zero_power: int, one_power: int, thresholds: tuple[int, int], scale: int
) -> int:
    """Score two selected carriers at one antenna, normalised by the opposing tone."""
    zero_threshold, one_threshold = thresholds
    difference = signed_32(one_power // (2 * one_threshold) - zero_power // (2 * zero_threshold))
    other_power, other_threshold = ((zero_power, zero_threshold) if difference > 0
                                    else (one_power, one_threshold))
    if scale == 0:
        return 0
    denominator = _single(_single(other_power) / _single(other_threshold * scale))
    if denominator == 0.0:
        if difference == 0:
            return 0
        return 2**31 - 1 if difference > 0 else -(2**31)
    quotient = _single(_single(difference) / denominator)
    return int(min(2**31 - 1, max(-(2**31), quotient)))


def deinterleave_downlink_windows(
    win6_bits: Sequence[int], win7_bits: Sequence[int]
) -> list[int]:
    """Assemble 16-bit codeword word[0..15] from WindowType 6 and 7 (8 bits each)."""
    if len(win6_bits) != 8 or len(win7_bits) != 8:
        raise ValueError("each downlink half-window must contain 8 bits")
    word = [0] * 16
    for i in range(4):
        word[15 - i] = win6_bits[i] & 1
        word[7 - i] = win6_bits[4 + i] & 1
        word[11 - i] = win7_bits[i] & 1
        word[3 - i] = win7_bits[4 + i] & 1
    return word


def count_weak_downlink_bits(
    word: Sequence[int], strengths: Sequence[int], one_power: int, zero_power: int
) -> tuple[int, int]:
    """Count weak bits in the whole word and in indices 8 through 15."""
    if len(word) != 16 or len(strengths) != 16:
        raise ValueError("a downlink word needs 16 bits and 16 strengths")
    thresholds = math.isqrt(zero_power), math.isqrt(one_power)
    weak = [strength == -(2**31) or abs(strength) < thresholds[bit & 1]
            for bit, strength in zip(word, strengths)]
    return sum(weak), sum(weak[8:])


def classify_downlink_word(
    word: Sequence[int], strengths: Sequence[int], one_power: int, zero_power: int
) -> Literal["full", "upper", "invalid"]:
    """Classify which part of a downlink word is usable for message dispatch."""
    weak, upper_weak = count_weak_downlink_bits(word, strengths, one_power, zero_power)
    if weak <= 3 and verify_hamming16_11_odd(word, require_overall=False):
        return "full"
    if upper_weak == 0 and (weak > 3 or sum(word[8:]) % 2 == 1):
        return "upper"
    return "invalid"


def encode_hamming16_11_odd(msg_type: int, payload_bits: Sequence[int]) -> list[int]:
    """Construct a valid odd-parity Extended Hamming(16,11) codeword word[0..15]."""
    if not (0 <= msg_type <= 31) or len(payload_bits) != 6:
        raise ValueError("invalid msg_type or payload_bits")
    word = [0] * 16
    # Message type in word[11..15] (LSB at word[11])
    for i in range(5):
        word[11 + i] = (msg_type >> i) & 1
    # Reversed 6-bit payload in word[10, 9, 7, 6, 5, 4]
    payload_positions = (10, 9, 7, 6, 5, 4)
    for idx, wpos in enumerate(payload_positions):
        word[wpos] = payload_bits[idx] & 1

    # Map data bits into Hamming positions h[0..15]
    h = [0] * 16
    for src, dst in zip((4, 5, 6, 7, 9, 10, 11, 12, 13, 14, 15),
                        (2, 4, 5, 6, 8, 9, 10, 11, 12, 13, 14)):
        h[dst] = word[src]

    # Compute odd-parity bits p1(h[0]), p2(h[1]), p4(h[3]), p8(h[7]), p0(h[15])
    h[0] = 1 ^ h[2] ^ h[4] ^ h[6] ^ h[8] ^ h[10] ^ h[12] ^ h[14]
    h[1] = 1 ^ h[2] ^ h[5] ^ h[6] ^ h[9] ^ h[10] ^ h[13] ^ h[14]
    h[3] = 1 ^ h[4] ^ h[5] ^ h[6] ^ h[11] ^ h[12] ^ h[13] ^ h[14]
    h[7] = 1 ^ h[8] ^ h[9] ^ h[10] ^ h[11] ^ h[12] ^ h[13] ^ h[14]
    h[15] = 1
    for i in range(15):
        h[15] ^= h[i]

    word[0] = h[15]
    word[1] = h[0]
    word[2] = h[1]
    word[3] = h[3]
    word[8] = h[7]
    return word


def verify_hamming16_11_odd(word: Sequence[int], *, require_overall: bool = True) -> bool:
    """Verify odd Hamming parity. Windows records overall parity for diagnostics."""
    if len(word) != 16:
        return False
    h = [0] * 16
    h[15] = word[0] & 1
    h[0] = word[1] & 1
    h[1] = word[2] & 1
    h[3] = word[3] & 1
    h[7] = word[8] & 1
    for src, dst in zip((4, 5, 6, 7, 9, 10, 11, 12, 13, 14, 15),
                        (2, 4, 5, 6, 8, 9, 10, 11, 12, 13, 14)):
        h[dst] = word[src] & 1

    s1 = 1
    s2 = 1
    s4 = 1
    s8 = 1
    s_all = 1
    for idx in range(16):
        bit = h[idx]
        s_all ^= bit
        if idx < 15:
            pos1 = idx + 1
            if pos1 & 1:
                s1 ^= bit
            if pos1 & 2:
                s2 ^= bit
            if pos1 & 4:
                s4 ^= bit
            if pos1 & 8:
                s8 ^= bit
    return (s1 | s2 | s4 | s8) == 0 and (not require_overall or s_all == 0)


def parse_digital_word(word: Sequence[int]) -> tuple[int, list[int]]:
    """Extract (msg_type [0..31], payload_bits[0..5]) from verified 16-bit word."""
    msg_type = 0
    for i in range(5):
        msg_type |= (word[11 + i] & 1) << i
    payload = [word[p] & 1 for p in (10, 9, 7, 6, 5, 4)]
    return msg_type, payload


def compute_crc4_itut(data_32_bits: Sequence[int]) -> list[int]:
    """Compute 4-bit ITU-T CRC-4 (x^4 + x + 1, init 0) over 32 bits (0x180021678)."""
    if len(data_32_bits) != 32:
        raise ValueError("CRC-4 expects 32 data bits")
    r0 = r1 = r2 = r3 = 0
    for b in data_32_bits:
        fb = (b & 1) ^ r3
        r3, r2, r1, r0 = r2, r1, r0 ^ fb, fb
    return [r3, r2, r1, r0]


def check_crc4_itut(bits_36: Sequence[int]) -> bool:
    """Verify 36-bit Pen ID / generic message: bits[0..3] == CRC4(bits[4..35])."""
    if len(bits_36) != 36:
        return False
    return list(bits_36[:4]) == compute_crc4_itut(bits_36[4:])


def decode_buttons_payload(payload_bits: Sequence[int]) -> dict[str, int | bool]:
    """Decode msg_type=0x06 buttons payload (0x180022170)."""
    code = ((payload_bits[0] & 1) << 1) | (payload_bits[1] & 1)
    return {
        "raw_code": code,
        "barrel": code == 2,
        "eraser": code == 1,
        "none": code == 0,
    }


def decode_status_battery(payload_bits: Sequence[int]) -> int | None:
    """Decode msg_type=0x02 status payload -> battery level 1..7 or None."""
    sub = ((payload_bits[0] & 1) << 2) | ((payload_bits[1] & 1) << 1) | (payload_bits[2] & 1)
    if sub != 1:
        return None
    lvl = ((payload_bits[3] & 1) << 2) | ((payload_bits[4] & 1) << 1) | (payload_bits[5] & 1)
    return 5 if lvl == 0 else lvl


def decode_local_id(msg_type: int, payload_bits: Sequence[int]) -> int:
    """Decode msg_type=0x04/0x05 -> 3-bit Local ID (0..7)."""
    return ((msg_type & 1) << 2) | ((payload_bits[0] & 1) << 1) | (payload_bits[1] & 1)


@dataclass
class PenIdAssembler:
    """Reassemble a CRC-protected 32-bit pen ID from six payloads and a marker."""

    chunks: list[int] = field(default_factory=list)
    marker_offset: int | None = None
    last_cycle: int = 0
    last_button_cycle: int = 0

    def reset(self) -> None:
        self.chunks.clear()
        self.marker_offset = None
        self.last_cycle = 0

    def feed(self, msg_type: int, payload_bits: Sequence[int], cycle: int) -> int | None:
        if msg_type == 0x06:
            self.last_button_cycle = cycle
            return None
        if msg_type == 0x17:
            if self.marker_offset is None:
                self.marker_offset = len(self.chunks)
                self.last_cycle = cycle
            else:
                self.reset()
            return None
        if msg_type != 0x16:
            return None
        if len(payload_bits) != 6:
            self.reset()
            return None
        if self.chunks and cycle not in (
            (self.last_cycle + 1) & 0xFFFFFFFF,
            (self.last_button_cycle + 1) & 0xFFFFFFFF,
        ):
            self.reset()
            return None
        self.chunks.extend(b & 1 for b in payload_bits)
        self.last_cycle = cycle
        if len(self.chunks) < 36:
            return None
        start = self.marker_offset
        bits = [] if start is None else self.chunks[start:] + self.chunks[:start]
        self.reset()
        if not check_crc4_itut(bits):
            return None
        pen_id = 0
        for b in bits[4:]:
            pen_id = (pen_id << 1) | b
        return pen_id


# ---------------------------------------------------------------------------
# Pen-Aware Azimuth-Sector Radial Palm Rejection
# ---------------------------------------------------------------------------


def is_touch_in_pen_palm_sector(
    pen_x_mm: float,
    pen_y_mm: float,
    blob_x_mm: float,
    blob_y_mm: float,
    tilt_centideg: int,
    azimuth_centideg: int,
    span_left_deg: int = 70,
    span_right_deg: int = 70,
    max_radius_mm: float = 140.0,
    fallback_orient_deg: int = 0,
    left_handed: bool = False,
) -> bool:
    """Return True if a touch blob falls inside the pen's trailing-hand wedge."""
    dx = blob_x_mm - pen_x_mm
    dy = blob_y_mm - pen_y_mm
    dist = math.hypot(dx, dy)
    if dist > max_radius_mm:
        return False

    if tilt_centideg > 0 and azimuth_centideg != 0xFFFF:
        az = azimuth_centideg // 100
        start = (az - span_left_deg) % 360
        end = (az + span_right_deg) % 360
    else:
        base = fallback_orient_deg + (90 if left_handed else 0)
        start = (base - span_left_deg) % 360
        end = (base + span_right_deg) % 360

    theta = int(math.degrees(math.atan2(dy, dx))) % 360
    rel_theta = (theta - start) % 360
    rel_end = (end - start) % 360
    return rel_theta <= rel_end


if __name__ == "__main__":
    print("SP11 MPP 2.6 Hasta offline prototype module (run tests/test_pen_hasta_prototype.py)")
