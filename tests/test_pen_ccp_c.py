# SPDX-License-Identifier: GPL-2.0
"""Compare the kernel CCP position parser to the offline wire decoder."""

import ctypes as ct
from dataclasses import asdict
import errno
import math
import os
from pathlib import Path
import random
import shlex
import shutil
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

from tools.inspect_pen_ccp import (
    DFT_BIN, PressureFskTuning, decode_pressure_records, parse_vendor, position_inputs_from_records,
    position_tracking_inputs,
)
from tools.pen_hasta_prototype import (
    FskTone, PEN_MODEL_GEOMETRY, PenReceiverSample, PositionBaseline, PositionTracking, PreparedPenSample,
    RingPosition, adjust_position_baseline,
    calculate_standard_polar_tilt_azimuth, centroid_3pt_power, combine_hybrid_pressure_10bit,
    encode_hamming16_11_odd, estimate_pressure_bank, estimate_provisional_ring_position, estimate_ring_position, pen_model_class,
    polar_to_cartesian_tilt_centideg, position_peak_matches, prepare_pen_report, prepare_pen_sample,
    pressure_symbol_confidence, scale_pen_antenna_centroid, scale_pressure_internal,
    select_position_edge_mode, select_position_mode, select_pressure_refinement, standard_tilt_from_ring,
)


SRC = Path(__file__).resolve().parents[1] / "src"
CC = shlex.split(os.environ.get("HOSTCC") or "cc")
EVIDENCE_NAMES = ("primary_present", "secondary_present", "primary_rejected",
                  "secondary_rejected", "refresh_hold", "keep_secondary")
HEADERS = {
    "array_size.h": "#define ARRAY_SIZE(array) (sizeof(array) / sizeof((array)[0]))\n",
    "types.h": """
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
typedef uint8_t u8;
typedef int8_t s8;
typedef uint16_t u16;
typedef int16_t s16;
typedef uint32_t u32;
typedef int32_t s32;
typedef uint64_t u64;
typedef int64_t s64;
""",
    "string.h": "#include <string.h>\n",
    "overflow.h": "#define check_sub_overflow(a, b, out) __builtin_sub_overflow(a, b, out)\n",
    "errno.h": "".join(f"#define {name} {getattr(errno, name)}\n"
                     for name in ("EINVAL", "EMSGSIZE", "ENODATA", "EPROTO")),
    "limits.h": "#include <stdint.h>\n#define U32_MAX UINT32_MAX\n#define S32_MAX INT32_MAX\n#define S32_MIN INT32_MIN\n#define S64_MAX INT64_MAX\n",
    "bitops.h": """
#include <stdint.h>
#define BIT(n) (1UL << (n))
#define BIT_ULL(n) (1ULL << (n))
static inline int hweight16(uint16_t value)
{
    return __builtin_popcount(value);
}
static inline int fls(unsigned int value)
{
    return value ? 32 - __builtin_clz(value) : 0;
}
static inline int fls64(uint64_t value)
{
    return value ? 64 - __builtin_clzll(value) : 0;
}
""",
    "log2.h": """
#include <stdbool.h>
static inline bool is_power_of_2(unsigned long value)
{
    return value && !(value & (value - 1));
}
""",
    "math.h": """
#include <stdint.h>
#include <stdlib.h>
static inline uint32_t int_sqrt64(uint64_t value)
{
    uint64_t low = 0, high = UINT32_MAX;
    while (low < high) {
        uint64_t middle = low + (high - low + 1) / 2;
        if (middle * middle <= value)
            low = middle;
        else
            high = middle - 1;
    }
    return low;
}
""",
    "math64.h": """
#include <stdint.h>
static inline uint64_t div64_u64(uint64_t numerator, uint64_t divisor)
{
    return numerator / divisor;
}
static inline int64_t div64_s64(int64_t numerator, int64_t divisor)
{
    return numerator / divisor;
}
static inline uint64_t div_u64(uint64_t numerator, uint32_t divisor)
{
    return numerator / divisor;
}
static inline uint64_t div_u64_rem(uint64_t numerator, uint32_t divisor, uint32_t *remainder)
{
    *remainder = numerator % divisor;
    return numerator / divisor;
}
static inline uint64_t div64_u64_rem(uint64_t numerator, uint64_t divisor, uint64_t *remainder)
{
    *remainder = numerator % divisor;
    return numerator / divisor;
}
""",
    "unaligned.h": """
#include <linux/types.h>
static inline u16 get_unaligned_le16(const u8 *p)
{
    return (u16)p[0] | (u16)p[1] << 8;
}
static inline u32 get_unaligned_le32(const u8 *p)
{
    return (u32)get_unaligned_le16(p) | (u32)get_unaligned_le16(p + 2) << 16;
}
""",
}


class Frame(ct.Structure):
    _fields_ = [
        ("banks", ct.c_void_p * 2),
        ("timestamp", ct.c_uint32),
        ("status", ct.c_uint16),
        ("bins", ct.c_uint8),
        ("window", ct.c_uint8),
        ("window_type", ct.c_uint8),
        ("receiver_state", ct.c_uint8),
        ("primary_rows", ct.c_uint8 * 2),
        ("secondary_rows", ct.c_uint8 * 2),
        ("evidence", ct.c_uint8 * 2),
        ("chip", ct.c_uint8),
        ("ring_code", ct.c_uint8),
        ("qualifier", ct.c_uint8),
        ("digital_only", ct.c_uint8),
        ("detection_active", ct.c_uint8),
        ("limits_present", ct.c_bool),
        ("low", ct.c_uint8 * 2),
        ("high", ct.c_uint8 * 2),
        ("digital_receiver_mode", ct.c_uint8),
        ("frequency_mask", ct.c_uint32 * 2),
        ("reference_power", ct.c_void_p),
        ("reference_amplitude", ct.c_void_p),
        ("reference_threshold", ct.c_void_p),
        ("cycle", ct.c_uint32), ("frame_counter", ct.c_uint32), ("frame_counter_present", ct.c_bool),
    ]


class Row(ct.Structure):
    _fields_ = [
        ("frequency", ct.c_uint32),
        ("power", ct.c_uint32),
        ("real", ct.c_int16 * 9),
        ("imaginary", ct.c_int16 * 9),
        ("antennas", ct.c_int8 * 4),
    ]


class Tracker(ct.Structure):
    _fields_ = [
        ("known_chips", ct.c_uint16),
        ("ring_codes", ct.c_uint8 * 9),
        ("hold", ct.c_uint8 * 2),
    ]


class Lifecycle(ct.Structure):
    _fields_ = [("loss", ct.c_uint32), ("suspension", ct.c_uint32), ("phase", ct.c_int)]


class PenMotion(ct.Structure):
    _fields_ = [("x", ct.c_int32), ("y", ct.c_int32),
                ("velocity_x", ct.c_uint32), ("velocity_y", ct.c_uint32),
                ("last_frame", ct.c_uint8), ("anchored", ct.c_bool)]


class MotionTuning(ct.Structure):
    _fields_ = [("initial_radius", ct.c_uint16), ("base_radius", ct.c_uint16),
                ("speed_gain", ct.c_uint32)]


class PenTracking(ct.Structure):
    _fields_ = [("lifecycle", Lifecycle), ("motion", PenMotion), ("frame", ct.c_uint8)]


class LifecycleTiming(ct.Structure):
    _fields_ = [
        ("ink_loss", ct.c_uint8), ("hover_loss", ct.c_uint8), ("alternate_loss", ct.c_uint8),
        ("suspension", ct.c_uint8), ("alternate_suspension", ct.c_uint8),
    ]


class LifecycleSample(ct.Structure):
    _fields_ = [
        ("mode", ct.c_uint32), ("proximity_mode", ct.c_uint32), ("role", ct.c_uint8),
        ("frame_kind", ct.c_uint8), ("position", ct.c_uint8), ("qualifier", ct.c_uint8),
        ("alternate", ct.c_bool), ("proximity", ct.c_bool), ("restrict", ct.c_bool), ("motion", ct.c_bool),
    ]


class ButtonFskConfig(ct.Structure):
    _fields_ = [
        ("carriers", (ct.c_uint8 * 2) * 8), ("gain", ct.c_uint8),
        ("quiet_amplitude_scale", ct.c_uint8),
        ("coherent_sum_gain", ct.c_uint8), ("normalised_score_scale", ct.c_uint8),
        ("correlation_power_gain", ct.c_uint8), ("coherent_radius", ct.c_uint8),
        ("coherent_radius_alt", ct.c_uint8),
    ]


class ButtonHalf(ct.Structure):
    _fields_ = [("strength", ct.c_int32 * 8), ("bits", ct.c_uint8)]


class ButtonState(ct.Structure):
    _fields_ = [("code", ct.c_int), ("passive_seen", ct.c_bool), ("misses", ct.c_uint8)]


class ButtonMessage(ct.Structure):
    _fields_ = [("code", ct.c_uint32), ("valid", ct.c_bool), ("suppress_tip", ct.c_bool), ("decoded", ct.c_bool)]


class ControlTuning(ct.Structure):
    _fields_ = [("primary", ct.c_uint8), ("secondary", ct.c_uint8)]


class Controls(ct.Structure):
    _fields_ = [("tool", ct.c_uint32), ("invert", ct.c_uint32), ("physical_tool", ct.c_uint32),
                ("invert_idle_frames", ct.c_uint8), ("physical_loss_frames", ct.c_uint8),
                ("legacy_tool_valid", ct.c_bool), ("phase_gate", ct.c_bool)]


class PhysicalState(ct.Structure):
    _fields_ = [
        ("legacy_data", ct.c_uint32), ("legacy_slots", ct.c_uint32),
        ("word", ct.c_uint16), ("word_bits", ct.c_uint16),
        ("invert_data", ct.c_uint16), ("invert_slots", ct.c_uint16),
        ("hold_count", ct.c_uint8 * 2), ("hold_confirmed", ct.c_bool),
        ("override", ct.c_uint8),
    ]


class PhysicalTuning(ct.Structure):
    _fields_ = [("minimum_relative_power", ct.c_uint32), ("map", ControlTuning)]


class PhysicalResult(ct.Structure):
    _fields_ = [
        ("legacy_data", ct.c_uint32), ("invert", ct.c_uint8), ("primary", ct.c_bool),
        ("secondary", ct.c_bool), ("override", ct.c_uint8),
    ]

    def values(self):
        return tuple(getattr(self, field) for field, _ in self._fields_)


class PressureFskConfig(ct.Structure):
    _fields_ = [
        ("carriers", (ct.c_uint8 * 2) * 6),
        ("gain", ct.c_uint8),
        ("single_carrier_scale", ct.c_uint8),
        ("quiet_amplitude_scale", ct.c_uint8),
        ("coherent_sum_gain", ct.c_uint8),
        ("normalised_score_scale", ct.c_uint8),
        ("correlation_power_gain", ct.c_uint8),
        ("coherent_radius", ct.c_uint8),
        ("coherent_radius_alt", ct.c_uint8),
    ]


class PressureTuning(ct.Structure):
    _fields_ = [("fsk", PressureFskConfig), ("threshold_bits", ct.c_uint32)]


class PressureResult(ct.Structure):
    _fields_ = [("pressure", ct.c_uint16), ("contact_state", ct.c_uint8)]


class PositionTuning(ct.Structure):
    _fields_ = [
        ("upper_threshold", ct.c_uint32),
        ("lower_threshold", ct.c_uint32),
        ("edge_gain", ((ct.c_uint32 * 2) * 2) * 3),
        ("prefer_ring", ct.c_bool),
    ]


class PositionRow(ct.Structure):
    _fields_ = [
        ("measured", ct.c_uint32 * 9),
        ("corrected", ct.c_uint32 * 9),
        ("first", ct.c_int8),
        ("peak", ct.c_int8),
    ]


class Baseline(ct.Structure):
    _fields_ = [
        ("center", ct.c_uint8),
        ("anchor", ct.c_uint8),
        ("low", ct.c_uint8),
        ("high", ct.c_uint8),
        ("secondary", ct.c_bool),
        ("flip_edges", ct.c_bool),
    ]


class Position(ct.Structure):
    _fields_ = [
        ("primary", PositionRow * 2),
        ("secondary", PositionRow * 2),
        ("ring_q32", ct.c_int64 * 2),
        ("state", ct.c_int),
        ("edge_mode", ct.c_uint8),
        ("peaks_match", ct.c_bool),
        ("ring_valid", ct.c_bool),
    ]


class RingFit(ct.Structure):
    _fields_ = [
        ("centroid_q32", ct.c_int64),
        ("antenna", ct.c_int16),
        ("center", ct.c_uint8),
        ("valid", ct.c_bool),
        ("measured", ct.c_bool),
    ]


class EdgeFitTuning(ct.Structure):
    _fields_ = [
        ("coeffs", ((ct.c_uint32 * 2) * 2) * 2),
        ("min_amplitude", ct.c_uint32 * 2),
        ("tail_amplitude_threshold", ct.c_uint32),
    ]


class TiltTuning(ct.Structure):
    _fields_ = [
        ("pitch_mm", ct.c_uint32 * 2), ("inverse_length", ct.c_uint32),
        ("ring_margin", ct.c_uint32), ("tip_margin", ct.c_uint32),
        ("flip_x", ct.c_bool), ("flip_y", ct.c_bool),
    ]


class Tilt(ct.Structure):
    _fields_ = [("tilt", ct.c_uint16), ("azimuth", ct.c_uint16)]


class SolveTuning(ct.Structure):
    _fields_ = [
        ("prepare", PositionTuning),
        ("edge", EdgeFitTuning),
        ("tilt", TiltTuning),
        ("exponents", (ct.c_uint32 * 2) * 2),
        ("scales", ct.c_uint32 * 2),
    ]


class PositionResult(ct.Structure):
    _fields_ = [
        ("x", ct.c_int32),
        ("y", ct.c_int32),
        ("coarse_x", ct.c_int32),
        ("coarse_y", ct.c_int32),
        ("polar", Tilt),
        ("state", ct.c_uint8 * 2),
        ("edge_mode", ct.c_uint8),
        ("pos_state", ct.c_uint8),
        ("valid", ct.c_bool),
        ("coarse_valid", ct.c_bool),
        ("ring_valid", ct.c_bool),
    ]


class ReportSample(ct.Structure):
    _fields_ = [
        ("x", ct.c_int32), ("y", ct.c_int32), ("kind", ct.c_uint32),
        ("button", ct.c_uint32), ("eraser_switch", ct.c_uint32), ("polar", Tilt),
        ("pressure", ct.c_uint16), ("scan_time", ct.c_uint16),
        ("contact_state", ct.c_uint8), ("status", ct.c_uint8),
    ]


class PreparedReport(ct.Structure):
    _fields_ = [
        ("x", ct.c_uint32), ("y", ct.c_uint32), ("polar", Tilt),
        ("pressure", ct.c_uint16), ("scan_time", ct.c_uint16), ("flags", ct.c_uint8), ("status", ct.c_uint8),
    ]


class ReportState(ct.Structure):
    _fields_ = [("previous", PreparedReport), ("last_scan", ct.c_uint16)]


class ReportGeometry(ct.Structure):
    _fields_ = [
        ("x_max", ct.c_uint32), ("y_max", ct.c_uint32), ("orient", ct.c_bool), ("flip_x", ct.c_bool),
        ("flip_y", ct.c_bool), ("swap_position", ct.c_bool), ("swap_tilt", ct.c_bool),
    ]


class PenReportEvent(ct.Structure):
    _fields_ = [
        ("x", ct.c_uint32), ("y", ct.c_uint32), ("pressure", ct.c_uint16),
        ("tilt_x", ct.c_int16), ("tilt_y", ct.c_int16), ("flags", ct.c_uint8), ("scan_time", ct.c_uint16),
    ]


class FilterBand(ct.Structure):
    _fields_ = [("jitter_sq", ct.c_uint32), ("alpha_base", ct.c_uint32), ("vel_denom", ct.c_uint32)]


class FilterTuning(ct.Structure):
    _fields_ = [
        ("bands", FilterBand * 4),
        ("noise_alpha", ct.c_uint32), ("low_hover_alpha", ct.c_uint32),
        ("tilt_offset_alpha", ct.c_uint32), ("pressure_alpha", ct.c_uint32),
        ("ink_mode2_alpha_base", ct.c_uint32), ("fit_change_alpha_cap", ct.c_uint32),
        ("edge_alpha_cap", ct.c_uint32),
        ("pressure_deadband", ct.c_uint16), ("tilt_deadband", ct.c_uint16),
        ("azimuth_deadband", ct.c_uint16), ("jitter_lock_frames", ct.c_uint16),
        ("fit_change_frames", ct.c_uint8), ("fast_move_enable", ct.c_uint8),
        ("jitter_lock_enable", ct.c_uint8), ("enabled", ct.c_uint8),
    ]


class PredictorTuning(ct.Structure):
    _fields_ = [
        ("entry_dist", ct.c_int16 * 5),
        ("clip_outside_margin", ct.c_int16),
        ("clip_inner_margin", ct.c_uint16),
        ("exit_margin", ct.c_uint16 * 2),
        ("exit_speed", ct.c_uint16 * 2),
        ("entry_scale", ct.c_uint16),
        ("enabled", ct.c_uint8),
    ]


class FilterNode(ct.Structure):
    _fields_ = [
        ("sample", ReportSample),
        ("raw_x", ct.c_int32), ("raw_y", ct.c_int32),
        ("tilt_off_x", ct.c_int32), ("tilt_off_y", ct.c_int32),
        ("fit_state", ct.c_int32 * 2),
        ("snr_bits", ct.c_uint32), ("pos_state", ct.c_uint32),
        ("frame", ct.c_uint8), ("hover_band", ct.c_uint8),
        ("low_hover", ct.c_uint8), ("noise_mode", ct.c_uint8),
        ("tilt_off_valid", ct.c_uint8), ("tilt_off_hold", ct.c_uint8),
        ("tilt_off_force_reset", ct.c_uint8), ("fit_reset_a", ct.c_uint8),
        ("fit_reset_b", ct.c_uint8), ("edge_flag", ct.c_uint8),
        ("jitter_locked", ct.c_uint8),
    ]


class AngleEntry(ct.Structure):
    _fields_ = [("value", ct.c_int32), ("age", ct.c_uint16)]


class AngleFilter(ct.Structure):
    _fields_ = [
        ("entries", AngleEntry * 79),
        ("last_unwrapped", ct.c_uint64),
        ("hold_count", ct.c_uint16), ("out_val", ct.c_uint16),
        ("count", ct.c_uint8),
    ]


class KalmanState(ct.Structure):
    _fields_ = [
        ("x", ct.c_uint64 * 4),
        ("p00", ct.c_uint64), ("p01", ct.c_uint64), ("p11", ct.c_uint64),
        ("q", ct.c_uint64), ("r", ct.c_uint64),
        ("vel_ema", ct.c_uint64),
        ("prev_raw_x", ct.c_uint64), ("prev_raw_y", ct.c_uint64),
        ("conf_ema", ct.c_uint32), ("stage", ct.c_uint32),
        ("prev_seq", ct.c_uint8),
    ]


class FilterState(ct.Structure):
    _fields_ = [
        ("tilt", AngleFilter), ("azimuth", AngleFilter), ("kalman", KalmanState),
        ("prev_x", ct.c_int32), ("prev_y", ct.c_int32),
        ("prev_fit_state", ct.c_int32 * 2),
        ("jl_anchor_x", ct.c_int32), ("jl_anchor_y", ct.c_int32),
        ("jl_last_x", ct.c_int32), ("jl_last_y", ct.c_int32),
        ("jl_count", ct.c_uint32),
        ("tilt_off_x", ct.c_uint32), ("tilt_off_y", ct.c_uint32),
        ("prev_state", ct.c_uint32), ("tool_mode", ct.c_uint32),
        ("ink_frame_count", ct.c_uint32), ("active_mode", ct.c_uint32),
        ("blend_rem", ct.c_uint32),
        ("prev_pressure", ct.c_uint16),
        ("fit_change_countdown", ct.c_uint8), ("prev_seq", ct.c_uint8),
        ("fast_cnt", ct.c_int8), ("fast_active", ct.c_uint8),
        ("tilt_off_valid", ct.c_uint8), ("tilt_off_reset", ct.c_uint8),
        ("jl_locked", ct.c_uint8),
    ]


class PredictorState(ct.Structure):
    _fields_ = [
        ("buf", FilterNode * 2), ("prev", FilterNode), ("stage1", FilterNode * 12),
        ("prev2_x", ct.c_int32), ("prev2_y", ct.c_int32),
        ("prev2_raw_x", ct.c_int32), ("prev2_raw_y", ct.c_int32),
        ("entry_edge", ct.c_uint32), ("entry_scale_f32", ct.c_uint32),
        ("lookahead_dist", ct.c_int16),
        ("prev2_seq", ct.c_uint8), ("settled", ct.c_uint8),
        ("looking", ct.c_uint8), ("oob_hold", ct.c_uint8),
        ("buf_count", ct.c_uint8), ("has_prev", ct.c_uint8),
        ("has_prev2", ct.c_uint8),
    ]


class ManagerTuning(ct.Structure):
    _fields_ = [
        ("lifecycle", LifecycleTiming), ("motion", MotionTuning), ("report", ReportGeometry),
        ("filter", FilterTuning), ("predictor", PredictorTuning),
        ("border_offset", ct.c_int32 * 2), ("bounds_margin", ct.c_int32),
        ("outer_span", ct.c_uint32 * 2), ("resolution", ct.c_uint32 * 2),
    ]


class ManagerInput(ct.Structure):
    _fields_ = [
        ("x", ct.c_int32), ("y", ct.c_int32), ("coarse_x", ct.c_int32), ("coarse_y", ct.c_int32),
        ("polar", Tilt), ("tool", ct.c_uint32), ("invert", ct.c_uint32),
        ("pressure", ct.c_uint16), ("scan_time", ct.c_uint16),
        ("role", ct.c_uint8), ("frame_kind", ct.c_uint8), ("qualifier", ct.c_uint8),
        ("contact_state", ct.c_uint8), ("axis_state", ct.c_uint8 * 2), ("pos_state", ct.c_uint8),
        ("valid", ct.c_bool), ("coarse_valid", ct.c_bool), ("digital_only", ct.c_bool),
        ("fit_state", ct.c_int32 * 2), ("snr_bits", ct.c_uint32), ("tool_mode", ct.c_uint32),
        ("hover_band", ct.c_uint8), ("pen_type", ct.c_uint8),
        ("low_hover", ct.c_uint8), ("noise_mode", ct.c_uint8),
        ("tilt_off_valid", ct.c_uint8), ("edge_flag", ct.c_uint8),
    ]


class FusionNode(ct.Structure):
    _fields_ = [("data", FilterNode), ("flags", ct.c_uint8)]


class FusionState(ct.Structure):
    _fields_ = [
        ("queue", FusionNode * 8), ("queue_count", ct.c_uint8),
        ("anchor_x", ct.c_int32 * 2), ("anchor_y", ct.c_int32 * 2),
        ("anchor_snr", ct.c_uint32 * 2),
        ("anchor_frame", ct.c_uint8 * 2), ("anchor_valid", ct.c_uint8),
        ("anchor_stored", ct.c_uint8),
        ("prev_kind", ct.c_uint32),
        ("prev_pressure", ct.c_uint16), ("target_pressure", ct.c_uint16),
        ("pressure_step", ct.c_int16),
        ("pressure_need_init", ct.c_bool), ("pressure_need_backfill", ct.c_bool),
        ("pressure_first", ct.c_bool),
        ("tilt_buf", ct.c_uint16 * 4), ("az_buf", ct.c_uint16 * 4),
        ("tilt_state", ct.c_uint8),
        ("tilt_init", ct.c_bool),
    ]


class SuspendQueue(ct.Structure):
    _fields_ = [("items", ReportSample * 12), ("count", ct.c_uint8)]


class PenManager(ct.Structure):
    _fields_ = [
        ("tracking", PenTracking), ("fusion", FusionState),
        ("filter", FilterState), ("predictor", PredictorState),
        ("suspend", SuspendQueue), ("report", ReportState),
        ("last_report", PenReportEvent),
        ("work_fused", FilterNode * 8),
        ("work_pred", FilterNode * 12),
        ("work_resolved", ReportSample * 12),
    ]


class PalmTuning(ct.Structure):
    _fields_ = [
        ("left_span_left", ct.c_uint16), ("left_span_right", ct.c_uint16),
        ("right_span_left", ct.c_uint16), ("right_span_right", ct.c_uint16),
        ("fallback_start", ct.c_uint16), ("fallback_end", ct.c_uint16),
        ("cols", ct.c_uint16), ("rows", ct.c_uint16),
        ("pitch_mm_bits", ct.c_uint32 * 2),
        ("near_tip_dist_sq", ct.c_uint16),
        ("radial_enable", ct.c_uint8), ("border_enable", ct.c_uint8),
        ("adaptive_enable", ct.c_uint8),
        ("flip_x", ct.c_bool), ("flip_y", ct.c_bool), ("swap_axes", ct.c_bool),
    ]


class PalmState(ct.Structure):
    _fields_ = [
        ("last_pen_ns", ct.c_uint64),
        ("radial_suppressed", ct.c_uint64),
        ("border_suppressed", ct.c_uint64),
        ("near_tip_suppressed", ct.c_uint64),
        ("pen_x_bits", ct.c_uint32), ("pen_y_bits", ct.c_uint32),
        ("azimuth_cdeg", ct.c_uint16), ("tilt_cdeg", ct.c_uint16),
        ("screen_angle", ct.c_uint16),
        ("delta_accum", ct.c_int32), ("delta_count", ct.c_int32),
        ("adaptive_delta", ct.c_int16),
        ("handedness", ct.c_uint8),
        ("pen_active", ct.c_bool), ("seen_tilt_az", ct.c_bool),
    ]


class ButtonProfile(ct.Structure):
    _fields_ = [("fsk", ButtonFskConfig), ("one_power", ct.c_uint16), ("zero_power", ct.c_uint16),
                ("physical", PhysicalTuning), ("pressure", PressureTuning), ("position", SolveTuning),
                ("manager", ManagerTuning), ("palm", PalmTuning)]


class ButtonReceiver(ct.Structure):
    _fields_ = [("first", ButtonHalf), ("state", ButtonState), ("cycle", ct.c_uint32),
                ("mode", ct.c_uint8), ("mode_known", ct.c_bool),
                ("expect_second", ct.c_bool), ("first_ready", ct.c_bool)]


class DownlinkState(ct.Structure):
    _fields_ = [
        ("pen_id_bits", ct.c_uint64),
        ("pen_id_count", ct.c_uint8),
        ("pen_id_marker", ct.c_int8),
        ("pen_id_last_cycle", ct.c_uint32),
        ("last_button_cycle", ct.c_uint32),
        ("pen_id", ct.c_uint32),
        ("pen_id_valid", ct.c_bool),
        ("battery_bits", ct.c_uint8),
        ("battery_accum", ct.c_uint8),
        ("battery_percent", ct.c_uint8),
        ("battery_charging", ct.c_bool),
        ("battery_valid", ct.c_bool),
        ("last_local_id_cycle", ct.c_uint32),
        ("local_id", ct.c_uint8),
        ("local_id_valid", ct.c_bool),
        ("local_id_reset", ct.c_bool),
        ("app_ack", ct.c_uint8),
        ("app_ack_valid", ct.c_bool),
    ]


class Stream(ct.Structure):
    _fields_ = [
        ("tracker", Tracker), ("position_windows", ct.c_uint64), ("pressure_windows", ct.c_uint64), ("button_windows", ct.c_uint64),
        ("lift_windows", ct.c_uint64), ("malformed_reports", ct.c_uint64),
        ("last_position_scan", ct.c_uint16), ("last_pressure_scan", ct.c_uint16), ("last_button_scan", ct.c_uint16),
        ("evidence", ct.c_uint8 * 2), ("ring", ct.c_int), ("button", ButtonReceiver),
        ("button_pairs", ct.c_uint64), ("button_messages", ct.c_uint64), ("physical_windows", ct.c_uint64),
        ("physical_decoded", ct.c_uint64), ("pressure_decoded", ct.c_uint64), ("position_decoded", ct.c_uint64),
        ("physical", PhysicalState), ("physical_result", PhysicalResult),
        ("controls", Controls), ("pressure_result", PressureResult),
        ("position_result", PositionResult), ("cached_rings", RingFit * 2),
        ("cached_secondary", PositionRow * 2),
        ("pressure_previous", ct.c_uint16 * 2), ("physical_reference", ct.c_int16 * 2),
        ("physical_phase_gate", ct.c_uint8),
        ("manager", PenManager), ("reports", PenReportEvent * 16),
        ("report_count", ct.c_uint8), ("reports_emitted", ct.c_uint64),
        ("downlink", DownlinkState),
    ]


class ControlSample(ct.Structure):
    _fields_ = [("invert", ct.c_uint32), ("session", ct.c_uint32), ("role", ct.c_uint8),
                ("qualifier", ct.c_uint8), ("primary", ct.c_uint8), ("secondary", ct.c_uint8),
                ("physical_override", ct.c_bool), ("legacy_tool_valid", ct.c_bool)]


class PressureBank(ct.Structure):
    _fields_ = [("index", ct.c_uint16), ("peak", ct.c_uint8), ("present", ct.c_bool)]


class Pressure(ct.Structure):
    _fields_ = [("banks", PressureBank * 2), ("index", ct.c_uint16), ("refinement_bin", ct.c_int8)]


class PressureSymbols(ct.Structure):
    _fields_ = [("strength", ct.c_int32 * 6), ("word", ct.c_uint8)]


def evidence_bits(banks):
    return tuple(sum(getattr(bank, name) << bit for bit, name in enumerate(EVIDENCE_NAMES)) for bank in banks)


def record(kind, value=b"", flags=0):
    return struct.pack("<BBH", kind, flags, len(value)) + value


def capimg(scan, sections, padding=b""):
    payload = b"".join(struct.pack("<IHB", len(body) + 7, kind, 0) + body for kind, body in sections)
    return struct.pack("<HIHB", scan, len(payload) + 7, 0, 0) + payload + padding


def position_records(rng, kind, window_type, bins, window, chip):
    jnr_size, jnr_offset = (96, 54) if kind == 0x58 else (100, 60)
    jnr = bytearray(jnr_size)
    jnr[jnr_offset:jnr_offset + 12] = bytes(rng.choice((0, 1, 255)) for _ in range(12))
    selection = struct.pack("<136x4B5xBBx", 0, bins - 1, bins - 1, 0, window_type, window)
    rows = b"".join(DFT_BIN.pack(rng.getrandbits(32), rng.getrandbits(32),
                                *(rng.randint(-32768, 32767) for _ in range(18)),
                                *(rng.randint(-128, 127) for _ in range(4))) for _ in range(bins * 2))
    dft = struct.pack("<IBBHBB2x", rng.getrandbits(32), bins, window, rng.getrandbits(16), 0, window_type) + rows
    limits = struct.pack("<4x4B4x", 1, 65, 3, 43)
    metadata = struct.pack("<4xBB10x", window, window_type)
    detection = struct.pack("<10xBxBBBx", rng.randrange(256), chip, window, window_type)
    return [record(kind, jnr), record(0x5A, selection), record(0x5C, dft),
            record(0x5D, limits), record(0x5F, metadata), record(0x62, detection)]


def pressure_records(powers, masks, kind, window, bins, digital_mode=3, window_type=11, cycle=0,
                     chip=2, qualifier=0, ring_code=0, digital_only=0):
    jnr_size, layout, mask_offset, mode_offset = (96, "<2H", 50, 92) if kind == 0x58 else (100, "<2I", 52, 98)
    jnr = bytearray(jnr_size)
    struct.pack_into(layout, jnr, mask_offset, *masks)
    jnr[mode_offset] = digital_mode
    selection = struct.pack("<145xBBx", window_type, window)
    bitmap = b"".join(b"".join(struct.pack("<4xI40x", p) for p in bank) + bytes((bins - 6) * DFT_BIN.size)
                      for bank in powers)
    dft = struct.pack("<IBBHBB2x", window, bins, window, 0, 0, window_type) + bitmap
    metadata = struct.pack("<IBB10x", cycle, window, window_type)
    detection = struct.pack("<9xBBBBBBx", qualifier, ring_code, digital_only, chip, window, window_type)
    return [record(kind, jnr), record(0x59, bytes(64)), record(0x5A, selection), record(0x5C, dft),
            record(0x5E, bytes(28)), record(0x5F, metadata), record(0x62, detection), record(0x81, bytes(16))]


def fsk_pressure_records(banks, powers, amplitudes, thresholds, kind, window, masks=(0xFFFF, 0xFFFF),
                         digital_mode=3, window_type=11, cycle=0, chip=2, qualifier=0,
                         ring_code=0, digital_only=0):
    samples = [[tone.power_at(4) for tone in bank] for bank in banks]
    records = pressure_records([bank[:6] for bank in samples], masks, kind, window, 16, digital_mode,
                               window_type, cycle, chip, qualifier, ring_code, digital_only)
    frame_rows = b"".join(
        DFT_BIN.pack(0, power, *tone.real, *tone.imaginary, tone.first_antenna,
                     tone.first_antenna + 8, tone.first_antenna + 4, 0)
        for bank, bank_powers in zip(banks, samples) for tone, power in zip(bank, bank_powers)
    )
    records[1] = record(0x59, struct.pack("<32H", *amplitudes))
    records[2] = record(0x5A, struct.pack("<32I16xBBBx", *powers, 0, window_type, window))
    records[3] = record(0x5C, struct.pack("<IBBHBB2x", window, 16, window, 0, 0, window_type) + frame_rows)
    records[-1] = record(0x81, struct.pack("<8H", *thresholds))
    return records


@unittest.skipUnless(CC and shutil.which(CC[0]), "an available host C compiler is required")
class KernelPenCcpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory(prefix="sp11-pen-ccp-")
        cls.addClassCleanup(temp.cleanup)
        scratch = Path(temp.name)
        linux = scratch / "linux"
        linux.mkdir()
        for name, contents in HEADERS.items():
            (linux / name).write_text(contents, encoding="ascii")
        library = scratch / "pen_ccp.so"
        subprocess.run([
            *CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", "-fPIC", "-shared",
            "-I", str(scratch), str(SRC / "g6ts_pen_ccp.c"), str(SRC / "g6ts_pen_position.c"),
            str(SRC / "g6ts_pen_pressure.c"), str(SRC / "g6ts_pen_tilt.c"),
            str(SRC / "g6ts_pen_report.c"), str(SRC / "g6ts_pen_filter.c"),
            str(SRC / "g6ts_pen_manager.c"), str(SRC / "g6ts_pen_palm.c"),
            str(SRC / "g6ts_pen_stream.c"),
            str(SRC / "g6ts_pen_lifecycle.c"), str(SRC / "g6ts_pen_motion.c"),
            str(SRC / "g6ts_pen_controls.c"), str(SRC / "g6ts_pen_physical.c"), "-o", str(library),
        ], check=True)
        cls.ccp = ct.CDLL(str(library))
        cls.ccp.g6ts_pen_ccp_parse.argtypes = [ct.c_void_p, ct.c_size_t, ct.POINTER(Frame)]
        cls.ccp.g6ts_pen_ccp_parse.restype = ct.c_int
        cls.ccp.g6ts_pen_ccp_read_row.argtypes = [
            ct.POINTER(Frame), ct.c_uint, ct.c_uint, ct.POINTER(Row),
        ]
        cls.ccp.g6ts_pen_ccp_read_row.restype = ct.c_int
        cls.ccp.g6ts_pen_ccp_reset.argtypes = [ct.POINTER(Tracker)]
        cls.ccp.g6ts_pen_ccp_reset.restype = None
        cls.ccp.g6ts_pen_ccp_track.argtypes = [ct.POINTER(Tracker), ct.POINTER(Frame), ct.POINTER(ct.c_uint8)]
        cls.ccp.g6ts_pen_ccp_track.restype = ct.c_int
        cls.ccp.g6ts_pen_prepare_position.argtypes = [
            ct.POINTER(Frame), ct.POINTER(PositionTuning), ct.c_int, ct.POINTER(ct.c_uint8), ct.POINTER(Position),
        ]
        cls.ccp.g6ts_pen_prepare_position.restype = ct.c_int
        cls.ccp.g6ts_pen_subtract_baseline.argtypes = [
            ct.POINTER(Row), ct.POINTER(PositionRow), ct.POINTER(Baseline),
        ]
        cls.ccp.g6ts_pen_subtract_baseline.restype = ct.c_int
        cls.ccp.g6ts_pen_fit_ring.argtypes = [
            ct.POINTER(PositionRow), ct.POINTER(PositionRow), ct.c_uint8, ct.c_uint8, ct.c_bool,
            ct.POINTER(RingFit),
        ]
        cls.ccp.g6ts_pen_fit_ring.restype = None
        cls.ccp.g6ts_pen_fit_edge.argtypes = [
            ct.POINTER(PositionRow), ct.c_uint, ct.c_uint8, ct.c_uint8, ct.c_bool,
            ct.POINTER(EdgeFitTuning), ct.POINTER(ct.c_int64),
        ]
        cls.ccp.g6ts_pen_fit_edge.restype = ct.c_bool
        cls.ccp.g6ts_pen_fit_tip.argtypes = [
            ct.POINTER(PositionRow), ct.c_uint8, ct.c_uint32, ct.POINTER(ct.c_int64),
        ]
        cls.ccp.g6ts_pen_fit_tip.restype = ct.c_bool
        cls.ccp.g6ts_pen_scale_position.argtypes = [ct.c_int64, ct.c_uint32, ct.POINTER(ct.c_uint32)]
        cls.ccp.g6ts_pen_scale_position.restype = ct.c_bool
        cls.ccp.g6ts_pen_scale_position_signed.argtypes = [ct.c_int64, ct.c_uint32, ct.POINTER(ct.c_int32)]
        cls.ccp.g6ts_pen_scale_position_signed.restype = ct.c_bool
        cls.ccp.g6ts_pen_estimate_pressure.argtypes = [
            ct.POINTER(Frame), ct.POINTER(ct.c_uint16), ct.c_bool, ct.POINTER(Pressure),
        ]
        cls.ccp.g6ts_pen_estimate_pressure.restype = ct.c_int
        cls.ccp.g6ts_pen_refine_pressure.argtypes = [
            ct.c_uint16, ct.c_uint8, ct.c_uint8, ct.c_bool, ct.c_bool,
        ]
        cls.ccp.g6ts_pen_refine_pressure.restype = ct.c_uint16
        cls.ccp.g6ts_pen_scale_pressure.argtypes = [ct.c_uint16]
        cls.ccp.g6ts_pen_scale_pressure.restype = ct.c_uint16
        cls.ccp.g6ts_pen_decode_pressure.argtypes = [
            ct.POINTER(Frame), ct.POINTER(PressureFskConfig), ct.POINTER(PressureSymbols),
        ]
        cls.ccp.g6ts_pen_decode_pressure.restype = ct.c_int
        cls.ccp.g6ts_pen_finish_pressure.argtypes = [
            ct.c_uint16, ct.POINTER(PressureSymbols), ct.c_uint32, ct.c_bool, ct.c_bool,
        ]
        cls.ccp.g6ts_pen_finish_pressure.restype = ct.c_uint16
        cls.ccp.g6ts_pen_pressure_contact.argtypes = [
            ct.c_uint16, ct.POINTER(PressureSymbols), ct.c_uint32, ct.c_bool, ct.c_bool,
            ct.c_uint8, ct.POINTER(PressureResult),
        ]
        cls.ccp.g6ts_pen_pressure_contact.restype = None
        cls.ccp.g6ts_pen_process_pressure.argtypes = [
            ct.POINTER(Frame), ct.POINTER(PressureTuning), ct.POINTER(ct.c_uint16),
            ct.POINTER(PressureResult),
        ]
        cls.ccp.g6ts_pen_process_pressure.restype = ct.c_int
        cls.ccp.g6ts_pen_polar_angles.argtypes = [
            ct.POINTER(ct.c_int64), ct.POINTER(TiltTuning), ct.POINTER(Tilt),
        ]
        cls.ccp.g6ts_pen_polar_angles.restype = ct.c_bool
        cls.ccp.g6ts_pen_tilt_from_ring.argtypes = [
            ct.POINTER(ct.c_int64), ct.POINTER(RingFit), ct.POINTER(PositionRow), ct.POINTER(ct.c_uint8),
            ct.POINTER(ct.c_uint8), ct.POINTER(TiltTuning), ct.POINTER(Tilt),
        ]
        cls.ccp.g6ts_pen_tilt_from_ring.restype = ct.c_bool
        cls.ccp.g6ts_pen_solve_position.argtypes = [
            ct.POINTER(Frame), ct.POINTER(SolveTuning), ct.c_int, ct.POINTER(ct.c_uint8),
            ct.POINTER(RingFit), ct.POINTER(PositionRow), ct.POINTER(PositionResult),
        ]
        cls.ccp.g6ts_pen_solve_position.restype = ct.c_int
        cls.ccp.g6ts_pen_cartesian_tilt.argtypes = [
            ct.POINTER(Tilt), ct.c_bool, ct.POINTER(ct.c_int16), ct.POINTER(ct.c_int16),
        ]
        cls.ccp.g6ts_pen_cartesian_tilt.restype = None
        cls.ccp.g6ts_pen_build_report.argtypes = [
            ct.POINTER(ReportState), ct.POINTER(ReportSample), ct.c_uint8, ct.POINTER(ReportGeometry),
            ct.POINTER(PenReportEvent),
        ]
        cls.ccp.g6ts_pen_build_report.restype = None
        cls.ccp.g6ts_pen_manager_reset.argtypes = [ct.POINTER(PenManager)]
        cls.ccp.g6ts_pen_manager_reset.restype = None
        cls.ccp.g6ts_pen_manager_step.argtypes = [
            ct.POINTER(PenManager), ct.POINTER(ManagerTuning), ct.POINTER(ManagerInput),
            ct.POINTER(PenReportEvent), ct.c_uint,
        ]
        cls.ccp.g6ts_pen_manager_step.restype = ct.c_uint
        cls.ccp.g6ts_pen_stream_ingest.argtypes = [
            ct.POINTER(Stream), ct.c_void_p, ct.c_size_t, ct.POINTER(ButtonProfile),
        ]
        cls.ccp.g6ts_pen_stream_ingest.restype = ct.c_int
        cls.ccp.g6ts_pen_palm_reset.argtypes = [ct.POINTER(PalmState)]
        cls.ccp.g6ts_pen_palm_reset.restype = None
        cls.ccp.g6ts_pen_palm_angle.argtypes = [
            ct.c_uint32, ct.c_uint32, ct.c_uint32, ct.c_uint32,
            ct.c_bool, ct.c_bool, ct.c_bool,
        ]
        cls.ccp.g6ts_pen_palm_angle.restype = ct.c_int16
        cls.ccp.g6ts_pen_palm_radial.argtypes = [
            ct.POINTER(PalmState), ct.POINTER(PalmTuning), ct.c_uint32, ct.c_uint32,
        ]
        cls.ccp.g6ts_pen_palm_radial.restype = ct.c_bool
        cls.ccp.g6ts_pen_palm_border.argtypes = [
            ct.POINTER(PalmState), ct.POINTER(PalmTuning), ct.c_uint32, ct.c_uint32,
        ]
        cls.ccp.g6ts_pen_palm_border.restype = ct.c_bool
        cls.ccp.g6ts_pen_palm_update_adaptive.argtypes = [
            ct.POINTER(PalmState), ct.POINTER(PalmTuning),
            ct.c_uint32, ct.c_uint32, ct.c_uint16, ct.c_uint32,
        ]
        cls.ccp.g6ts_pen_palm_update_adaptive.restype = ct.c_int16
        cls.ccp.g6ts_pen_palm_update_pen.argtypes = [
            ct.POINTER(PalmState), ct.POINTER(PalmTuning),
            ct.c_uint32, ct.c_uint32, ct.c_bool,
            ct.c_int32, ct.c_int32, ct.c_uint16, ct.c_uint16, ct.c_uint64,
        ]
        cls.ccp.g6ts_pen_palm_update_pen.restype = None
        cls.ccp.g6ts_pen_palm_should_suppress.argtypes = [
            ct.POINTER(PalmState), ct.POINTER(PalmTuning),
            ct.c_uint32, ct.c_uint32, ct.c_uint64, ct.c_uint64, ct.c_int,
        ]
        cls.ccp.g6ts_pen_palm_should_suppress.restype = ct.c_bool
        cls.ccp.g6ts_pen_stream_reset.argtypes = [ct.POINTER(Stream)]
        cls.ccp.g6ts_pen_stream_reset.restype = None
        cls.ccp.g6ts_pen_lifecycle_update.argtypes = [
            ct.POINTER(Lifecycle), ct.POINTER(LifecycleTiming), ct.POINTER(LifecycleSample),
        ]
        cls.ccp.g6ts_pen_lifecycle_update.restype = ct.c_bool
        cls.ccp.g6ts_pen_motion_update.argtypes = [
            ct.POINTER(PenMotion), ct.POINTER(MotionTuning), ct.c_bool,
            ct.c_uint8, ct.c_int32, ct.c_int32,
        ]
        cls.ccp.g6ts_pen_motion_update.restype = ct.c_bool
        cls.ccp.g6ts_pen_lifecycle_track.argtypes = [
            ct.POINTER(PenTracking), ct.POINTER(LifecycleTiming), ct.POINTER(MotionTuning),
            ct.POINTER(LifecycleSample), ct.c_int32, ct.c_int32,
        ]
        cls.ccp.g6ts_pen_lifecycle_track.restype = ct.c_bool
        cls.ccp.g6ts_pen_lifecycle_queue.argtypes = [
            ct.POINTER(PenTracking), ct.POINTER(LifecycleTiming), ct.POINTER(MotionTuning),
            ct.POINTER(LifecycleSample), ct.c_int32, ct.c_int32, ct.POINTER(ReportSample),
        ]
        cls.ccp.g6ts_pen_lifecycle_queue.restype = ct.c_bool
        cls.ccp.g6ts_pen_decode_button_half.argtypes = [
            ct.POINTER(Frame), ct.POINTER(ButtonFskConfig), ct.c_uint8, ct.POINTER(ButtonHalf),
        ]
        cls.ccp.g6ts_pen_decode_button_half.restype = ct.c_int
        cls.ccp.g6ts_pen_decode_button.argtypes = [
            ct.POINTER(ButtonState), ct.POINTER(ButtonHalf), ct.POINTER(ButtonHalf),
            ct.c_uint16, ct.c_uint16, ct.POINTER(ButtonMessage),
        ]
        cls.ccp.g6ts_pen_decode_button.restype = None
        cls.ccp.g6ts_pen_downlink_reset.argtypes = [ct.POINTER(DownlinkState)]
        cls.ccp.g6ts_pen_downlink_reset.restype = None
        cls.ccp.g6ts_pen_decode_downlink.argtypes = [
            ct.POINTER(ButtonState), ct.POINTER(DownlinkState),
            ct.POINTER(ButtonHalf), ct.POINTER(ButtonHalf),
            ct.c_uint16, ct.c_uint16, ct.c_uint32, ct.POINTER(ButtonMessage),
        ]
        cls.ccp.g6ts_pen_decode_downlink.restype = None
        cls.ccp.g6ts_pen_button_update.argtypes = [ct.POINTER(ButtonState), ct.c_int, ct.c_int]
        cls.ccp.g6ts_pen_button_update.restype = None
        cls.ccp.g6ts_pen_controls_update.argtypes = [
            ct.POINTER(Controls), ct.POINTER(ControlTuning), ct.POINTER(ControlSample), ct.POINTER(ButtonMessage),
        ]
        cls.ccp.g6ts_pen_controls_update.restype = None

    def decode_button(self, state, first, second, one_power, zero_power):
        message = ButtonMessage()
        self.ccp.g6ts_pen_decode_button(ct.byref(state), ct.byref(first), ct.byref(second), one_power, zero_power,
                                        ct.byref(message))
        return message

    def parse(self, data):
        buffer = ct.create_string_buffer(data)
        frame = Frame()
        ct.memset(ct.addressof(frame), 0xA5, ct.sizeof(frame))
        result = self.ccp.g6ts_pen_ccp_parse(buffer, len(data), ct.byref(frame))
        return result, frame, buffer

    def test_position_headers_evidence_and_rows_match_python_in_wire_order(self):
        rng = random.Random(0x0C83)
        for case in range(256):
            kind = (0x58, 0x80)[case % 2]
            records = position_records(rng, kind, 7 + case // 2 % 2, 1 + case % 16, case, case % 9)
            rng.shuffle(records)
            data = record(0, flags=4) + b"".join(records) + b"\xFF\xFF"
            parsed = parse_vendor(data, include_dft_bins=True)
            native_result, frame, buffer = self.parse(data)
            with self.subTest(case=case):
                self.assertEqual(native_result, 1)
                dft = next(item for item in parsed if item.kind == 0x5C)
                window = dft.fields
                info = position_tracking_inputs([asdict(item) for item in parsed], window)
                self.assertIsNotNone(info)
                self.assertEqual((frame.timestamp, frame.status, frame.bins, frame.window, frame.window_type),
                                 tuple(window[name] for name in
                                       ("timestamp", "status", "frequency_bins", "window", "window_type")))
                self.assertEqual((frame.receiver_state, frame.chip, frame.ring_code),
                                 (info.receiver_state, info.chip, info.ring_code))
                self.assertEqual(tuple(frame.evidence), evidence_bits(info.banks))
                selection = next(item.fields["position_rows"] for item in parsed if item.kind == 0x5A)
                self.assertEqual((*frame.primary_rows, *frame.secondary_rows), selection)
                self.assertTrue(frame.limits_present)
                self.assertEqual(tuple(zip(frame.low, frame.high)), ((1, 65), (3, 43)))
                self.assertEqual(frame.banks[0], ct.addressof(buffer) + dft.offset + 4 + 12)
                self.assertEqual(frame.banks[1], frame.banks[0] + frame.bins * DFT_BIN.size)
                for bank in range(2):
                    for index, value in enumerate(window[f"bank{bank}_bins"]):
                        row = Row()
                        self.assertEqual(self.ccp.g6ts_pen_ccp_read_row(ct.byref(frame), bank, index, ct.byref(row)), 0)
                        self.assertEqual((row.frequency, row.power), (value["frequency"], value["power"]))
                        self.assertEqual(tuple(row.real), value["real"])
                        self.assertEqual(tuple(row.imaginary), value["imaginary"])
                        self.assertEqual(tuple(row.antennas), value["antenna_indices"])

    def test_incomplete_and_malformed_blocks_cannot_leave_a_position_view(self):
        records = position_records(random.Random(80), 0x80, 8, 3, 7, 2)
        data = b"".join(records)
        for length in range(len(data)):
            result, frame, _ = self.parse(data[:length])
            self.assertLessEqual(result, 0)
            self.assertEqual(bytes(frame), bytes(ct.sizeof(frame)))
        for block in (
            data + records[0],
            data + records[2],
            b"".join(records[:-1]) + record(0x62, bytes(12) + bytes((9, 7, 8, 0))),
            b"".join(records[:-1]) + record(0x62, bytes(12) + bytes((2, 8, 8, 0))),
            b"".join(record_value for index, record_value in enumerate(records) if index != 0),
        ):
            self.assertEqual(self.parse(block)[0], 0)
        self.assertEqual(self.parse(data + record(0x63, b"\x01"))[0], -errno.EPROTO)
        self.assertEqual(self.parse(record(0x90) * 101)[0], -errno.EPROTO)
        self.assertEqual(self.parse(bytes(8193))[0], -errno.EMSGSIZE)
        without_limits = b"".join(records[:3] + records[4:])
        result, frame, _buffer = self.parse(without_limits)
        self.assertEqual(result, 1)
        self.assertFalse(frame.limits_present)
        row = Row()
        for bank, index in ((2, 0), (0, 3)):
            self.assertEqual(self.ccp.g6ts_pen_ccp_read_row(ct.byref(frame), bank, index, ct.byref(row)),
                             -errno.EINVAL)

    def test_last_lift_record_controls_the_block(self):
        data = b"".join(position_records(random.Random(63), 0x58, 7, 1, 7, 1))
        lift, other = record(0x63, b"\x01\0\0\0"), record(0x63, b"\x02\0\0\0")
        for block, expected in ((lift, 2), (data + lift, 2), (data + other + lift, 2),
                                (data + lift + other, 1), (data + bytes(4) + lift, 1),
                                (data + b"\xFF" + lift, 1)):
            result, frame, _ = self.parse(block)
            self.assertEqual(result, expected)
            if expected == 2:
                self.assertEqual(bytes(frame), bytes(ct.sizeof(frame)))

    def test_kernel_tracks_both_banks_through_loss_and_lift(self):
        rng = random.Random(0x34608)
        tracking = PositionTracking()
        tracker = Tracker()
        ring_codes = {}
        seen_ring = set()
        for case in range(512):
            phase = case % 48
            if phase == 0:
                self.assertEqual(self.parse(record(0x63, b"\x01\0\0\0"))[0], 2)
                self.ccp.g6ts_pen_ccp_reset(ct.byref(tracker))
                tracking.reset()
                ring_codes.clear()
            kind, size, start = (0x58, 96, 54) if case % 2 else (0x80, 100, 60)
            window_type = 7 + case % 2
            chip = window_type - 6 if phase % 8 else 0
            records = position_records(rng, kind, window_type, 2, case % 256, chip)
            jnr = bytearray(size)
            if phase == 0:
                jnr[start] = 1
                jnr[start + 9] = 1
            elif phase > 32:
                jnr[start:start + 12] = bytes(rng.choice((0, 1, 255)) for _ in range(12))
            records[0] = record(kind, jnr)
            data = b"".join(records)
            native_result, frame, _buffer = self.parse(data)
            self.assertEqual(native_result, 1)
            parsed = [asdict(item) for item in parse_vendor(data)]
            window = next(item["fields"] for item in parsed if item["kind"] == 0x5C)
            inputs = position_tracking_inputs(parsed, window)
            effective = tracking.update(inputs.banks, inputs.receiver_state)
            ring = inputs.observe_ring(ring_codes)
            evidence = (ct.c_uint8 * 2)()
            native_ring = self.ccp.g6ts_pen_ccp_track(ct.byref(tracker), ct.byref(frame), evidence)
            with self.subTest(case=case):
                self.assertEqual(tuple(tracker.hold), tracking.hold)
                self.assertEqual(tuple(evidence), evidence_bits(effective))
                self.assertEqual(native_ring, {None: 0, False: 1, True: 2}[ring])
            seen_ring.add(native_ring)
        self.assertEqual(seen_ring, {0, 1, 2})

    def test_kernel_integer_position_processing_matches_replay(self):
        rng = random.Random(0x35F28)
        outcomes = set()
        tilt_samples = 0
        limits = ((0, 67), (0, 45))
        for case in range(768):
            kind, window_type, window = (0x58, 0x80)[case % 2], 7 + case % 2, case & 255
            records = position_records(rng, kind, window_type, 2, window, window_type - 6)
            records[1] = record(0x5A, struct.pack("<136x4B5xBBx", 0, 0, 1, 1, window_type, window))
            records[3] = record(0x5D, struct.pack("<4x4B4x", *limits[0], *limits[1]))
            rows = []
            for bank, (low, high) in enumerate(limits):
                for group in range(2):
                    interior = 18 + 3 * bank + 2 * group
                    peak = interior if case % 4 == 0 else (low, high, interior)[(case // 3 + bank + group) % 3]
                    first = peak - 4
                    real = [rng.randint(-800, 800) for _ in range(9)]
                    imaginary = [rng.randint(-800, 800) for _ in range(9)]
                    real[4] = rng.randint(10000, 32000)
                    if group and case % 11 == 0:
                        real = imaginary = [0] * 9
                    if not group and case % 17 == 0:
                        peak += -1 if peak == high else 1
                    rows.append(DFT_BIN.pack(0, 0, *real, *imaginary, first, first + 8, peak, 0))
            payload = struct.pack("<IBBHBB2x", case, 2, window, 0, 0, window_type) + b"".join(rows)
            records[2] = record(0x5C, payload)
            data = b"".join(records)
            parsed = [asdict(item) for item in parse_vendor(data, include_dft_bins=True)]
            dft = next(item["fields"] for item in parsed if item["kind"] == 0x5C)
            inputs = position_tracking_inputs(parsed, dft)
            evidence = (ct.c_uint8 * 2)(*evidence_bits(inputs.banks))

            powers = tuple(dft[f"bank{bank}_bins"][0]["real"][4] ** 2
                           + dft[f"bank{bank}_bins"][0]["imaginary"][4] ** 2 for bank in range(2))
            stronger = max(powers)
            upper, lower = ((stronger - 1, 0), (stronger, stronger - 1), (stronger, stronger))[case % 3]
            gain_choices = (0.0, 0.0031, 0.11, 0.26, 0.49, 0.7, 0.999, 0.125)
            if case % 13 == 0:
                gain_choices += (0.000000002, 2.3, 19.61, 2**32)
            gains = tuple(tuple(tuple(rng.choice(gain_choices) for _ in range(2))
                                for _ in range(2)) for _ in range(3))
            ring_enabled = case % 5 != 0
            prefer_ring = case % 4 != 0
            tuning = PositionTuning(upper, lower)
            tuning.prefer_ring = prefer_ring
            for mode, banks in enumerate(gains):
                for bank, pair in enumerate(banks):
                    tuning.edge_gain[mode][bank][:] = struct.unpack("<2I", struct.pack("<2f", *pair))
            result, frame, _buffer = self.parse(data)
            self.assertEqual(result, 1)
            actual = Position()
            ring_status = 2 if ring_enabled else 1
            with self.subTest(case=case):
                self.assertEqual(self.ccp.g6ts_pen_prepare_position(
                    ct.byref(frame), ct.byref(tuning), ring_status, evidence, ct.byref(actual),
                ), 0)
                edge_mode = select_position_edge_mode(powers, inputs.receiver_state, upper, lower)
                expected = position_inputs_from_records(parsed, dft, gains[edge_mode], include_ring=ring_enabled)
                self.assertIsNotNone(expected)
                self.assertEqual(actual.edge_mode, edge_mode)
                peaks_match = all(position_peak_matches(row["powers"], row["first_antenna"],
                                                       row["peak_antenna"]) for row in expected[:2])
                self.assertEqual(actual.peaks_match, peaks_match)
                _, state, _ = select_position_mode(inputs.receiver_state, peaks_match, ring_enabled,
                                                  prefer_ring, inputs.banks)
                native_rows = tuple(actual.primary)
                if peaks_match:
                    tip = [self.check_wire_tip_fit(frame, actual.primary[bank], dft, bank, row, limits[bank], case)
                           for bank, row in enumerate(expected[:2])]
                ring = None
                if ring_enabled and peaks_match:
                    native_rows += tuple(actual.secondary)
                    ring = estimate_provisional_ring_position(
                        (expected[2]["powers"], expected[3]["powers"]),
                        (expected[0]["first_antenna"], expected[1]["first_antenna"]),
                    )
                    if ring is None:
                        state = 6
                    fits = [self.check_wire_ring_fit(frame, actual.secondary[bank], dft, bank, row, limits[bank], case)
                            for bank, row in enumerate(expected[2:])]
                    if all(axis is not None for axis in tip) and ring is not None:
                        tilt_samples += self.check_wire_tilt(tip, fits, actual.secondary, limits, case)
                for native, row in zip(native_rows, expected):
                    self.assertEqual(tuple(native.corrected), tuple(row["powers"]))
                    self.assertEqual(tuple(native.measured), tuple(row.get("measured_powers", row["powers"])))
                    self.assertEqual((native.first, native.peak), (row["first_antenna"], row["peak_antenna"]))
                self.assertEqual(actual.state, state)
                self.assertEqual(actual.ring_valid, ring is not None)
                self.assertEqual(tuple(actual.ring_q32), tuple(round(value * 2**32) for value in ring)
                                 if ring is not None else (0, 0))
                outcomes.add(state)
        self.assertEqual(outcomes, {1, 2, 5, 6})
        self.assertGreater(tilt_samples, 0)

    def check_wire_tip_fit(self, frame, initial, dft, bank, row, limits, case):
        raw = Row()
        index = frame.primary_rows[bank]
        self.assertEqual(self.ccp.g6ts_pen_ccp_read_row(ct.byref(frame), bank, index, ct.byref(raw)), 0)
        conditioned = PositionRow.from_buffer_copy(initial)
        center = initial.peak - initial.first
        flip_edges = case % 4 < 2
        baseline = Baseline(center, initial.peak, *limits, False, flip_edges)
        self.assertEqual(self.ccp.g6ts_pen_subtract_baseline(
            ct.byref(raw), ct.byref(conditioned), ct.byref(baseline),
        ), 0)

        samples = dft[f"bank{bank}_bins"][index]
        powers = tuple(row["powers"])
        expected_initial = PositionBaseline(samples["real"], samples["imaginary"],
                                            powers, tuple(row.get("measured_powers", powers)))
        expected_fit = adjust_position_baseline(expected_initial, row["peak_antenna"], center,
                                                row["peak_antenna"], limits, flip_edges=flip_edges)
        self.assertEqual(tuple(conditioned.measured), expected_fit.measured_powers)
        exponent, = struct.unpack("<f", struct.pack("<f", (0.61, 0.73, 0.89)[case % 3]))
        expected = centroid_3pt_power(expected_fit.measured_powers, center, initial.peak, exponent)
        fitted = self.fit_tip(conditioned.measured, initial.peak, center, exponent)
        if expected < 0.0:
            self.assertIsNone(fitted)
        else:
            self.assertIsNotNone(fitted)
            self.assertLessEqual(abs(fitted - round(expected * 2**32)), 1)
            self.assertEqual(self.scale_position(fitted, 407.0), scale_pen_antenna_centroid(expected, 407.0))
        return fitted

    def check_wire_ring_fit(self, frame, initial, dft, bank, row, limits, case):
        raw = Row()
        index = frame.secondary_rows[bank]
        self.assertEqual(self.ccp.g6ts_pen_ccp_read_row(ct.byref(frame), bank, index, ct.byref(raw)), 0)
        conditioned = PositionRow.from_buffer_copy(initial)
        flip_edges = case % 4 < 2
        baseline = Baseline(4, initial.peak, *limits, True, flip_edges)
        self.assertEqual(self.ccp.g6ts_pen_subtract_baseline(
            ct.byref(raw), ct.byref(conditioned), ct.byref(baseline),
        ), 0)

        samples = dft[f"bank{bank}_bins"][index]
        corrected = tuple(row["powers"])
        expected_initial = PositionBaseline(samples["real"], samples["imaginary"],
                                            corrected, tuple(row.get("measured_powers", corrected)))
        expected_fit = adjust_position_baseline(expected_initial, row["peak_antenna"], 4,
                                                row["peak_antenna"], limits, secondary=True,
                                                flip_edges=flip_edges)
        self.assertEqual(tuple(conditioned.corrected), expected_fit.powers)
        edge = case % 2 == 0
        native = RingFit()
        self.ccp.g6ts_pen_fit_ring(ct.byref(initial), ct.byref(conditioned), *limits, edge, ct.byref(native))
        expected = estimate_ring_position(
            expected_fit.powers, list(map(math.sqrt, expected_initial.powers)),
            list(map(math.sqrt, expected_initial.measured_powers)), row["peak_antenna"], limits,
            allow_edge_fit=edge,
        )
        self.assertEqual((native.center, native.antenna, native.measured),
                         (expected.center, expected.antenna, expected.measured_fit))
        self.assertEqual(native.valid, expected.centroid != -1.0)
        if native.valid:
            self.assertLessEqual(abs(native.centroid_q32 - round(expected.centroid * 2**32)), 1)
        return native, expected

    def baseline(self, row, peak, center, anchor, limits, secondary, flip_edges):
        raw, powers = Row(), PositionRow()
        raw.real[:], raw.imaginary[:] = row.real, row.imaginary
        raw.antennas[2] = peak
        powers.corrected[:], powers.measured[:] = row.powers, row.measured_powers
        baseline = Baseline(center, anchor, *limits, secondary, flip_edges)
        result = self.ccp.g6ts_pen_subtract_baseline(ct.byref(raw), ct.byref(powers), ct.byref(baseline))
        return result, PositionBaseline(tuple(raw.real), tuple(raw.imaginary),
                                        tuple(powers.corrected), tuple(powers.measured))

    def test_kernel_baseline_matches_replay(self):
        rng = random.Random(0x32B00)
        limits = (0, 45)
        paths = ((20, 20), (2, 2), (43, 43), (0, 0), (45, 45), (0, 105),
                 (1, 1), (44, 44), (0, 255), (47, 47))
        for case in range(4096):
            peak, anchor = paths[case % len(paths)]
            cycle = case // len(paths)
            secondary, flip_edges = bool(cycle & 1), bool(cycle & 2)
            center = (3, 4, 5)[cycle // 4 % 3]
            real = tuple(rng.randint(-32768, 32767) for _ in range(9))
            imaginary = tuple(rng.randint(-32768, 32767) for _ in range(9))
            if case % 7 == 0:
                # A /6 step can move an exact midpoint off a half-integer.
                real = (0, 1, 0, 0, 1, 0, 0, 0, 0)
                imaginary = (0, 10, 0, 0, 1, 0, 0, -7, 0)
            powers = tuple(r * r + i * i for r, i in zip(real, imaginary))
            measured = tuple(power if 0 <= peak + index - 4 <= 45 else 0
                             for index, power in enumerate(powers))
            row = PositionBaseline(real, imaginary, powers, measured)
            expected = adjust_position_baseline(row, peak, center, anchor, limits,
                                                secondary=secondary, flip_edges=flip_edges)
            self.assertEqual(self.baseline(row, peak, center, anchor, limits, secondary, flip_edges),
                             (0, expected), f"baseline case {case}")
        self.assertEqual(self.baseline(row, 20, 2, 20, limits, False, False), (-errno.EINVAL, row))
        self.assertEqual(self.baseline(row, 20, 4, 20, limits[::-1], False, False), (-errno.EINVAL, row))

    def fit_ring(self, corrected, measured, conditioned, peak, limits, edge):
        initial, search = PositionRow(), PositionRow()
        initial.corrected[:], initial.measured[:], initial.peak = corrected, measured, peak
        if conditioned is not None:
            search.corrected[:] = conditioned
        actual = RingFit()
        self.ccp.g6ts_pen_fit_ring(ct.byref(initial), ct.byref(search) if conditioned is not None else None,
                                 *limits, edge, ct.byref(actual))
        return actual

    def test_kernel_ring_fit_preserves_search_and_centroid_inputs(self):
        rng = random.Random(0x2D408)
        limits = 0, 67
        for case in range(4096):
            peak = (0, 1, 12, 64, 67)[case % 5]
            correct = [rng.getrandbits(32) for _ in range(9)]
            if case % 11 == 0:
                correct = [rng.choice((0, 1, 2, 3, 4, 9, 16, 25)) for _ in range(9)]
            if case % 13 == 0:
                correct = [correct[0]] * 9
            measured = [power if 0 <= peak + i - 4 <= 67 else 0 for i, power in enumerate(correct)]
            conditioned = [rng.getrandbits(32) for _ in range(9)] if case & 1 else None
            edge = bool(case & 2)
            expected = estimate_ring_position(
                correct if conditioned is None else conditioned, list(map(math.sqrt, correct)),
                list(map(math.sqrt, measured)), peak, limits, allow_edge_fit=edge,
            )
            actual = self.fit_ring(correct, measured, conditioned, peak, limits, edge)
            self.assertEqual((actual.center, actual.antenna, actual.measured),
                             (expected.center, expected.antenna, expected.measured_fit), f"ring case {case}")
            if expected.centroid == -1.0 and (not actual.valid or actual.centroid_q32 == -2**32):
                continue
            if not -2**31 < expected.centroid < 2**31:
                self.assertFalse(actual.valid, f"degenerate ring case {case}")
                continue
            self.assertTrue(actual.valid, f"ring case {case}")
            self.assertLessEqual(abs(actual.centroid_q32 - round(expected.centroid * 2**32)), 1,
                                 f"ring case {case}")

    def fit_tip(self, powers, peak, center, exponent):
        row = PositionRow()
        row.peak = peak
        row.measured[:] = powers
        exponent_bits, = struct.unpack("<I", struct.pack("<f", exponent))
        centroid = ct.c_int64()
        valid = self.ccp.g6ts_pen_fit_tip(ct.byref(row), center, exponent_bits, ct.byref(centroid))
        return centroid.value if valid else None

    def scale_position(self, centroid_q32, scale):
        scale_bits, = struct.unpack("<I", struct.pack("<f", scale))
        units = ct.c_uint32()
        valid = self.ccp.g6ts_pen_scale_position(centroid_q32, scale_bits, ct.byref(units))
        return units.value if valid else None

    def test_kernel_tip_fit_and_panel_scale(self):
        rng = random.Random(0x2A5F8)
        for case in range(4096):
            peak = rng.randrange(68)
            center = case % 9
            exponent, = struct.unpack("<f", struct.pack("<f", rng.uniform(0.5, 2.0)))
            scale = rng.choice((1.0, 399.11, 1024.0))
            powers = [rng.getrandbits(32) for _ in range(9)]
            if case % 11 == 0:
                powers = [rng.choice((0, 1, 2, 3, 9, 25)) for _ in range(9)]
            if case % 13 == 0:
                powers = [powers[0]] * 9
            expected = centroid_3pt_power(powers, center, peak, exponent)
            actual = self.fit_tip(powers, peak, center, exponent)
            if expected < 0:
                self.assertIsNone(actual, f"tip case {case}")
                continue
            self.assertIsNotNone(actual, f"tip case {case}")
            self.assertLessEqual(abs(actual - round(expected * 2**32)), 1, f"tip case {case}")
            self.assertEqual(self.scale_position(actual, scale), scale_pen_antenna_centroid(expected, scale),
                             f"tip case {case}")

        self.assertIsNone(self.fit_tip([1, 2, 3] * 3, 4, 4, 0.0))
        self.assertIsNone(self.scale_position(-1, 1.0))
        self.assertIsNone(self.scale_position(2**63 - 1, 2**32))
        self.assertEqual(self.scale_position(2**31, 1.0), 1)
        self.assertEqual(self.scale_position(2**31 - 1, 1.0), 0)

    def estimate_pressure(self, frame, previous, digital_only=False):
        output = Pressure()
        cache = (ct.c_uint16 * 2)(*previous)
        result = self.ccp.g6ts_pen_estimate_pressure(ct.byref(frame), cache, digital_only, ct.byref(output))
        return result, output, tuple(cache)

    def test_kernel_coarse_pressure_from_complete_wire_windows(self):
        rng = random.Random(0x359C0)
        previous = (0, 0)
        for case in range(2048):
            kind = (0x58, 0x80)[case % 2]
            powers = [[rng.getrandbits(32 if case % 3 else 3) for _ in range(6)] for _ in range(2)]
            if case % 21 == 0:
                powers[case % 2] = [0] * 6
            masks = tuple(rng.choice((rng.getrandbits(16 if kind == 0x58 else 32), 0, 0x40, 1, 0x3F))
                          for _ in range(2))
            records = pressure_records(powers, masks, kind, case % 256, (6, 16)[case % 2])
            if case % 3 == 0:
                records.pop()
            rng.shuffle(records)
            block = b"".join(records)
            result, frame, buffer = self.parse(block)
            self.assertEqual(result, 3)
            self.assertEqual(tuple(frame.frequency_mask), masks)
            self.assertEqual(frame.digital_receiver_mode, 3)
            payload = {entry.kind: ct.addressof(buffer) + entry.offset + 4 for entry in parse_vendor(block)}
            self.assertEqual((frame.reference_power, frame.reference_amplitude, frame.reference_threshold),
                             (payload[0x5A], payload[0x59], payload.get(0x81)))
            expected = [estimate_pressure_bank(power, mask, previous_index=prior) if mask & 0x7f else None
                        for power, mask, prior in zip(powers, masks, previous)]
            for digital in (False, True):
                result, actual, cache = self.estimate_pressure(frame, previous, digital)
                self.assertEqual(result, 0)
                for got, want in zip(actual.banks, expected):
                    self.assertEqual((got.present, got.index, got.peak),
                                     (True, want.index, want.peak_bin) if want is not None else (False, 0, 0),
                                     f"coarse case {case}")
                coarse, refinement = select_pressure_refinement(*expected, digital_only=digital)
                self.assertEqual((actual.index, actual.refinement_bin),
                                 (coarse, -1 if refinement is None else refinement))
            self.assertEqual(cache, tuple(want.index if want else prior for want, prior in zip(expected, previous)))
            previous = cache

        result, frame, _buffer = self.parse(b"".join(records) + record(0x63, bytes((1, 0, 0, 0))))
        self.assertEqual(result, 2)
        self.assertEqual(self.estimate_pressure(frame, previous)[0], -errno.EINVAL)
        for kind in (0x59, 0x5E, 0x5A, 0x5C, 0x5F, 0x62, 0x80):
            result, frame, _buffer = self.parse(b"".join(item for item in records if item[0] != kind))
            self.assertEqual(result, 0)
            self.assertEqual(bytes(frame), bytes(ct.sizeof(frame)))

    def test_kernel_pressure_refinement_and_identity_scale(self):
        for coarse in (0, 1, 7, 8, 15, 16, 31, 32, 127, 128, 247, 254, 255, 256):
            for word in range(64):
                bits = [(word >> bit) & 1 for bit in range(5, -1, -1)]
                for confidence in range(64):
                    valid = [bool(confidence & (1 << bit)) for bit in range(5, -1, -1)]
                    expected = combine_hybrid_pressure_10bit(coarse, bits, valid)
                    actual = self.ccp.g6ts_pen_refine_pressure(coarse, word, confidence, False, True)
                    self.assertEqual(actual, expected)
                    self.assertEqual(self.ccp.g6ts_pen_scale_pressure(actual), scale_pressure_internal(expected))
                    if coarse == 0:
                        expected = combine_hybrid_pressure_10bit(0, bits, valid, True)
                        self.assertEqual(self.ccp.g6ts_pen_refine_pressure(0, word, confidence, True, True), expected)
                        self.assertEqual(self.ccp.g6ts_pen_refine_pressure(0, word, confidence, True, False), 0)
        self.assertEqual(self.ccp.g6ts_pen_scale_pressure(0xffff), 0xffff)

    def decode_pressure(self, frame, tuning):
        config = PressureFskConfig(gain=tuning.gain, single_carrier_scale=tuning.lone_power_scale)
        for pair, values in zip(config.carriers, tuning.carriers):
            pair[:] = [255 if row is None else row for row in values]
        symbols = PressureSymbols()
        result = self.ccp.g6ts_pen_decode_pressure(ct.byref(frame), ct.byref(config), ct.byref(symbols))
        return result, symbols

    def finish_pressure(self, coarse, symbols, threshold, digital, present=True):
        threshold_bits, = struct.unpack("<I", struct.pack("<f", threshold))
        return self.ccp.g6ts_pen_finish_pressure(coarse, ct.byref(symbols) if symbols is not None else None,
                                                threshold_bits, digital, present)

    def test_kernel_pressure_decodes_symbols_from_wire_and_scales_the_result(self):
        rng = random.Random(0x26910)
        tuning = PressureFskTuning(((0, 1), (2, 3), (4, 5), (None, 6), (None, 7), (None, 8)), 10, 10)
        for case in range(512):
            real = tuple(rng.randrange(85, 145) for _ in range(6))
            tail = tuple(90 if case & (1 << index) else 1 for index in range(3))
            tones = [FskTone(16, (power,) * 9, (0,) * 9) for power in real + tail + (0,) * 7]
            banks = tones, [FskTone(32, tone.real, tone.imaginary) for tone in tones]
            reference = [rng.randrange(2**32) for _ in range(32)]
            amplitudes = [rng.randrange(1 << 16) if case & 1 else rng.randrange(22, 45) for _ in range(32)]
            thresholds = tuple(rng.randrange(1, 6) for _ in range(8))
            records = fsk_pressure_records(banks, reference, amplitudes, thresholds,
                                           (0x58, 0x80)[case % 2], case % 256)
            block = b"".join(records)
            result, frame, _buffer = self.parse(block)
            self.assertEqual(result, 3)
            replay = [asdict(r) for r in parse_vendor(block, include_dft_bins=True)]
            window = next(r["fields"] for r in replay if r["kind"] == 0x5C)
            bits, strengths = decode_pressure_records(replay, window, tuning)
            result, actual = self.decode_pressure(frame, tuning)
            self.assertEqual(result, 0, f"pressure FSK case {case}")
            self.assertEqual(tuple(actual.strength), tuple(strengths))
            self.assertEqual(actual.word, int("".join(map(str, bits)), 2))
            coarse = rng.randrange(257)
            for digital in (False, True):
                expected = combine_hybrid_pressure_10bit(coarse, bits, [abs(s) > 4 for s in strengths], digital)
                self.assertEqual(self.finish_pressure(coarse, actual, 16.0, digital),
                                 scale_pressure_internal(expected))

        for block in (b"".join(records[:-1]), b"".join(records[:-1] + [record(0x81, bytes(16))])):
            result, frame, _buffer = self.parse(block)
            self.assertEqual(result, 3)
            status, actual = self.decode_pressure(frame, tuning)
            self.assertEqual(status, -errno.ENODATA)
            self.assertEqual(bytes(actual), bytes(ct.sizeof(actual)))

        records = fsk_pressure_records(banks, reference, amplitudes, thresholds, 0x80, 9, (0xFFFF, 0xFFFF), 1)
        result, frame, _buffer = self.parse(b"".join(records))
        self.assertEqual(result, 3)
        self.assertEqual(self.decode_pressure(frame, tuning)[0], -errno.ENODATA)

    def test_kernel_pressure_confidence_uses_rounded_binary32_magnitude_and_root(self):
        symbols = PressureSymbols((ct.c_int32 * 6)(-2**31, 16777217, -4, 5, 8, 0), 0x2d)
        for threshold in (-0.0, 0.0, 0.99999994, 16.0, 24.999998, 25.0, 2**48, 2**62):
            valid = pressure_symbol_confidence(symbols.strength, threshold)
            bits = [(symbols.word >> bit) & 1 for bit in range(5, -1, -1)]
            for digital in (False, True):
                expected = combine_hybrid_pressure_10bit(85, bits, valid, digital)
                self.assertEqual(self.finish_pressure(85, symbols, threshold, digital),
                                 scale_pressure_internal(expected))
        self.assertEqual(self.finish_pressure(85, None, 16.0, True, False), 0)
        self.assertEqual(self.finish_pressure(85, None, 16.0, True, True), 0xffff)

    def tilt_tuning(self, pitch, margins, model, flip):
        values = (*pitch, PEN_MODEL_GEOMETRY[pen_model_class(model)][0], *margins)
        px, py, inverse, ring_margin, tip_margin = struct.unpack("<5I", struct.pack("<5f", *values))
        return TiltTuning((ct.c_uint32 * 2)(px, py), inverse, ring_margin, tip_margin, *flip)

    def polar_angles(self, offset, pitch, model, flip):
        tuning = self.tilt_tuning(pitch, (0.0, 0.0), model, flip)
        difference = (ct.c_int64 * 2)(*(round(value * 2**32) for value in offset))
        out = Tilt()
        result = self.ccp.g6ts_pen_polar_angles(difference, ct.byref(tuning), ct.byref(out))
        return result, (out.tilt, out.azimuth)

    def tilt_from_ring(self, tip, rings, powers, limits, margins, pitch, model, flip):
        tuning = self.tilt_tuning(pitch, margins, model, flip)
        reference = (ct.c_int64 * 2)(*(round(value * 2**32) for value in tip))
        fits = (RingFit * 2)(*(RingFit(0, ring.antenna, ring.center, False, False) for ring in rings))
        rows = (PositionRow * 2)()
        for row, power in zip(rows, powers):
            row.corrected[:] = power
        low, high = ((ct.c_uint8 * 2)(*bounds) for bounds in zip(*limits))
        out = Tilt()
        result = self.ccp.g6ts_pen_tilt_from_ring(reference, fits, rows, low, high,
                                                 ct.byref(tuning), ct.byref(out))
        return result, (out.tilt, out.azimuth)

    def check_wire_tilt(self, tip, fits, rows, limits, case):
        margins, pitch = (1.0, 1.5), (4.0879, 4.0576)
        model = (0, 8, 0x10, 0x13)[case % 4]
        flip = bool(case & 4), bool(case & 8)
        tuning = self.tilt_tuning(pitch, margins, model, flip)
        native, expected = zip(*fits)
        low, high = ((ct.c_uint8 * 2)(*bounds) for bounds in zip(*limits))
        out = Tilt()
        result = self.ccp.g6ts_pen_tilt_from_ring((ct.c_int64 * 2)(*tip), (RingFit * 2)(*native),
                                                 rows, low, high, ct.byref(tuning), ct.byref(out))
        reference = standard_tilt_from_ring(
            tuple(value / 2**32 for value in tip), expected, tuple(row.corrected for row in rows), limits,
            margins, pitch, model, flip_x=flip[0], flip_y=flip[1],
        )
        self.assertEqual((out.tilt, out.azimuth), reference)
        return result

    def test_kernel_tilt_angles_match_the_standard_route(self):
        rng = random.Random(0x2D650)
        pitch = 4.0879, 4.0576
        for case in range(8192):
            offset = tuple(rng.choice((0.0, rng.randrange(-12288, 12289) / 4096.0)) for _ in range(2))
            model = (0, 8, 0x10, 0x13)[case % 4]
            flip = bool(case & 4), bool(case & 8)
            expected = calculate_standard_polar_tilt_azimuth(*offset, model, *pitch, *flip)
            self.assertEqual(self.polar_angles(offset, pitch, model, flip), (True, expected), f"tilt case {case}")

    def test_kernel_refits_ring_and_checks_both_tilt_margins(self):
        rng = random.Random(0x2D650)
        limits, margins, pitch = ((0, 67), (2, 45)), (0.75, 1.5), (4.0879, 4.0576)
        accepted = 0
        for case in range(4096):
            rings = tuple(RingPosition(rng.randrange(1, 8), rng.choice((lo, lo + 1, hi - 1, hi, 20)),
                                       -1.0, False) for lo, hi in limits)
            tip = tuple(ring.antenna + rng.randrange(-256, 257) / 256 for ring in rings)
            powers = tuple([rng.getrandbits(32) for _ in range(9)] for _ in range(2))
            model = (0, 8, 0x10, 0x13)[case % 4]
            flip = bool(case & 4), bool(case & 8)
            expected = standard_tilt_from_ring(tip, rings, powers, limits, margins, pitch, model,
                                               flip_x=flip[0], flip_y=flip[1])
            result, actual = self.tilt_from_ring(tip, rings, powers, limits, margins, pitch, model, flip)
            self.assertEqual(actual, expected, f"ring tilt case {case}")
            self.assertIs(result, actual != (0xffff, 0xffff))
            accepted += result
        self.assertTrue(0 < accepted < 4096)

    def cartesian_tilt(self, angles, swap):
        tilt = Tilt(*angles)
        x, y = ct.c_int16(), ct.c_int16()
        self.ccp.g6ts_pen_cartesian_tilt(ct.byref(tilt), swap, ct.byref(x), ct.byref(y))
        return x.value, y.value

    def build_report(self, state, sample, mode, orientation, maxima, swap_tilt):
        source = ReportSample(*sample.coordinates, sample.sample_kind, sample.button, sample.eraser_switch,
                              Tilt(*sample.polar_tilt), sample.pressure, sample.scan_time,
                              sample.contact_state, sample.status)
        geometry = ReportGeometry(*maxima, orientation is not None, *(orientation or (False, False, False)),
                                  swap_tilt)
        report = PenReportEvent()
        self.ccp.g6ts_pen_build_report(ct.byref(state), ct.byref(source), mode, ct.byref(geometry),
                                       ct.byref(report))
        return report

    def test_kernel_cartesian_tilt_matches_replay(self):
        rng = random.Random(0x6E498)
        for case in range(8192):
            angles = (rng.choice((0, 8999, 9000, 65535, rng.randrange(9000), rng.randrange(65536))),
                      rng.choice((0, 9000, 18000, 27000, 36000, 65535, rng.randrange(65536))))
            swap = bool(case & 1)
            expected = polar_to_cartesian_tilt_centideg(*angles, swap_xy=swap)
            actual = self.cartesian_tilt(angles, swap)
            if angles[1] in (0, 9000, 18000, 27000, 36000):
                self.assertLessEqual(max(abs(a - b) for a, b in zip(actual, expected)), 1,
                                     f"cardinal tilt case {case}")
            else:
                self.assertEqual(actual, expected, f"Cartesian tilt case {case}")

    def test_kernel_report_sequences_keep_scan_state_and_receiver_flags(self):
        rng = random.Random(0xF610)
        state = ReportState()
        last_scan = 0
        previous = PreparedPenSample((0, 0), 0, (0, 0), 0, 0, 0)
        flags = set()
        maxima = (27388, 18258)
        for case in range(4096):
            sample = PenReceiverSample(
                (rng.randrange(-100, 28000), rng.randrange(-100, 19000)), rng.randrange(65536),
                (rng.choice((65535, rng.randrange(8001))), rng.randrange(36001)),
                (last_scan + rng.choice((-151, -150, -149, -1, 0, 1, 500, 65535))) & 65535,
                rng.randrange(6), rng.randrange(4), rng.randrange(5), rng.randrange(3), rng.randrange(256),
            )
            mode = case % 4
            orientation = None if case % 3 == 0 else tuple(bool(case & mask) for mask in (4, 8, 16))
            swap = bool(case & 32)
            expected = prepare_pen_sample(sample, previous, mode)
            result = prepare_pen_report(expected.coordinates, expected.pressure, expected.polar_tilt,
                                        expected.flags, expected.scan_time, last_scan,
                                        swap_tilt_axes=swap, orientation=orientation, axis_maxima=maxima)
            actual = self.build_report(state, sample, mode, orientation, maxima, swap)
            self.assertEqual((actual.x, actual.y, actual.flags, actual.pressure, actual.scan_time),
                             (result.x, result.y, result.flags, result.pressure, result.scan_time))
            self.assertEqual((actual.tilt_x, actual.tilt_y), (result.x_tilt, result.y_tilt))
            self.assertEqual((state.previous.status, state.previous.scan_time, state.last_scan),
                             (expected.status, expected.scan_time, result.next_scan_time))
            flags.add(actual.flags)
            last_scan = result.next_scan_time
            previous = expected
        self.assertEqual(flags, {0, 1, 3, 5, 7, 9, 17, 25})

    def stream_ingest(self, state, data, profile=None):
        buffer = ct.create_string_buffer(data)
        return self.ccp.g6ts_pen_stream_ingest(ct.byref(state), buffer, len(data), profile)

    def test_kernel_stream_routes_complete_heat_reports_and_resets_on_lift(self):
        state = Stream()
        touch = (0x0100, bytes(32))
        nsr = (0xff00, record(0x04, bytes((1, 0, 0, 0, 44, 0, 0, 0))))
        lift = (0xff00, record(0x63, b"\x01\x00\x00\x00"))
        records = position_records(random.Random(12), 0x58, 7, 2, 12, 1)
        jnr = bytearray(96)
        jnr[54] = 1
        records[0] = record(0x58, jnr)
        position = (0xff00, b"".join(records))
        pressure = (0xff00, b"".join(pressure_records([[0] * 6, [1] * 6], (0x3f, 0x3f), 0x80, 13, 6)))
        self.assertEqual(self.stream_ingest(state, capimg(10, [touch, nsr], capimg(10, [position]))), 0)
        self.assertEqual((state.position_windows, state.pressure_windows), (0, 0))
        self.assertEqual(self.stream_ingest(state, capimg(12, [touch, position, pressure])), 2)
        self.assertEqual((state.position_windows, state.pressure_windows, state.lift_windows), (1, 1, 0))
        self.assertEqual((state.last_position_scan, state.last_pressure_scan), (12, 12))
        self.assertEqual(tuple(state.tracker.hold), (20, 0))
        self.assertNotEqual(state.ring, 0)
        self.assertEqual(self.stream_ingest(state, capimg(13, [nsr, lift])), 1)
        self.assertEqual((state.last_position_scan, state.last_pressure_scan, state.ring), (0, 0, 0))
        self.assertEqual(tuple(state.tracker.hold), (0, 0))
        self.assertEqual((state.position_windows, state.pressure_windows, state.lift_windows), (1, 1, 1))

        self.assertEqual(self.stream_ingest(state, capimg(14, [position])), 1)
        broken_vendor = capimg(15, [position, (0xff00, b"\x63\0\x04\0")])
        broken_envelope = bytearray(capimg(16, [pressure, touch]))
        struct.pack_into("<I", broken_envelope, len(broken_envelope) - 39, 4096)
        for broken in (broken_vendor, bytes(broken_envelope), b""):
            self.assertLess(self.stream_ingest(state, broken), 0)
            self.assertEqual((state.position_windows, state.pressure_windows, state.lift_windows), (2, 1, 1))
            self.assertEqual((state.last_position_scan, state.last_pressure_scan, state.ring), (0, 0, 0))
        self.assertEqual(state.malformed_reports, 3)
        self.ccp.g6ts_pen_stream_reset(ct.byref(state))
        self.assertEqual(state.malformed_reports, 3)

    def lifecycle_update(self, state, timing, sample):
        present = self.ccp.g6ts_pen_lifecycle_update(
            ct.byref(state), ct.byref(LifecycleTiming(*timing)), ct.byref(LifecycleSample(*sample)),
        )
        return state.phase, state.loss, state.suspension, present

    def test_kernel_lifecycle_debounces_ink_loss_and_lift(self):
        state = Lifecycle()
        timing = (2, 3, 4, 3, 5)
        seq = (
            (0, True, 0, False, True, (1, 0, 0, True)),
            (1, True, 0, False, True, (3, 0, 0, True)),
            (1, True, 0, False, True, (2, 0, 0, True)),
            (2, True, 0, False, True, (5, 0, 1, True)),
            (2, True, 0, False, True, (5, 0, 2, True)),
            (2, True, 0, False, True, (1, 0, 3, True)),
            (0, False, 0, False, False, (1, 1, 3, False)),
            (0, True, 5, True, True, (1, 2, 3, False)),
            (0, True, 0, False, False, (0, 3, 3, False)),
            (0, True, 8, False, True, (0, 3, 3, False)),
            (0, True, 0, False, True, (1, 0, 3, True)),
            (1, True, 0, False, True, (3, 0, 3, True)),
            (1, True, 7, False, True, (0, 0, 3, False)),
        )
        for position, near, role, restrict, motion, expected in seq:
            self.assertEqual(self.lifecycle_update(state, timing,
                             (1, 0, role, 6, position, 0, False, near, restrict, motion)), expected)

    def test_kernel_pen_motion_gate_uses_strict_radius_and_skipped_frames(self):
        state = PenMotion()
        config = MotionTuning(10, 5, 0x3F000000)

        def update(waiting, frame, x, y):
            return self.ccp.g6ts_pen_motion_update(ct.byref(state), ct.byref(config), waiting, frame, x, y)

        self.assertTrue(update(True, 254, 100, 100))
        self.assertTrue(state.anchored)
        self.assertFalse(update(False, 255, 106, 108))
        self.assertEqual((state.x, state.y, state.last_frame, state.anchored), (100, 100, 254, True))
        self.assertTrue(update(False, 0, 108, 100))
        self.assertEqual((state.velocity_x, state.velocity_y, state.anchored), (0x40800000, 0, False))
        # Predict 120 after three frames. The radius is 5 + trunc(4 * 0.5) = 7.
        self.assertFalse(update(False, 3, 127, 100))
        self.assertEqual((state.x, state.last_frame), (108, 0))
        self.assertTrue(update(False, 3, 126, 100))
        self.assertEqual((state.x, state.velocity_x), (126, 0x40C00000))
        self.assertTrue(update(False, 3, 127, 100))
        self.assertEqual((state.velocity_x, state.velocity_y), (0x7F800000, 0x7FC00000))
        self.assertTrue(update(True, 4, -10, -20))
        self.assertEqual((state.velocity_x, state.velocity_y, state.anchored), (0, 0, True))

    def test_kernel_pen_tracking_does_not_use_lift_or_idle_as_motion_anchors(self):
        state = PenTracking()
        state.frame = 254
        config = MotionTuning(10, 5, 0x3F000000)
        timing = LifecycleTiming(2, 3, 4, 3, 5)

        def update(role, x):
            sample = LifecycleSample(1, 0, role, 6, 0, 0, False, True, False, False)
            return self.ccp.g6ts_pen_lifecycle_track(ct.byref(state), ct.byref(timing), ct.byref(config),
                                                    ct.byref(sample), x, 0)

        self.assertTrue(update(0, 100))
        self.assertEqual((state.frame, state.motion.last_frame), (255, 255))
        self.assertFalse(update(8, 999))
        self.assertEqual((state.frame, state.motion.x, state.lifecycle.phase), (0, 100, 1))
        self.assertFalse(update(7, 999))
        self.assertEqual((state.frame, state.motion.x, state.lifecycle.phase), (1, 100, 0))
        self.assertTrue(update(0, 110))
        self.assertEqual((state.frame, state.motion.x, state.motion.last_frame, state.motion.anchored),
                         (2, 110, 2, True))

    def test_kernel_queues_a_single_release_after_tracked_ink(self):
        state = PenTracking()
        config = MotionTuning(10, 5, 0x3F000000)
        timing = LifecycleTiming(2, 3, 4, 3, 5)
        previous = ReportState()
        geometry = ReportGeometry(27388, 18258)
        steps = (
            (8, 0, 0, 0, None),
            (0, 0, 2, 0, (1, 0, 5, 0)),
            (5, 1, 3, 1, (3, 2, 9, 0)),
            (5, 1, 3, 1, (2, 1, 25, 400)),
            (5, 1, 1, 0, (2, 1, 3, 400)),
            (7, 0, 0, 0, (0, 0, 0, 0)),
            (8, 0, 0, 0, None),
        )
        for scan, (role, position, mode, eraser, expected) in enumerate(steps):
            sample = LifecycleSample(mode, eraser, role, 6, position, 0, False, True, False, False)
            pen = ReportSample(x=100, y=200, pressure=400, scan_time=scan, status=7)
            queued = self.ccp.g6ts_pen_lifecycle_queue(
                ct.byref(state), ct.byref(timing), ct.byref(config), ct.byref(sample), 6, -5, ct.byref(pen),
            )
            self.assertEqual(queued, expected is not None)
            if not queued:
                continue
            report = PenReportEvent()
            self.ccp.g6ts_pen_build_report(ct.byref(previous), ct.byref(pen), 0, ct.byref(geometry),
                                          ct.byref(report))
            self.assertEqual((pen.kind, pen.contact_state, report.flags, report.pressure), expected)
            self.assertEqual((report.x, report.y, previous.previous.status), (100, 200, 7))

    def test_kernel_button_downlink_holds_tool_over_three_failed_words(self):
        state = ButtonState()
        first = (15, 14, 13, 12, 7, 6, 5, 4)
        second = (11, 10, 9, 8, 3, 2, 1, 0)

        def decode(word, strengths):
            halves = [ButtonHalf((ct.c_int32 * 8)(*(strengths[i] for i in order)),
                                 sum(word[i] << j for j, i in enumerate(order)))
                      for order in (first, second)]
            return self.decode_button(state, *halves, 100, 100)

        pressed = encode_hamming16_11_odd(6, (0, 1, 0, 0, 0, 0))
        good, weak = [64] * 16, [0] * 16
        decoded = decode(pressed, good)
        self.assertEqual((decoded.valid, decoded.decoded, decoded.code), (True, True, 3))
        for expected in (3, 3, 3, 1):
            decoded = decode(pressed, weak)
            self.assertEqual((decoded.valid, decoded.decoded, decoded.code), (True, False, expected))
        released = encode_hamming16_11_odd(6, (0, 0, 0, 0, 0, 0))
        self.assertEqual(decode(released, good).code, 0)
        other = encode_hamming16_11_odd(4, (0, 1, 0, 0, 0, 0))
        self.assertFalse(decode(other, good).valid)

    def test_kernel_pen_tool_selection_drives_lifecycle_report(self):
        tuning = ControlTuning(4, 8)
        controls, tracking, report_state = Controls(), PenTracking(), ReportState()
        timing, motion = LifecycleTiming(2, 3, 4, 3, 5), MotionTuning(10, 5, 0)
        geometry = ReportGeometry(27388, 18258)
        physical = ControlSample(1, 1, 0, 0, 1, 0, False, False)
        self.ccp.g6ts_pen_controls_update(ct.byref(controls), ct.byref(tuning), ct.byref(physical),
                                         ct.byref(ButtonMessage()))
        self.assertEqual((controls.tool, controls.physical_tool, controls.invert), (0, 2, 1))
        digital = ControlSample(role=4)
        for code, expected in ((1, 5), (3, 5), (2, 9), (0, 1)):
            self.ccp.g6ts_pen_controls_update(ct.byref(controls), ct.byref(tuning), ct.byref(digital),
                                             ct.byref(ButtonMessage(code, True)))
            lifecycle = LifecycleSample(controls.tool, controls.invert, 0, 6, 0, 0, False, True, False, False)
            pen = ReportSample(x=100, y=200)
            self.assertTrue(self.ccp.g6ts_pen_lifecycle_queue(
                ct.byref(tracking), ct.byref(timing), ct.byref(motion), ct.byref(lifecycle), 0, 0, ct.byref(pen),
            ))
            event = PenReportEvent()
            self.ccp.g6ts_pen_build_report(ct.byref(report_state), ct.byref(pen), 0, ct.byref(geometry),
                                          ct.byref(event))
            self.assertEqual(event.flags, expected)

    def test_kernel_type10_frames_use_saved_button_mode_and_keep_wire_counter(self):
        tuning = ButtonFskConfig(gain=10)
        for symbol in range(8):
            tuning.carriers[symbol][:] = (2 * symbol, 2 * symbol + 1)
        banks = tuple([FskTone(start, (amplitude,) * 9, (0,) * 9) for amplitude in (100, 130) * 8]
                      for start in (15, 25))
        powers = [tone.power_at(4) for bank in banks for tone in bank]
        records = fsk_pressure_records(banks, powers, [30] * 32, [1] * 8, 0x58, 6,
                                       masks=(0, 0), digital_mode=0, window_type=10)
        general = record(0x57, struct.pack("<I60x", 0xFFFFFFFF))
        block = general + b"".join(records)
        result, frame, buffer = self.parse(block)
        self.assertEqual(result, 4)
        self.assertEqual((frame.window_type, frame.digital_receiver_mode, frame.frame_counter_present,
                          frame.frame_counter), (10, 0, True, 0xFFFFFFFF))
        half = ButtonHalf()
        self.assertEqual(self.ccp.g6ts_pen_decode_button_half(ct.byref(frame), ct.byref(tuning), 0,
                                                             ct.byref(half)), -errno.ENODATA)
        self.assertEqual(self.ccp.g6ts_pen_decode_button_half(ct.byref(frame), ct.byref(tuning), 3,
                                                             ct.byref(half)), 0)
        self.assertEqual((half.bits, tuple(half.strength)), (255, (34,) * 8))
        self.assertEqual(self.parse(general + b"".join(records[2:]))[0], 0)

        stream = Stream()
        self.assertEqual(self.stream_ingest(stream, capimg(6, [(0xff00, block)])), 1)
        self.assertEqual((stream.position_windows, stream.pressure_windows, stream.button_windows,
                          stream.last_button_scan), (0, 0, 1, 6))
        self.ccp.g6ts_pen_stream_reset(ct.byref(stream))
        self.assertEqual((stream.button_windows, stream.last_button_scan), (1, 0))

    def test_kernel_stream_pairs_button_halves_using_window_cycle_and_clears_on_fault(self):
        profile = ButtonProfile(ButtonFskConfig(gain=10), 100, 100)
        for symbol in range(8):
            profile.fsk.carriers[symbol][:] = (2 * symbol, 2 * symbol + 1)
        stream = Stream()
        word = encode_hamming16_11_odd(6, (0, 1, 0, 0, 0, 0))
        orders = ((15, 14, 13, 12, 7, 6, 5, 4), (11, 10, 9, 8, 3, 2, 1, 0))

        def window(scan, cycle, half, *, marker=False, thresholds=True, chip=4):
            bank = [FskTone(15, (amp,) * 9, (0,) * 9) for index in orders[half]
                    for amp in ((100, 180) if word[index] else (180, 100))]
            powers = [tone.power_at(4) for tone in bank * 2]
            packets = fsk_pressure_records(
                (bank, bank), powers, [30] * 32, [1] * 8, 0x80, scan, cycle=cycle,
                digital_mode=3 if marker else 0, window_type=6 if marker else 10, chip=0 if marker else chip,
            )
            general = record(0x57, struct.pack("<I60x", scan + 0x12340000))
            if marker:
                packets.append(record(0x5b, bytes(464)))
            if not thresholds:
                packets.pop()
            return capimg(scan, [(0xff00, general + b"".join(packets))])

        def ingest(scan, cycle, half, **kwargs):
            return self.stream_ingest(stream, window(scan, cycle, half, **kwargs), ct.byref(profile))

        self.assertEqual(ingest(1, 7, 0, marker=True), 0)
        self.assertEqual(ingest(2, 7, 0, chip=2), 1)
        self.assertFalse(stream.button.expect_second)
        self.assertEqual(ingest(2, 7, 0), 1)
        self.assertEqual((stream.button_pairs, stream.button.expect_second), (0, True))
        self.assertEqual(ingest(3, 8, 0), 1)
        self.assertEqual((stream.button_pairs, stream.button.expect_second), (0, True))
        self.assertEqual(ingest(4, 8, 1), 1)
        self.assertEqual((stream.button_pairs, stream.button_messages, stream.button.state.code), (1, 1, 3))

        self.assertEqual(ingest(5, 9, 0, thresholds=False), 1)
        self.assertEqual(ingest(6, 9, 1), 1)
        self.assertEqual((stream.button_pairs, stream.button.expect_second), (1, False))
        self.assertEqual(ingest(7, 10, 0), 1)
        self.assertTrue(stream.button.first_ready)
        self.assertLess(self.stream_ingest(stream, b"", ct.byref(profile)), 0)
        self.assertEqual((stream.button.mode, stream.button.state.code, stream.button.first_ready), (0, 1, False))
        self.assertEqual((stream.button_pairs, stream.button_messages), (1, 1))

        self.assertEqual(ingest(8, 10, 1), 1)
        self.assertEqual(ingest(9, 11, 0, marker=True), 0)
        self.assertEqual(ingest(10, 11, 0), 1)
        lift = record(0x63, b"\x01\0\0\0")
        self.assertEqual(self.stream_ingest(stream, capimg(11, [(0xff00, lift)]), ct.byref(profile)), 1)
        self.assertEqual((stream.button.mode, stream.button_pairs, stream.button.first_ready), (0, 1, False))

    def test_kernel_stream_decodes_pressure_and_contact_state(self):
        profile = ButtonProfile()
        carriers = ((7, 8), (9, 10), (11, 12), (255, 13), (255, 14), (255, 15))
        for idx, pair in enumerate(carriers):
            profile.pressure.fsk.carriers[idx][:] = pair
        profile.pressure.fsk.gain = 10
        profile.pressure.fsk.single_carrier_scale = 10
        profile.pressure.threshold_bits = 0x42c80000
        stream = Stream()

        # Rejected qualifier with nonzero reference power -> hover (contact_state=0, pressure=0).
        tone = FskTone(15, (100,) * 9, (0,) * 9)
        recs = fsk_pressure_records(
            ([tone] * 16, [tone] * 16), [100] + [0] * 31, [30] * 32, [1] * 8,
            0x80, 1, window_type=11, cycle=1, chip=5, qualifier=2,
        )
        self.assertEqual(self.stream_ingest(stream, capimg(1, [(0xff00, b"".join(recs))]), ct.byref(profile)), 1)
        self.assertEqual((stream.pressure_decoded, stream.pressure_result.pressure,
                          stream.pressure_result.contact_state), (1, 0, 0))

        # Rejected qualifier with all-zero reference powers -> unknown (contact_state=2, pressure=0).
        recs = fsk_pressure_records(
            ([tone] * 16, [tone] * 16), [0] * 32, [30] * 32, [1] * 8,
            0x80, 2, window_type=11, cycle=2, chip=5, qualifier=3,
        )
        self.assertEqual(self.stream_ingest(stream, capimg(2, [(0xff00, b"".join(recs))]), ct.byref(profile)), 1)
        self.assertEqual((stream.pressure_decoded, stream.pressure_result.pressure,
                          stream.pressure_result.contact_state), (2, 0, 2))

        # Active hybrid frame with valid coarse frequency power -> ink (contact_state=1, pressure > 0).
        bank = [FskTone(15, (200 if i == 2 else (120 if i == 3 else 0),) * 9, (0,) * 9) for i in range(16)]
        powers = [t.power_at(4) for t in bank * 2]
        recs = fsk_pressure_records(
            (bank, bank), powers, [30] * 32, [1] * 8,
            0x80, 3, masks=(0x7f, 0x7f), digital_mode=0, window_type=11, cycle=3, chip=5, qualifier=0,
        )
        self.assertEqual(self.stream_ingest(stream, capimg(3, [(0xff00, b"".join(recs))]), ct.byref(profile)), 1)
        self.assertEqual((stream.pressure_decoded, stream.pressure_result.contact_state), (3, 1))
        self.assertGreater(stream.pressure_result.pressure, 0)

        # Lift clears cached pressure state and previous bank indices.
        lift = record(0x63, b"\x01\0\0\0")
        self.assertEqual(self.stream_ingest(stream, capimg(4, [(0xff00, lift)]), ct.byref(profile)), 1)
        self.assertEqual((stream.pressure_result.pressure, stream.pressure_result.contact_state,
                          tuple(stream.pressure_previous)), (0, 0, (0, 0)))

    def test_kernel_edge_fit_signed_scale_and_stream_position_tilt(self):
        def f32(val):
            return struct.unpack("<I", struct.pack("<f", val))[0]

        # Test signed logical scaling on positive and negative centroids.
        logical = ct.c_int32()
        scale = f32(405.80597)
        self.assertTrue(self.ccp.g6ts_pen_scale_position_signed(int(round(-0.25 * (1 << 32))), scale, ct.byref(logical)))
        self.assertEqual(logical.value, -100)
        self.assertTrue(self.ccp.g6ts_pen_scale_position_signed(int(round(30.0 * (1 << 32))), scale, ct.byref(logical)))
        self.assertEqual(logical.value, 12174)

        # Test edge-antenna fit (low edge, high edge, low-amplitude rejection, role-0 shift).
        edge = EdgeFitTuning(tail_amplitude_threshold=1000)
        edge.min_amplitude[:] = (f32(2520.0), f32(2520.0))
        edge.coeffs[0][0][:] = (f32(-0.35), f32(0.85))
        edge.coeffs[0][1][:] = (f32(-0.35), f32(0.85))
        edge.coeffs[1][0][:] = (f32(-0.443), f32(0.943))
        edge.coeffs[1][1][:] = (f32(-0.443), f32(0.943))

        rows = (PositionRow * 2)()
        rows[0].peak, rows[0].first = 0, -4
        rows[0].corrected[4], rows[0].corrected[5] = 4000 * 4000, 1000 * 1000
        rows[1].peak, rows[1].first = 20, 16
        rows[1].corrected[3], rows[1].corrected[4], rows[1].corrected[5] = 1000 * 1000, 4000 * 4000, 1000 * 1000
        centroid = ct.c_int64()
        self.assertTrue(self.ccp.g6ts_pen_fit_edge(rows, 0, 0, 67, False, ct.byref(edge), ct.byref(centroid)))
        # sqrt(4000 / 1000) = 2.0 -> 2.0 * (-0.35) + 0.85 = +0.15
        self.assertAlmostEqual(centroid.value / (1 << 32), 0.15, places=4)

        # Low-amplitude edge fails on role 1/2, passes on role 0 (<< 2 boost).
        rows[0].corrected[4], rows[0].corrected[5] = 500 * 500, 200 * 200
        rows[1].corrected[3], rows[1].corrected[4], rows[1].corrected[5] = 200 * 200, 500 * 500, 200 * 200
        self.assertFalse(self.ccp.g6ts_pen_fit_edge(rows, 0, 0, 67, False, ct.byref(edge), ct.byref(centroid)))
        self.assertTrue(self.ccp.g6ts_pen_fit_edge(rows, 0, 0, 67, True, ct.byref(edge), ct.byref(centroid)))

        # Build a complete OLED-like SolveTuning and feed type-7 + lift through g6ts_pen_stream_ingest.
        profile = ButtonProfile()
        prep = PositionTuning(upper_threshold=5000000, lower_threshold=1000000, prefer_ring=False)
        for m in range(3):
            for b in range(2):
                prep.edge_gain[m][b][:] = (f32(0.07), f32(0.07))
        tilt = TiltTuning(
            pitch_mm=(ct.c_uint32 * 2)(f32(4.0580597), f32(4.0117776)),
            inverse_length=f32(PEN_MODEL_GEOMETRY[0][0]),
            ring_margin=f32(0.75), tip_margin=f32(1.25),
        )
        solve = SolveTuning(prepare=prep, edge=edge, tilt=tilt)
        solve.exponents[0][:] = (f32(0.60), f32(0.75))
        solve.exponents[1][:] = (f32(0.50), f32(0.75))
        solve.scales[:] = (f32(405.80597), f32(401.17776))
        profile.position = solve

        def gauss_row(center_pos, peak_ant, amp):
            first = peak_ant - 4
            reals = [int(round(amp * math.exp(-0.5 * ((first + i - center_pos) / 0.9) ** 2))) for i in range(9)]
            return DFT_BIN.pack(0, reals[4] * reals[4], *reals, *([0] * 9), first, first + 8, peak_ant, 0)

        def pos_block(scan, wtype, tip_pos, tip_peak, ring_off, det_active=1):
            jnr = bytearray(100)
            jnr[60:64] = bytes((1, 1, 1, 1))
            sel = struct.pack("<136x4B5xBBx", 0, 0, 1, 1, wtype, scan & 255)
            body = b"".join(
                gauss_row(tip_pos[b], tip_peak[b], 5000.0) +
                gauss_row(tip_pos[b] + ring_off[b], tip_peak[b], 2500.0)
                for b in range(2)
            )
            dft = struct.pack("<IBBHBB2x", scan, 2, scan & 255, 0, 0, wtype) + body
            lim = struct.pack("<4x4B4x", 0, 67, 0, 45)
            meta = struct.pack("<IBB10x", 1, scan & 255, wtype)
            det = struct.pack("<8xBBBBBBBx", det_active, 0, 0, 0, wtype - 6, scan & 255, wtype)
            return b"".join((record(0x80, jnr), record(0x5A, sel), record(0x5C, dft),
                             record(0x5D, lim), record(0x5F, meta), record(0x62, det)))

        stream = Stream()
        # detection_active == 0 -> rejected cleanly.
        blk_off = pos_block(1, 7, (30.1, 20.2), (30, 20), (0.3, -0.2), det_active=0)
        self.assertEqual(self.stream_ingest(stream, capimg(1, [(0xff00, blk_off)]), ct.byref(profile)), 1)
        self.assertFalse(stream.position_result.valid)
        self.assertEqual(stream.position_decoded, 0)

        # Active type-7 interior position + ring tilt.
        blk_ok = pos_block(2, 7, (30.1, 20.2), (30, 20), (0.3, -0.2), det_active=1)
        self.assertEqual(self.stream_ingest(stream, capimg(2, [(0xff00, blk_ok)]), ct.byref(profile)), 1)
        self.assertTrue(stream.position_result.valid)
        self.assertTrue(stream.position_result.ring_valid)
        self.assertEqual(stream.position_decoded, 1)
        self.assertEqual(tuple(stream.position_result.state), (4, 4))
        self.assertGreater(stream.position_result.x, 12000)
        self.assertGreater(stream.position_result.y, 8000)
        self.assertNotEqual(stream.position_result.polar.tilt, 0xFFFF)

        # Lift clears cached position and ring state.
        lift = record(0x63, b"\x01\0\0\0")
        self.assertEqual(self.stream_ingest(stream, capimg(3, [(0xff00, lift)]), ct.byref(profile)), 1)
        self.assertFalse(stream.position_result.valid)
        self.assertEqual(stream.position_result.polar.tilt, 0xFFFF)
        self.assertFalse(stream.cached_rings[0].valid)

    def test_pen_manager_fusion_transitions_and_stream_reports(self):
        tuning = ManagerTuning(
            lifecycle=LifecycleTiming(5, 5, 5, 5, 5),
            motion=MotionTuning(800, 1200, 2),
            report=ReportGeometry(27388, 18258, True, False, False, False, False),
            border_offset=(ct.c_int32 * 2)(100, 103),
            bounds_margin=400,
            outer_span=(ct.c_uint32 * 2)(27389, 18259),
            resolution=(ct.c_uint32 * 2)(100, 100),
        )
        mgr = PenManager()
        self.ccp.g6ts_pen_manager_reset(ct.byref(mgr))
        out = (PenReportEvent * 16)()

        def step(role, qual, cs, x, y, cx, cy, prs, tilt, az, scan, tool=1, inv=0, axis0=4):
            inp = ManagerInput(
                x=x, y=y, coarse_x=cx, coarse_y=cy, polar=Tilt(tilt, az),
                tool=tool, invert=inv, pressure=prs, scan_time=scan,
                role=role, frame_kind=0, qualifier=qual, contact_state=cs,
                axis_state=(ct.c_uint8 * 2)(axis0, axis0), pos_state=0,
                valid=(x >= 0 and axis0 < 5), coarse_valid=(cx >= 0 and axis0 != 6),
                digital_only=False,
            )
            n = self.ccp.g6ts_pen_manager_step(ct.byref(mgr), ct.byref(tuning), ct.byref(inp), out, 16)
            return [(out[i].flags, out[i].x, out[i].y, out[i].pressure, out[i].tilt_x, out[i].tilt_y)
                    for i in range(n)]

        # Hover uses coarse coordinates + border offset + normalization.
        reps = step(0, 0, 2, 8050, 6030, 8000, 6000, 0, 0xFFFF, 0xFFFF, 10)
        self.assertEqual(reps, [(1, 8100, 6103, 0, 0, 0)])
        reps = step(1, 0, 2, 8150, 6080, 8100, 6050, 0, 2000, 30000, 20)
        self.assertEqual(reps, [(1, 8200, 6153, 0, 0, 0)])

        # Out-of-bounds margin rejection holds without emitting a bogus coordinate.
        self.assertEqual(step(2, 0, 2, 29000, 6100, 29000, 6100, 0, 0xFFFF, 0xFFFF, 25), [])

        # Interleaved ink stroke emits synthetic pre-touch hover + ink with pressure & tilt.
        self.assertEqual(step(5, 0, 1, -1, -1, -1, -1, 1000, 0xFFFF, 0xFFFF, 30, axis0=5), [])
        _ = step(1, 0, 2, 8250, 6130, 8200, 6100, 0, 2500, 31000, 35)
        self.assertEqual(step(5, 0, 1, -1, -1, -1, -1, 1800, 0xFFFF, 0xFFFF, 40, axis0=5), [])
        self.assertEqual(step(2, 0, 2, 8450, 6230, 8400, 6200, 0, 2800, 31500, 45), [])
        self.assertEqual(step(5, 0, 1, -1, -1, -1, -1, 2600, 0xFFFF, 0xFFFF, 50, axis0=5), [])
        ink_reps = step(1, 0, 2, 8750, 6380, 8700, 6350, 0, 3000, 32000, 55)
        self.assertEqual(len(ink_reps), 4)
        self.assertEqual(ink_reps[0][:4], (1, 8350, 6233, 0))
        self.assertEqual(ink_reps[1][:4], (3, 8350, 6233, 1000))
        self.assertEqual(ink_reps[2][:4], (3, 8550, 6333, 1200))
        self.assertEqual(ink_reps[3][:4], (3, 8690, 6403, 1800))
        self.assertTrue(any(r[4] != 0 or r[5] != 0 for r in ink_reps[1:]))

        # Sudden pressure drop > 300 triggers backfill; next pressure+position flushes tool flip.
        self.assertEqual(step(5, 0, 1, -1, -1, -1, -1, 1400, 0xFFFF, 0xFFFF, 60, tool=3, inv=1, axis0=5), [])
        self.assertEqual(step(2, 0, 2, 8950, 6480, 8900, 6450, 0, 3100, 32500, 65, tool=3, inv=1), [])
        flip_reps = step(5, 0, 1, -1, -1, -1, -1, 1450, 0xFFFF, 0xFFFF, 70, tool=3, inv=1, axis0=5)
        flip_reps += step(1, 0, 2, 9150, 6580, 9100, 6550, 0, 3200, 33000, 75, tool=3, inv=1)
        flags_seq = [r[0] for r in flip_reps]
        self.assertIn(0x00, flags_seq)
        self.assertIn(0x19, flags_seq)

        # Lift emits clean release report (flags == 0).
        lift_reps = step(7, 0, 0, -1, -1, -1, -1, 0, 0xFFFF, 0xFFFF, 80, tool=3, inv=1, axis0=5)
        self.assertTrue(lift_reps and lift_reps[-1][0] == 0)

    def test_kernel_pen_filter_and_predictor(self):
        mgr = PenManager()
        self.ccp.g6ts_pen_manager_reset(ct.byref(mgr))
        flt = FilterTuning(
            bands=(FilterBand * 4)(
                FilterBand(2500, 0x3eb33333, 0x453b8000),
                FilterBand(7500, 0x3eb33333, 0x466a6000),
                FilterBand(80000, 0x3eb33333, 0x47ea6000),
                FilterBand(250, 0x3e800000, 0x466a6000),
            ),
            noise_alpha=0x3e800000, low_hover_alpha=0x3da3d70a,
            tilt_offset_alpha=0x3d4ccccd, pressure_alpha=0x3f4ccccd,
            ink_mode2_alpha_base=0x3eb33333, fit_change_alpha_cap=0x3e4ccccd,
            edge_alpha_cap=0x3dcccccd,
            pressure_deadband=10, tilt_deadband=500, azimuth_deadband=500,
            jitter_lock_frames=10, fit_change_frames=8,
            fast_move_enable=0, jitter_lock_enable=1, enabled=1,
        )
        pred = PredictorTuning(
            entry_dist=(ct.c_int16 * 5)(0, 60, 80, 150, 250),
            clip_outside_margin=100, clip_inner_margin=0,
            exit_margin=(ct.c_uint16 * 2)(200, 250),
            exit_speed=(ct.c_uint16 * 2)(100, 10),
            entry_scale=400, enabled=1,
        )
        tuning = ManagerTuning(
            lifecycle=LifecycleTiming(4, 4, 4, 4, 2),
            motion=MotionTuning(1000, 500, 0x41200000),
            report=ReportGeometry(27388, 18258, True, False, False, False, False),
            filter=flt, predictor=pred,
            border_offset=(ct.c_int32 * 2)(100, 103),
            bounds_margin=400,
            outer_span=(ct.c_uint32 * 2)(27388, 18258),
            resolution=(ct.c_uint32 * 2)(100, 100),
        )
        out = (PenReportEvent * 16)()

        def step(role, cs, x, y, prs, scan, tilt=0xFFFF, az=0xFFFF, snr=0x3f400000, pen_type=0):
            inp = ManagerInput(
                x=x, y=y, coarse_x=x, coarse_y=y, polar=Tilt(tilt, az),
                tool=1, invert=0, pressure=prs, scan_time=scan,
                role=role, frame_kind=7 if role != 5 else 11, qualifier=0, contact_state=cs,
                axis_state=(ct.c_uint8 * 2)(4 if role != 5 else 5, 4 if role != 5 else 5),
                pos_state=1 if role != 5 else 0,
                valid=(x >= 0), coarse_valid=(x >= 0), digital_only=False,
                snr_bits=snr, pen_type=pen_type,
            )
            n = self.ccp.g6ts_pen_manager_step(ct.byref(mgr), ct.byref(tuning), ct.byref(inp), out, 16)
            return [(out[i].flags, out[i].x, out[i].y, out[i].pressure, out[i].tilt_x, out[i].tilt_y)
                    for i in range(n)]

        # Jitter lock holds stationary hover coordinate steady after 10 frames within threshold.
        locked_xy = []
        for k in range(15):
            reps = step(1, 2, 10000 + (k % 2) * 3, 8000 + (k % 2) * 2, 0, 10 + k * 5)
            self.assertEqual(len(reps), 1)
            locked_xy.append((reps[0][1], reps[0][2]))
        self.assertEqual(locked_xy[-1], locked_xy[-2])
        self.assertEqual(locked_xy[-2], locked_xy[-3])

        # Ink transition smooths position via EMA->Kalman blend and holds pressure inside deadband.
        ink_out = []
        for k in range(8):
            ink_out.extend(step(5, 1, -1, -1, 1500 + (k % 2) * 4, 200 + k * 10))
            ink_out.extend(step(1, 2, 10200 + k * 180, 8100 + k * 100, 0, 205 + k * 10,
                                tilt=2500, az=9000))
        ink_only = [r for r in ink_out if r[0] == 3]
        self.assertGreaterEqual(len(ink_only), 6)
        self.assertTrue(all(r[3] == 1500 for r in ink_only))
        self.assertGreater(ink_only[-1][1], ink_only[0][1])
        self.assertLess(ink_only[-1][1], 10200 + 7 * 180 + 100)

        # Edge-exit extrapolation inserts a boundary report (x == 27388) before lift.
        for k in range(4):
            step(5, 1, -1, -1, 1600, 400 + k * 10)
            step(1, 2, 26700 + k * 210, 8500, 0, 405 + k * 10)
        lift = step(7, 0, -1, -1, 0, 500)
        self.assertTrue(any(r[1] == 27388 and r[0] == 3 for r in lift))
        self.assertEqual(lift[-1][0], 0)

    def test_kernel_digital_receiver_alternate_modes(self):
        btn_cfg = ButtonFskConfig(
            gain=10, quiet_amplitude_scale=4, coherent_sum_gain=10,
            normalised_score_scale=10, correlation_power_gain=10,
            coherent_radius=2, coherent_radius_alt=1,
        )
        for idx, pair in enumerate(((0, 1), (4, 5), (8, 9), (12, 13), (2, 3), (6, 7), (10, 11), (14, 15))):
            btn_cfg.carriers[idx][:] = pair
        prs_cfg = PressureFskConfig(
            gain=10, single_carrier_scale=10, quiet_amplitude_scale=4,
            coherent_sum_gain=10, normalised_score_scale=10, correlation_power_gain=10,
            coherent_radius=2, coherent_radius_alt=1,
        )
        for idx, pair in enumerate(((7, 8), (9, 10), (11, 12), (255, 13), (255, 14), (255, 15))):
            prs_cfg.carriers[idx][:] = pair

        def make_rows(strong_even, weak_amp, starts=(10, 30)):
            rows = ([], [])
            powers = [0] * 32
            for bank in range(2):
                for r in range(16):
                    amp = 240 if ((r % 2 == 0) == strong_even[bank]) else weak_amp[bank]
                    re = tuple(int(amp * (1.0, 0.85, 0.55, 0.25, 0.1)[abs(j - 4)]) for j in range(9))
                    tone = FskTone(starts[bank], re, (0,) * 9)
                    rows[bank].append(tone)
                    powers[bank * 16 + r] = tone.power_at(4)
            return rows, powers

        limits = record(0x5D, struct.pack("<4x4B4x", 10, 18, 30, 38))
        thresholds = [100] * 8
        amps = [80] * 32

        # Mode 0 coherent on bank 0 (weak opposing tone -> coherent kind=0).
        rows, powers = make_rows((False, True), (10, 10))
        block = b"".join(fsk_pressure_records(
            rows, powers, amps, thresholds, 0x80, 9, masks=(0xffff, 0xffff),
            digital_mode=0, window_type=11, cycle=1, chip=5,
        )) + limits
        rc, frame, _ = self.parse(block)
        self.assertEqual(rc, 3)
        sym = PressureSymbols()
        self.assertEqual(self.ccp.g6ts_pen_decode_pressure(ct.byref(frame), ct.byref(prs_cfg), ct.byref(sym)), 0)
        self.assertEqual(sym.word, 0b000101)
        self.assertTrue(all(sym.strength[i] < 0 for i in range(3)))
        self.assertEqual(tuple(sym.strength[3:]), (48879, -48879, 48879))

        # Mode 1 coherent on bank 1 (flipped polarity vs bank 0 proves bank 1 was chosen).
        block = b"".join(fsk_pressure_records(
            rows, powers, amps, thresholds, 0x80, 10, masks=(0xffff, 0xffff),
            digital_mode=1, window_type=11, cycle=1, chip=5,
        )) + limits
        rc, frame, _ = self.parse(block)
        self.assertEqual(rc, 3)
        self.assertEqual(self.ccp.g6ts_pen_decode_pressure(ct.byref(frame), ct.byref(prs_cfg), ct.byref(sym)), 0)
        self.assertEqual(sym.word, 0b111010)
        self.assertTrue(all(sym.strength[i] > 0 for i in range(3)))

        # Mode 2 with interfered bank 0 and interfered bank 1 -> normalised kind=1 on bank 0.
        rows_int, powers_int = make_rows((False, True), (90, 90))
        block = b"".join(fsk_pressure_records(
            rows_int, powers_int, amps, thresholds, 0x80, 11, masks=(0xffff, 0xffff),
            digital_mode=2, window_type=11, cycle=1, chip=5,
        )) + limits
        rc, frame, _ = self.parse(block)
        self.assertEqual(rc, 3)
        self.assertEqual(self.ccp.g6ts_pen_decode_pressure(ct.byref(frame), ct.byref(prs_cfg), ct.byref(sym)), 0)
        self.assertTrue(all(sym.strength[i] < 0 for i in range(3)))

        # Mode 0 with interfered bank 0 -> FSK fallback on bank 1 (flipped polarity proves bank 1 fallback).
        block = b"".join(fsk_pressure_records(
            rows_int, powers_int, amps, thresholds, 0x80, 12, masks=(0xffff, 0xffff),
            digital_mode=0, window_type=11, cycle=1, chip=5,
        )) + limits
        rc, frame, _ = self.parse(block)
        self.assertEqual(rc, 3)
        self.assertEqual(self.ccp.g6ts_pen_decode_pressure(ct.byref(frame), ct.byref(prs_cfg), ct.byref(sym)), 0)
        self.assertTrue(all(sym.strength[i] > 0 for i in range(3)))

        # Button half in mode 0 vs mode 1 exercises alt-threshold & coherent_radius_alt vs coherent_radius.
        block_btn = b"".join(fsk_pressure_records(
            rows, powers, amps, [100, 100, 100, 100, 150, 150, 150, 150], 0x80, 13,
            masks=(0xffff, 0xffff), digital_mode=0, window_type=10, cycle=2, chip=4,
        )) + limits
        rc, frame, _ = self.parse(block_btn)
        self.assertEqual(rc, 4)
        half0, half1 = ButtonHalf(), ButtonHalf()
        self.assertEqual(self.ccp.g6ts_pen_decode_button_half(ct.byref(frame), ct.byref(btn_cfg), 0, ct.byref(half0)), 0)
        self.assertEqual(self.ccp.g6ts_pen_decode_button_half(ct.byref(frame), ct.byref(btn_cfg), 1, ct.byref(half1)), 0)
        self.assertEqual(half0.bits, 0xff)
        self.assertEqual(half1.bits, 0x00)
        # Group 0 (radius_alt=1, thresh=150) produces smaller magnitude than group 1 (radius=2, thresh=100).
        self.assertLess(abs(half0.strength[0]), abs(half0.strength[4]))

        # Mode 3 quiet-amplitude auto-switch (amp=20 < isqrt(16*100)=40) promotes to coherent mode 2.
        block_q = b"".join(fsk_pressure_records(
            rows, powers, [20] * 32, thresholds, 0x80, 14, masks=(0xffff, 0xffff),
            digital_mode=3, window_type=11, cycle=3, chip=5,
        )) + limits
        rc, frame, _ = self.parse(block_q)
        self.assertEqual(rc, 3)
        sym_q = PressureSymbols()
        self.assertEqual(self.ccp.g6ts_pen_decode_pressure(ct.byref(frame), ct.byref(prs_cfg), ct.byref(sym_q)), 0)
        self.assertEqual(sym_q.word, 0b000101)

    def test_kernel_pen_palm_rejection(self):
        def f32(v):
            return struct.unpack("<I", struct.pack("<f", v))[0]

        cfg = PalmTuning(
            left_span_left=80, left_span_right=80,
            right_span_left=80, right_span_right=80,
            fallback_start=270, fallback_end=180,
            cols=68, rows=46,
            pitch_mm_bits=(ct.c_uint32 * 2)(f32(4.05806), f32(4.01178)),
            near_tip_dist_sq=25,
            radial_enable=0, border_enable=0, adaptive_enable=0,
            flip_x=False, flip_y=False, swap_axes=False,
        )
        st = PalmState()
        self.ccp.g6ts_pen_palm_reset(ct.byref(st))
        timeout = 500_000_000  # 500 ms

        # No pen active -> touch is never suppressed.
        self.assertFalse(self.ccp.g6ts_pen_palm_should_suppress(
            ct.byref(st), ct.byref(cfg), 34 << 24, 23 << 24, 1_000_000, timeout, 1
        ))

        # Pen in range at center (34, 23) with tilt=30 deg, azimuth=315 deg (trailing hand down-right).
        self.ccp.g6ts_pen_palm_update_pen(
            ct.byref(st), ct.byref(cfg), 27388, 18258, True,
            13898, 9332, 3000, 31500, 10_000_000,
        )
        self.assertTrue(st.pen_active)

        # Bearing from pen (34, 23) to blob at (48, 35) (down-right) is ~319 deg -> inside [235, 35] wedge.
        self.assertTrue(self.ccp.g6ts_pen_palm_should_suppress(
            ct.byref(st), ct.byref(cfg), 48 << 24, 35 << 24, 20_000_000, timeout, 1
        ))
        self.assertEqual(st.radial_suppressed, 1)

        # Opposite-side finger at (10, 10) (up-left, bearing ~147 deg) coexists freely with active pen!
        self.assertFalse(self.ccp.g6ts_pen_palm_should_suppress(
            ct.byref(st), ct.byref(cfg), 10 << 24, 10 << 24, 30_000_000, timeout, 1
        ))

        # Touch within near-tip proximity (2 antennas from pen) is suppressed even outside wedge.
        self.assertTrue(self.ccp.g6ts_pen_palm_should_suppress(
            ct.byref(st), ct.byref(cfg), 32 << 24, 21 << 24, 40_000_000, timeout, 1
        ))
        self.assertEqual(st.near_tip_suppressed, 1)

        # Border mode (mode=2) suppresses left-edge (x=1.0) contact for right-handed angle=0 even outside wedge.
        self.assertTrue(self.ccp.g6ts_pen_palm_should_suppress(
            ct.byref(st), ct.byref(cfg), 1 << 24, 10 << 24, 50_000_000, timeout, 2
        ))
        self.assertEqual(st.border_suppressed, 1)

        # Stale-pen timeout (>500 ms) clears pen_active and restores finger touch.
        self.assertFalse(self.ccp.g6ts_pen_palm_should_suppress(
            ct.byref(st), ct.byref(cfg), 48 << 24, 35 << 24, 600_000_000, timeout, 1
        ))
        self.assertFalse(st.pen_active)

        # Pen lift immediately clears pen_active and seen_tilt_az.
        self.ccp.g6ts_pen_palm_update_pen(
            ct.byref(st), ct.byref(cfg), 27388, 18258, True,
            13898, 9332, 3000, 31500, 700_000_000,
        )
        self.assertTrue(st.pen_active)
        self.ccp.g6ts_pen_palm_update_pen(
            ct.byref(st), ct.byref(cfg), 27388, 18258, False,
            0, 0, 0, 0xFFFF, 710_000_000,
        )
        self.assertFalse(st.pen_active)
        self.assertFalse(st.seen_tilt_az)

    def test_kernel_downlink_pen_id_battery_local_id(self):
        from tools.pen_hasta_prototype import compute_crc4_itut

        orders = ((15, 14, 13, 12, 7, 6, 5, 4), (11, 10, 9, 8, 3, 2, 1, 0))

        def make_halves(msg_type, payload_bits):
            word = encode_hamming16_11_odd(msg_type, payload_bits)
            halves = []
            for order in orders:
                bits_byte = sum(word[i] << idx for idx, i in enumerate(order))
                strengths = (ct.c_int32 * 8)(*(200 if word[i] else -200 for i in order))
                halves.append(ButtonHalf(strengths, bits_byte))
            return halves

        btn = ButtonState()
        dl = DownlinkState()
        self.ccp.g6ts_pen_downlink_reset(ct.byref(dl))
        msg = ButtonMessage()

        # Pen ID with sync marker (0x17), interleaved button (0x06), and rotated chunks (0x16).
        pen_id = 0x1234ABCD
        id_bits = [(pen_id >> (31 - i)) & 1 for i in range(32)]
        packet = compute_crc4_itut(id_bits) + id_bits
        chunks = [packet[i:i + 6] for i in range(0, 36, 6)]
        # Send chunks[4..5], sync marker, chunks[0..1], button, chunks[2..3].
        seq = [
            (10, 0x16, chunks[4]),
            (11, 0x16, chunks[5]),
            (12, 0x17, [1] * 6),
            (13, 0x16, chunks[0]),
            (14, 0x16, chunks[1]),
            (15, 0x06, [0, 0, 0, 0, 0, 0]),
            (16, 0x16, chunks[2]),
            (17, 0x16, chunks[3]),
        ]
        for cyc, kind, pl in seq:
            h0, h1 = make_halves(kind, pl)
            self.ccp.g6ts_pen_decode_downlink(
                ct.byref(btn), ct.byref(dl), ct.byref(h0), ct.byref(h1),
                100, 100, cyc, ct.byref(msg),
            )
        self.assertTrue(dl.pen_id_valid)
        self.assertEqual(dl.pen_id, pen_id)

        # Bad CRC-4 rejects Pen ID update.
        dl.pen_id_valid = False
        bad = [packet[0] ^ 1, *packet[1:6]]
        bad_seq = [(20, 0x17, [1] * 6), (21, 0x16, bad)] + [(22 + i, 0x16, chunks[i + 1]) for i in range(5)]
        for cyc, kind, pl in bad_seq:
            h0, h1 = make_halves(kind, pl)
            self.ccp.g6ts_pen_decode_downlink(
                ct.byref(btn), ct.byref(dl), ct.byref(h0), ct.byref(h1),
                100, 100, cyc, ct.byref(msg),
            )
        self.assertFalse(dl.pen_id_valid)

        # Battery percentage 83% + charging=1 across 4 status chunks (msg_type=0x02, sub=2).
        pct, chg = 83, 1
        bat_chunks = [
            [0, 1, 0, 0, (pct >> 6) & 1, (pct >> 5) & 1],
            [0, 1, 0, 1, (pct >> 4) & 1, (pct >> 3) & 1],
            [0, 1, 0, 1, (pct >> 2) & 1, (pct >> 1) & 1],
            [0, 1, 0, 1, pct & 1, chg],
        ]
        for idx, pl in enumerate(bat_chunks):
            h0, h1 = make_halves(0x02, pl)
            self.ccp.g6ts_pen_decode_downlink(
                ct.byref(btn), ct.byref(dl), ct.byref(h0), ct.byref(h1),
                100, 100, 40 + idx, ct.byref(msg),
            )
        self.assertTrue(dl.battery_valid)
        self.assertEqual((dl.battery_percent, dl.battery_charging), (83, True))

        # Local ID 0x05 + payload[0..1] = 1, 0 -> local_id = 6; cycle jump >= 6 triggers reset.
        h0, h1 = make_halves(0x05, [1, 0, 0, 0, 0, 0])
        self.ccp.g6ts_pen_decode_downlink(
            ct.byref(btn), ct.byref(dl), ct.byref(h0), ct.byref(h1),
            100, 100, 50, ct.byref(msg),
        )
        self.assertTrue(dl.local_id_valid)
        self.assertEqual(dl.local_id, 6)
        self.assertTrue(dl.local_id_reset)
