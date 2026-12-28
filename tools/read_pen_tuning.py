#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Read the carrier map and verified pen tuning fields from a local OLED Windows DLL."""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path
import struct
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.check_pen_pressure_oracle import DLL_SHA256
from tools.extract_windows_classifier import PROJECT_CONFIG_OFFSET, find_project_blob
from tools.pen_hasta_prototype import PEN_MODEL_GEOMETRY, single_panel_position_scales

PROJECT = 0x0C83
TUNING_OFFSET = 0x20F0
TUNING_LENGTH = 298
POSITION_RECEIVER_CONFIG = 0x2224
POSITION_MODEL_STRIDE = 300
POSITION_EDGE_GAINS = 0x5D0
POSITION_EDGE_THRESHOLDS = 0x5A0
PEN_LIFECYCLE_TIMING = 0x708
PEN_LIFECYCLE_MOTION = 0x710
PEN_BORDER_OFFSET_ENABLE = 0x6D5
PEN_FILTER_BASE = 0x490
PEN_BOUNDS_MARGIN = 0x71C
PEN_CONTROL_TUNING = 0x6DC
PEN_PRESSURE_THRESHOLD = 0x6E0
PEN_PHYSICAL_MINIMUM_POWER = 0x570
PEN_BUTTON_THRESHOLDS = 0x2CA0
PEN_MOTION_NAMES = ("initial_radius", "base_radius", "speed_gain")
PEN_LIFECYCLE_NAMES = ("ink_loss", "hover_loss", "alternate_loss", "suspension", "alternate_suspension")
ROLE_TABLES = {0: (0xEC, 1), 1: (0xB4, 2), 2: (0xD0, 2), 4: (0x04, 8), 5: (0x68, 6)}
TUNING_FIELDS = {
    "fsk_power_gain": 248,
    "normalised_score_scale": 253,
    "correlation_power_gain": 254,
    "reference_floor_scale": 292,
    "normalised_reference_divisor_scale": 293,
    "coherent_radius_alternate": 294,
    "coherent_radius_default": 295,
    "single_carrier_floor_scale": 297,
}


def _read_project_fields(dll: Path, start: int, length: int) -> bytes:
    image = dll.read_bytes()
    if sha256(image).hexdigest() != DLL_SHA256:
        raise ValueError("expected the reviewed TouchPenProcessor0C83.dll v26.6.139.0")
    offset, size = find_project_blob(image, PROJECT)
    end = start + length
    if end > size:
        raise ValueError("the project block does not contain the pen tuning fields")
    return image[offset + start:offset + end]


def read_pen_tuning(dll: Path) -> bytes:
    return _read_project_fields(dll, TUNING_OFFSET, TUNING_LENGTH)


def read_pen_lifecycle_timing(dll: Path) -> tuple[int, ...]:
    return tuple(_read_project_fields(dll, PEN_LIFECYCLE_TIMING, len(PEN_LIFECYCLE_NAMES)))


def read_pen_motion_tuning(dll: Path) -> tuple[int, int, int]:
    return struct.unpack("<HHI", _read_project_fields(dll, PEN_LIFECYCLE_MOTION, 8))


def read_pen_control_tuning(dll: Path) -> tuple[int, int]:
    return struct.unpack("<BB", _read_project_fields(dll, PEN_CONTROL_TUNING, 2))


def read_pen_physical_minimum_power(dll: Path) -> int:
    return int.from_bytes(_read_project_fields(dll, PEN_PHYSICAL_MINIMUM_POWER, 4), "little")


def read_pen_pressure_threshold(dll: Path) -> int:
    return int.from_bytes(_read_project_fields(dll, PEN_PRESSURE_THRESHOLD, 4), "little")


def read_pen_button_thresholds(dll: Path) -> tuple[int, int]:
    return struct.unpack("<HH", _read_project_fields(dll, PEN_BUTTON_THRESHOLDS, 4))


def standard_edge_fit_tuning(
    config: bytes, model_class: int = 0,
) -> tuple[tuple[tuple[tuple[int, int], tuple[int, int]], ...], tuple[int, int]]:
    """Read binary32 edge-antenna (slope, intercept) coefficients and min amplitudes."""
    if not 0 <= model_class < 4 or len(config) < (model_class + 1) * POSITION_MODEL_STRIDE:
        raise ValueError("incomplete standard pen model edge tuning")
    base = model_class * POSITION_MODEL_STRIDE
    scale, = struct.unpack_from("<I", config, base + 4)
    thresh0, thresh1 = struct.unpack_from("<2f", config, base + 16)
    min_amp = tuple(struct.unpack("<I", struct.pack("<f", float(scale) * t))[0]
                    for t in (thresh0, thresh1))
    raw = struct.unpack_from("<8I", config, base + 32)
    coeffs = (
        ((raw[0], raw[1]), (raw[2], raw[3])),
        ((raw[4], raw[5]), (raw[6], raw[7])),
    )
    return coeffs, (min_amp[0], min_amp[1])


def read_position_tail_threshold(dll: Path) -> int:
    """Read the OLED tail-amplitude interference threshold (0 if disabled)."""
    enabled = _read_project_fields(dll, POSITION_RECEIVER_CONFIG + 2573, 1)[0]
    if not enabled:
        return 0
    return struct.unpack("<I", _read_project_fields(dll, POSITION_RECEIVER_CONFIG + 0x86C, 4))[0]


def read_pen_bounds_margin(dll: Path) -> int:
    """Read the out-of-bounds logical margin from the OLED project."""
    return struct.unpack("<I", _read_project_fields(dll, PEN_BOUNDS_MARGIN, 4))[0]


def read_pen_filter_tuning(dll: Path) -> dict[str, object]:
    """Read native FilterManager tuning fields from the OLED project."""
    raw = _read_project_fields(dll, PEN_FILTER_BASE, 748)
    bands = []
    for i in range(4):
        j_sq, alpha_bits, denom_bits = struct.unpack_from("<3I", raw, 660 + i * 12)
        bands.append((j_sq, alpha_bits, denom_bits))
    noise_alpha, = struct.unpack_from("<I", raw, 296)
    fast_move_enable = raw[304]
    low_hover_alpha, = struct.unpack_from("<I", raw, 368)
    tilt_offset_alpha, pressure_alpha, ink_mode2_alpha, fit_change_cap = struct.unpack_from("<4I", raw, 712)
    pressure_db, tilt_db, az_db = struct.unpack_from("<3H", raw, 728)
    fit_change_frames = raw[734]
    edge_alpha_cap, = struct.unpack_from("<I", raw, 736)
    return {
        "bands": tuple(bands),
        "noise_alpha": noise_alpha,
        "low_hover_alpha": low_hover_alpha,
        "tilt_offset_alpha": tilt_offset_alpha,
        "pressure_alpha": pressure_alpha,
        "ink_mode2_alpha_base": ink_mode2_alpha,
        "fit_change_alpha_cap": fit_change_cap,
        "edge_alpha_cap": edge_alpha_cap,
        "pressure_deadband": pressure_db,
        "tilt_deadband": tilt_db,
        "azimuth_deadband": az_db,
        "jitter_lock_frames": 10,
        "fit_change_frames": fit_change_frames,
        "fast_move_enable": fast_move_enable,
        "jitter_lock_enable": 1,
        "enabled": 1,
    }


def read_pen_predictor_tuning(dll: Path) -> dict[str, object]:
    """Read native PenPredictor edge tuning fields from the OLED project."""
    raw = _read_project_fields(dll, PEN_FILTER_BASE + 600, 32)
    entry_dist = struct.unpack_from("<5h", raw, 4)
    clip_outside, clip_inner = struct.unpack_from("<hH", raw, 14)
    exit_margin_0, exit_speed_0, exit_margin_1, exit_speed_1 = struct.unpack_from("<4H", raw, 18)
    entry_scale, = struct.unpack_from("<H", raw, 26)
    enabled = raw[28]
    return {
        "entry_dist": entry_dist,
        "clip_outside_margin": clip_outside,
        "clip_inner_margin": clip_inner,
        "exit_margin": (exit_margin_0, exit_margin_1),
        "exit_speed": (exit_speed_0, exit_speed_1),
        "entry_scale": entry_scale,
        "enabled": enabled,
    }


def read_pen_palm_tuning(dll: Path) -> dict[str, int]:
    """Read native pen-driven palm rejection fields from the OLED project."""
    raw = _read_project_fields(dll, PROJECT_CONFIG_OFFSET + 3678, 60)
    near_tip_dist_sq = raw[0]
    spans = struct.unpack_from("<6H", raw, 3718 - 3678)
    radial_en, border_en, adaptive_en = raw[3733 - 3678 : 3736 - 3678]
    return {
        "left_span_left": spans[0],
        "left_span_right": spans[1],
        "right_span_left": spans[2],
        "right_span_right": spans[3],
        "fallback_start": spans[4],
        "fallback_end": spans[5],
        "near_tip_dist_sq": near_tip_dist_sq,
        "radial_enable": radial_en,
        "border_enable": border_en,
        "adaptive_enable": adaptive_en,
    }


def position_outer_span(config: bytes) -> tuple[int, int]:
    """Read the outer logical span (x_span, y_span) used by the report normalizer."""
    panel = _position_panel_offset(config)
    outer1, outer0 = struct.unpack_from("<2I", config, panel + 92)
    return (outer0, outer1)


def position_border_offset(config: bytes) -> tuple[int, int]:
    """Resolve the native logical border offset added before bounds validation."""
    panel = _position_panel_offset(config)
    if not config[PEN_BORDER_OFFSET_ENABLE]:
        return (0, 0)
    extent1, extent0 = struct.unpack_from("<2I", config, panel + 84)
    outer1, outer0 = struct.unpack_from("<2I", config, panel + 92)
    return ((outer0 - extent0) // 2, (outer1 - extent1) // 2)


def button_profile_header(dll: Path, tuning: bytes) -> str:
    pairs = carrier_pairs(tuning, 4)
    if len(pairs) != 8 or any(row is None or row >= 16 for pair in pairs for row in pair):
        raise ValueError("expected eight paired carriers in the reviewed button project")
    pressure_pairs = carrier_pairs(tuning, 5)
    if len(pressure_pairs) != 6 or any(
        row is not None and row >= 16 for pair in pressure_pairs for row in pair
    ):
        raise ValueError("expected six pressure carriers in the reviewed OLED project")
    one, zero = read_pen_button_thresholds(dll)
    minimum_power = read_pen_physical_minimum_power(dll)
    primary, secondary = read_pen_control_tuning(dll)
    pressure_threshold = read_pen_pressure_threshold(dll)
    gain = tuning[TUNING_FIELDS["fsk_power_gain"]]
    quiet_scale = tuning[249]
    single_scale = tuning[TUNING_FIELDS["single_carrier_floor_scale"]]
    coherent_sum_gain = tuning[250]
    norm_scale = tuning[TUNING_FIELDS["normalised_score_scale"]]
    corr_gain = tuning[TUNING_FIELDS["correlation_power_gain"]]
    coh_radius = tuning[TUNING_FIELDS["coherent_radius_default"]]
    coh_radius_alt = tuning[TUNING_FIELDS["coherent_radius_alternate"]]

    receiver = read_position_receiver_config(dll)
    panel = read_position_panel_config(dll)
    geometry = position_panel_geometry(panel)
    report_geom = position_report_geometry(panel)
    scales = geometry.scales()
    scale_bits = struct.unpack("<2I", struct.pack("<2f", *scales))
    pitch_bits = struct.unpack("<2I", struct.pack("<2f", *(x / 100 for x in scales)))
    ring_margin, tip_margin = struct.unpack("<2I", struct.pack("<2f", *standard_tilt_margins(receiver)))
    inv_len_bits, = struct.unpack("<I", struct.pack("<f", PEN_MODEL_GEOMETRY[0][0]))
    exponents = [struct.unpack("<2I", struct.pack("<2f", *mode))
                 for mode in standard_position_exponents(receiver, 0)]
    upper_edge, lower_edge = read_position_edge_thresholds(dll)
    edge_gains = read_position_edge_gains(dll)[:3]
    edge_gain_bits = tuple(
        tuple(struct.unpack("<2I", struct.pack("<2f", *pair)) for pair in banks)
        for banks in edge_gains
    )
    prefer_ring = "true" if position_prefers_ring(receiver) else "false"
    flip_x = "true" if report_geom.orientation[0] else "false"
    flip_y = "true" if report_geom.orientation[1] else "false"
    swap_pos = "true" if report_geom.orientation[2] else "false"
    swap_tilt = "true" if report_geom.swap_tilt_axes else "false"
    edge_coeffs, edge_min_amp = standard_edge_fit_tuning(receiver, 0)
    tail_threshold = read_position_tail_threshold(dll)
    lifecycle = read_pen_lifecycle_timing(dll)
    motion = read_pen_motion_tuning(dll)
    border_offset = position_border_offset(panel)
    outer_span = position_outer_span(panel)
    bounds_margin = read_pen_bounds_margin(dll)
    flt = read_pen_filter_tuning(dll)
    pred = read_pen_predictor_tuning(dll)
    palm = read_pen_palm_tuning(dll)

    rows = "\n".join(f"\t\t\t{{ {a}, {b} }}," for a, b in pairs)
    pressure_rows = "\n".join(
        f"\t\t\t\t{{ {0xff if a is None else a}, {0xff if b is None else b} }},"
        for a, b in pressure_pairs
    )
    edge_gain_rows = "\n".join(
        f"\t\t\t\t{{ {{ 0x{m[0][0]:08x}U, 0x{m[0][1]:08x}U }}, {{ 0x{m[1][0]:08x}U, 0x{m[1][1]:08x}U }} }},"
        for m in edge_gain_bits
    )
    filter_band_rows = "\n".join(
        f"\t\t\t\t{{ {b[0]}U, 0x{b[1]:08x}U, 0x{b[2]:08x}U }},"
        for b in flt["bands"]
    )
    pred_dists = ", ".join(str(v) for v in pred["entry_dist"])
    return f"""/* Generated from the local OLED project. */
static const struct g6ts_pen_button_profile g6ts_pen_button_profile = {{
	.fsk = {{
		.carriers = {{
{rows}
		}},
		.gain = {gain},
		.quiet_amplitude_scale = {quiet_scale},
		.coherent_sum_gain = {coherent_sum_gain},
		.normalised_score_scale = {norm_scale},
		.correlation_power_gain = {corr_gain},
		.coherent_radius = {coh_radius},
		.coherent_radius_alt = {coh_radius_alt},
	}},
	.one_power = {one},
	.zero_power = {zero},
	.physical = {{
		.minimum_relative_power = {minimum_power},
		.map = {{
			.primary = {primary},
			.secondary = {secondary},
		}},
	}},
	.pressure = {{
		.fsk = {{
			.carriers = {{
{pressure_rows}
			}},
			.gain = {gain},
			.single_carrier_scale = {single_scale},
			.quiet_amplitude_scale = {quiet_scale},
			.coherent_sum_gain = {coherent_sum_gain},
			.normalised_score_scale = {norm_scale},
			.correlation_power_gain = {corr_gain},
			.coherent_radius = {coh_radius},
			.coherent_radius_alt = {coh_radius_alt},
		}},
		.threshold_bits = 0x{pressure_threshold:08x}U,
	}},
	.position = {{
		.prepare = {{
			.upper_threshold = {upper_edge}U,
			.lower_threshold = {lower_edge}U,
			.edge_gain = {{
{edge_gain_rows}
			}},
			.prefer_ring = {prefer_ring},
		}},
		.edge = {{
			.coeffs = {{
				{{ {{ 0x{edge_coeffs[0][0][0]:08x}U, 0x{edge_coeffs[0][0][1]:08x}U }}, {{ 0x{edge_coeffs[0][1][0]:08x}U, 0x{edge_coeffs[0][1][1]:08x}U }} }},
				{{ {{ 0x{edge_coeffs[1][0][0]:08x}U, 0x{edge_coeffs[1][0][1]:08x}U }}, {{ 0x{edge_coeffs[1][1][0]:08x}U, 0x{edge_coeffs[1][1][1]:08x}U }} }},
			}},
			.min_amplitude = {{ 0x{edge_min_amp[0]:08x}U, 0x{edge_min_amp[1]:08x}U }},
			.tail_amplitude_threshold = {tail_threshold}U,
		}},
		.tilt = {{
			.pitch_mm = {{ 0x{pitch_bits[0]:08x}U, 0x{pitch_bits[1]:08x}U }},
			.inverse_length = 0x{inv_len_bits:08x}U,
			.ring_margin = 0x{ring_margin:08x}U,
			.tip_margin = 0x{tip_margin:08x}U,
			.flip_x = {flip_x},
			.flip_y = {flip_y},
		}},
		.exponents = {{
			{{ 0x{exponents[0][0]:08x}U, 0x{exponents[0][1]:08x}U }},
			{{ 0x{exponents[1][0]:08x}U, 0x{exponents[1][1]:08x}U }},
		}},
		.scales = {{ 0x{scale_bits[0]:08x}U, 0x{scale_bits[1]:08x}U }},
	}},
	.manager = {{
		.lifecycle = {{
			.ink_loss = {lifecycle[0]},
			.hover_loss = {lifecycle[1]},
			.alternate_loss = {lifecycle[2]},
			.suspension = {lifecycle[3]},
			.alternate_suspension = {lifecycle[4]},
		}},
		.motion = {{
			.initial_radius = {motion[0]},
			.base_radius = {motion[1]},
			.speed_gain = {motion[2]}U,
		}},
		.report = {{
			.x_max = {report_geom.axis_maxima[0]}U,
			.y_max = {report_geom.axis_maxima[1]}U,
			.orient = true,
			.flip_x = {flip_x},
			.flip_y = {flip_y},
			.swap_position = {swap_pos},
			.swap_tilt = {swap_tilt},
		}},
		.filter = {{
			.bands = {{
{filter_band_rows}
			}},
			.noise_alpha = 0x{flt["noise_alpha"]:08x}U,
			.low_hover_alpha = 0x{flt["low_hover_alpha"]:08x}U,
			.tilt_offset_alpha = 0x{flt["tilt_offset_alpha"]:08x}U,
			.pressure_alpha = 0x{flt["pressure_alpha"]:08x}U,
			.ink_mode2_alpha_base = 0x{flt["ink_mode2_alpha_base"]:08x}U,
			.fit_change_alpha_cap = 0x{flt["fit_change_alpha_cap"]:08x}U,
			.edge_alpha_cap = 0x{flt["edge_alpha_cap"]:08x}U,
			.pressure_deadband = {flt["pressure_deadband"]}U,
			.tilt_deadband = {flt["tilt_deadband"]}U,
			.azimuth_deadband = {flt["azimuth_deadband"]}U,
			.jitter_lock_frames = {flt["jitter_lock_frames"]}U,
			.fit_change_frames = {flt["fit_change_frames"]}U,
			.fast_move_enable = {flt["fast_move_enable"]}U,
			.jitter_lock_enable = {flt["jitter_lock_enable"]}U,
			.enabled = {flt["enabled"]}U,
		}},
		.predictor = {{
			.entry_dist = {{ {pred_dists} }},
			.clip_outside_margin = {pred["clip_outside_margin"]},
			.clip_inner_margin = {pred["clip_inner_margin"]}U,
			.exit_margin = {{ {pred["exit_margin"][0]}U, {pred["exit_margin"][1]}U }},
			.exit_speed = {{ {pred["exit_speed"][0]}U, {pred["exit_speed"][1]}U }},
			.entry_scale = {pred["entry_scale"]}U,
			.enabled = {pred["enabled"]}U,
		}},
		.border_offset = {{ {border_offset[0]}, {border_offset[1]} }},
		.bounds_margin = {bounds_margin},
		.outer_span = {{ {outer_span[0]}U, {outer_span[1]}U }},
		.resolution = {{ 100U, 100U }},
	}},
	.palm = {{
		.left_span_left = {palm["left_span_left"]}U,
		.left_span_right = {palm["left_span_right"]}U,
		.right_span_left = {palm["right_span_left"]}U,
		.right_span_right = {palm["right_span_right"]}U,
		.fallback_start = {palm["fallback_start"]}U,
		.fallback_end = {palm["fallback_end"]}U,
		.cols = {geometry.antenna_counts[0]}U,
		.rows = {geometry.antenna_counts[1]}U,
		.pitch_mm_bits = {{ 0x{pitch_bits[0]:08x}U, 0x{pitch_bits[1]:08x}U }},
		.near_tip_dist_sq = {palm["near_tip_dist_sq"]}U,
		.radial_enable = {palm["radial_enable"]}U,
		.border_enable = {palm["border_enable"]}U,
		.adaptive_enable = {palm["adaptive_enable"]}U,
		.flip_x = {flip_x},
		.flip_y = {flip_y},
		.swap_axes = {swap_pos},
	}},
}};
#define G6TS_PEN_BUTTON_PROFILE (&g6ts_pen_button_profile)"""


def read_position_receiver_config(dll: Path) -> bytes:
    """Read the local OLED receiver configuration and its four model tables."""
    return _read_project_fields(dll, POSITION_RECEIVER_CONFIG, 1250)


def standard_position_exponents(config: bytes, model_class: int) -> tuple[tuple[float, float], tuple[float, float]]:
    """Read the two primary-bank exponent pairs for standard receiver modes 0 and 1."""
    if not 0 <= model_class < 4 or len(config) < 4 * POSITION_MODEL_STRIDE:
        raise ValueError("incomplete standard pen model tuning")
    bank0_mode0, bank1_mode0, bank0_mode1, bank1_mode1 = struct.unpack_from(
        "<4f", config, model_class * POSITION_MODEL_STRIDE + 284,
    )
    return (bank0_mode0, bank1_mode0), (bank0_mode1, bank1_mode1)


def standard_tilt_margins(receiver_config: bytes) -> tuple[float, float]:
    """Return the ring and tip margin in antenna units from the OLED project."""
    if len(receiver_config) < 1236:
        raise ValueError("incomplete standard pen tilt tuning")
    return struct.unpack_from("<2f", receiver_config, 1228)


def position_prefers_ring(receiver_config: bytes) -> bool:
    if len(receiver_config) < 1250:
        raise ValueError("incomplete pen position configuration")
    return bool(receiver_config[1249])


def read_position_edge_gains(dll: Path) -> tuple[tuple[tuple[float, float], tuple[float, float]], ...]:
    """Read low/high gain pairs for both banks of position edge modes 0 through 3."""
    fields = _read_project_fields(dll, POSITION_EDGE_GAINS, 64)
    return tuple(((low0, high0), (low1, high1))
                 for low0, high0, low1, high1 in struct.iter_unpack("<4f", fields))


def read_position_edge_thresholds(dll: Path) -> tuple[int, int]:
    """Read the OLED upper and lower edge gain thresholds."""
    return struct.unpack("<I4xI", _read_project_fields(dll, POSITION_EDGE_THRESHOLDS, 12))


@dataclass(frozen=True)
class PositionPanelGeometry:
    antenna_counts: tuple[int, int]
    logical_extents: tuple[int, int]
    edge_trim: tuple[int, int]

    def scales(self) -> tuple[float, float]:
        return single_panel_position_scales(self.antenna_counts, self.logical_extents, self.edge_trim)


@dataclass(frozen=True)
class PositionReportGeometry:
    axis_maxima: tuple[int, int]
    orientation: tuple[bool, bool, bool]
    swap_tilt_axes: bool


def read_position_panel_config(dll: Path) -> bytes:
    """Read the panel initialization inputs from the verified local OLED project."""
    return _read_project_fields(dll, 0, 0x77A)


def _position_panel_offset(config: bytes) -> int:
    if len(config) < 0x77A or struct.unpack_from("<I", config, 0x100)[0] != 1 or config[0x38] == 0:
        raise ValueError("expected an initialized single-panel OLED geometry")
    panel = (config[0x38] - 1) * 52
    if panel + 112 > len(config):
        raise ValueError("the selected OLED panel geometry is missing")
    return panel


def position_panel_geometry(config: bytes) -> PositionPanelGeometry:
    """Resolve logical coordinate spans and antenna counts in native axis order."""
    panel = _position_panel_offset(config)
    counts = (config[0x109] + 1, struct.unpack_from("<H", config, panel + 60)[0])
    extent1, extent0 = struct.unpack_from("<2I", config, panel + 84)
    trim, = struct.unpack_from("<H", config, 0xDA)
    return PositionPanelGeometry(counts, (extent0, extent1),
                                 (0 if config[0x778] else trim, 0 if config[0x779] else trim))


def position_report_geometry(config: bytes) -> PositionReportGeometry:
    """Read the report bounds and axis transform used by the native pen formatter."""
    panel = _position_panel_offset(config)
    y_max, x_max = struct.unpack_from("<2I", config, panel + 104)
    orientation = (config[panel + 71] == 1, config[panel + 70] == 1, config[panel + 72] == 1)
    return PositionReportGeometry((x_max, y_max), orientation, config[72] == 1)


def carrier_pairs(tuning: bytes, role: int) -> tuple[tuple[int | None, int | None], ...]:
    if role not in ROLE_TABLES:
        return ()
    offset, count = ROLE_TABLES[role]
    if offset + 12 * count > len(tuning):
        raise ValueError("truncated carrier table")
    pairs = []
    for index in range(count):
        start = offset + 12 * index + 4
        zero, one = tuning[start:start + 2]
        if any(row >= 16 and row != 255 for row in (zero, one)):
            raise ValueError("carrier row is outside the DFT bank")
        pairs.append((None if zero == 255 else zero, None if one == 255 else one))
    return tuple(pairs)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dll", type=Path)
    parser.add_argument("--button-header", action="store_true", help="emit a local kernel button profile")
    args = parser.parse_args()
    try:
        tuning = read_pen_tuning(args.dll)
        if args.button_header:
            print(button_profile_header(args.dll, tuning))
            return 0
        receiver = read_position_receiver_config(args.dll)
        exponents = [standard_position_exponents(receiver, model) for model in range(4)]
        exponent_bits = [tuple(struct.unpack("<2I", struct.pack("<2f", *mode)) for mode in modes)
                         for modes in exponents]
        panel = read_position_panel_config(args.dll)
        geometry = position_panel_geometry(panel)
        scales = geometry.scales()
        margins = standard_tilt_margins(receiver)
        tilt_bits = {
            "pitch_mm": struct.unpack("<2I", struct.pack("<2f", *(x / 100 for x in scales))),
            "margins": dict(zip(("ring", "tip"), struct.unpack("<2I", struct.pack("<2f", *margins)))),
            "inverse_length_by_model": {
                model: struct.unpack("<I", struct.pack("<f", values[0]))[0]
                for model, values in PEN_MODEL_GEOMETRY.items()},
        }
        edge_gains = read_position_edge_gains(args.dll)
        edge_gain_bits = tuple(tuple(struct.unpack("<2I", struct.pack("<2f", *pair)) for pair in banks)
                               for banks in edge_gains)
        upper_edge_threshold, lower_edge_threshold = read_position_edge_thresholds(args.dll)
        result = {"project_id": PROJECT, "carrier_pairs_by_role": {
            role: carrier_pairs(tuning, role) for role in ROLE_TABLES
        }, "settings": {name: tuning[offset] for name, offset in TUNING_FIELDS.items()},
            "standard_position_exponents_by_mode": dict(enumerate(exponents[0])),
            "standard_position_exponents_by_model": {
                model: dict(enumerate(modes)) for model, modes in enumerate(exponents)},
            "standard_position_exponent_bits_by_model": {
                model: dict(enumerate(modes)) for model, modes in enumerate(exponent_bits)},
            "standard_tilt_margins": dict(zip(("ring", "tip"), margins)),
            "standard_tilt_bits": tilt_bits,
            "pen_control_tuning": dict(zip(("primary", "secondary"), read_pen_control_tuning(args.dll))),
            "standard_lifecycle_motion": dict(zip(PEN_MOTION_NAMES, read_pen_motion_tuning(args.dll))),
            "standard_lifecycle_timing": dict(zip(PEN_LIFECYCLE_NAMES, read_pen_lifecycle_timing(args.dll))),
            "position_edge_gains_by_mode": dict(enumerate(edge_gains)),
            "position_edge_gain_bits_by_mode": dict(enumerate(edge_gain_bits)),
            "position_edge_thresholds": {"upper": upper_edge_threshold, "lower": lower_edge_threshold},
            "position_prefer_ring": position_prefers_ring(receiver),
            "position_report_geometry": asdict(position_report_geometry(panel)),
            "position_panel_geometry": {**asdict(geometry), "scales": scales,
                                        "scale_bits": struct.unpack("<2I", struct.pack("<2f", *scales))}}
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
