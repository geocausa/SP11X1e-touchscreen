// SPDX-License-Identifier: GPL-2.0
#include <linux/bitops.h>
#include <linux/errno.h>
#include <linux/math.h>
#include <linux/math64.h>
#include <linux/overflow.h>
#include <linux/string.h>

#include "g6ts_pen_tilt.h"

#define G6TS_TILT_POS_BITS	32
#define G6TS_ANGLE_FRAC_BITS	48
#define G6TS_ANGLE_ONE		((s64)BIT_ULL(G6TS_ANGLE_FRAC_BITS))
#define G6TS_TILT_MAX		8000
#define G6TS_ANGLE_PI		884279719003555LL
#define G6TS_CARTESIAN_MAX	8999
/* Q48 representations used by the standard azimuth approximation. */
#define G6TS_AZ_QUARTER_PI	221069935902720LL
#define G6TS_AZ_DEGREES		16127327755279947LL
#define G6TS_AZ_C0		68876926801098LL
#define G6TS_AZ_C1		18661790955916LL

static unsigned __int128 g6ts_tilt_round_f32(unsigned __int128 value)
{
	u64 high = value >> 64;
	int bits = high ? fls64(high) + 64 : fls64(value);
	unsigned __int128 half, mantissa, remainder;
	int shift;

	if (bits <= 24)
		return value;
	shift = bits - 24;
	half = 1;
	half <<= shift - 1;
	mantissa = value >> shift;
	remainder = value & ((half << 1) - 1);
	mantissa += remainder > half || (remainder == half && (mantissa & 1));
	return mantissa << shift;
}

/* The caller bounds the nonnegative binary32 encoding before conversion. */
static u64 g6ts_tilt_q32(u32 bits)
{
	u64 mantissa = (bits & 0x7fffff) | BIT(23);
	int shift = (int)(bits >> 23) - (150 - G6TS_TILT_POS_BITS);

	if (shift <= -24)
		return 0;
	return shift < 0 ? mantissa >> -shift : mantissa << shift;
}

static s64 g6ts_angle_mul(s64 a, s64 b)
{
	return ((__int128)a * b) >> G6TS_ANGLE_FRAC_BITS;
}

static u64 g6ts_angle_ratio(unsigned __int128 a, unsigned __int128 b)
{
	u64 ratio = 0;
	int bit;

	/* The caller supplies a < b. Long division avoids a 128-bit divide. */
	for (bit = 0; bit < G6TS_ANGLE_FRAC_BITS; bit++) {
		a <<= 1;
		ratio <<= 1;
		if (a >= b) {
			a -= b;
			ratio++;
		}
	}
	return ratio + (2 * a > b || (2 * a == b && (ratio & 1)));
}

static s64 g6ts_sine_radians(s64 radians)
{
	s64 square = g6ts_angle_mul(radians, radians);
	s64 term = radians, result = radians;
	unsigned int order;

	/* Alternating sine series over 0..90 degrees. */
	for (order = 2; order <= 20 && term; order += 2) {
		term = div_u64(g6ts_angle_mul(term, square), order * (order + 1));
		result += (order & 2) ? -term : term;
	}
	return result;
}

static u64 g6ts_angle_sine(unsigned int angle)
{
	return g6ts_sine_radians(div_u64(G6TS_ANGLE_PI * angle, 18000));
}

static u16 g6ts_angle_tilt(unsigned __int128 x, unsigned __int128 y, u64 inverse)
{
	unsigned __int128 max_mm = 16;
	unsigned __int128 sx, sy, squared;
	unsigned int low = 0, high = G6TS_TILT_MAX;

	max_mm <<= 2 * G6TS_TILT_POS_BITS;
	if (x >= max_mm || y >= max_mm)
		return G6TS_TILT_MAX;
	/* Keep the two normalised components in Q48. */
	sx = (x * inverse) >> G6TS_ANGLE_FRAC_BITS;
	sy = (y * inverse) >> G6TS_ANGLE_FRAC_BITS;
	squared = sx * sx + sy * sy;

	/*
	 * Find the largest whole centidegree whose sine does not exceed the
	 * offset. The receiver's minimum distance lies below one centidegree
	 * for every supported inverse length.
	 */
	while (low < high) {
		unsigned int mid = (low + high + 1) / 2;
		unsigned __int128 sine = g6ts_angle_sine(mid);

		if (sine * sine <= squared)
			low = mid;
		else
			high = mid - 1;
	}
	return low;
}

static u16 g6ts_angle_azimuth(__int128 px, __int128 py)
{
	unsigned __int128 x = g6ts_tilt_round_f32(px < 0 ? -px : px);
	unsigned __int128 y = g6ts_tilt_round_f32(py < 0 ? -py : py);
	s64 angle, degrees, ratio, linear, remainder;
	unsigned __int128 scaled;

	if (x == y) {
		angle = 45 * G6TS_ANGLE_ONE;
	} else {
		ratio = y > x ? g6ts_angle_ratio(x, y) : g6ts_angle_ratio(y, x);
		ratio = g6ts_tilt_round_f32(ratio);
		linear = g6ts_tilt_round_f32(g6ts_angle_mul(ratio, G6TS_AZ_QUARTER_PI));
		remainder = g6ts_tilt_round_f32(G6TS_ANGLE_ONE - ratio);
		remainder = g6ts_tilt_round_f32(g6ts_angle_mul(ratio, remainder));
		degrees = g6ts_angle_mul(linear + g6ts_angle_mul(remainder, G6TS_AZ_C0 +
							       g6ts_angle_mul(G6TS_AZ_C1, ratio)),
					G6TS_AZ_DEGREES);
		angle = g6ts_tilt_round_f32(y > x ? 90 * G6TS_ANGLE_ONE - degrees : degrees);
	}
	if (px <= 0)
		angle = py < 0 ? 180 * G6TS_ANGLE_ONE + angle : 180 * G6TS_ANGLE_ONE - angle;
	else if (py <= 0)
		angle = 360 * G6TS_ANGLE_ONE - angle;
	scaled = g6ts_tilt_round_f32(angle);
	return g6ts_tilt_round_f32(scaled * 100) >> G6TS_ANGLE_FRAC_BITS;
}

bool g6ts_pen_polar_angles(const s64 offset[G6TS_PEN_BANKS],
			   const struct g6ts_pen_tilt_tuning *tuning,
			   struct g6ts_pen_tilt *angles)
{
	__int128 x, y;
	u64 inverse;

	angles->tilt = G6TS_PEN_TILT_INVALID;
	angles->azimuth = G6TS_PEN_TILT_INVALID;
	if (tuning->pitch_mm[0] < 0x3e800000 || tuning->pitch_mm[0] > 0x41800000 ||
	    tuning->pitch_mm[1] < 0x3e800000 || tuning->pitch_mm[1] > 0x41800000 ||
	    tuning->inverse_length < 0x3d800000 || tuning->inverse_length > 0x3f800000)
		return false;
	x = (__int128)offset[0] * g6ts_tilt_q32(tuning->pitch_mm[0]);
	y = (__int128)offset[1] * g6ts_tilt_q32(tuning->pitch_mm[1]);
	inverse = g6ts_tilt_q32(tuning->inverse_length);
	angles->tilt = g6ts_angle_tilt(x < 0 ? -x : x, y < 0 ? -y : y, inverse);
	angles->azimuth = g6ts_angle_azimuth(tuning->flip_x ? -x : x, tuning->flip_y ? y : -y);
	return true;
}

static bool g6ts_tilt_inside(s64 position, u8 low, u8 high, u64 margin)
{
	s64 minimum = g6ts_tilt_round_f32(((u64)low << G6TS_TILT_POS_BITS) + margin);
	s64 maximum = (s64)high << G6TS_TILT_POS_BITS;

	if (maximum < (s64)margin)
		return false;
	maximum = g6ts_tilt_round_f32(maximum - margin);
	return minimum < position && position < maximum;
}

bool g6ts_pen_tilt_from_ring(const s64 tip[G6TS_PEN_BANKS], const struct g6ts_pen_ring_fit *rings,
			     const struct g6ts_pen_position_row *initial,
			     const u8 low[G6TS_PEN_BANKS],
			     const u8 high[G6TS_PEN_BANKS],
			     const struct g6ts_pen_tilt_tuning *tuning,
			     struct g6ts_pen_tilt *angles)
{
	bool ring_inside = true, tip_inside = true;
	s64 difference[G6TS_PEN_BANKS], ring;
	u64 ring_margin, tip_margin;
	unsigned int bank;

	angles->tilt = G6TS_PEN_TILT_INVALID;
	angles->azimuth = G6TS_PEN_TILT_INVALID;
	if (tuning->ring_margin > 0x43800000 || tuning->tip_margin > 0x43800000)
		return false;
	ring_margin = g6ts_tilt_q32(tuning->ring_margin);
	tip_margin = g6ts_tilt_q32(tuning->tip_margin);
	for (bank = 0; bank < G6TS_PEN_BANKS; bank++) {
		u8 lo = low[bank], hi = high[bank];

		if (lo >= hi ||
		    !g6ts_pen_refit_ring(&initial[bank], &rings[bank], lo, hi, &ring) ||
		    check_sub_overflow(ring, tip[bank], &difference[bank]))
			return false;
		ring_inside &= g6ts_tilt_inside(ring, lo, hi, ring_margin);
		tip_inside &= g6ts_tilt_inside(tip[bank], lo, hi, tip_margin);
	}
	return (ring_inside || tip_inside) && g6ts_pen_polar_angles(difference, tuning, angles);
}

static s64 g6ts_report_degrees(unsigned int angle)
{
	u64 degrees = (u64)angle * G6TS_ANGLE_ONE;

	return g6ts_tilt_round_f32(div_u64(degrees + 50, 100));
}

static void g6ts_report_sincos(s32 angle, s64 *sine, s64 *cosine)
{
	s64 degrees = g6ts_report_degrees(angle < 0 ? -angle : angle);
	const s64 quarter = 90 * G6TS_ANGLE_ONE;
	unsigned int quadrant;
	s64 radians, sin_first, cos_first;

	if (angle < 0)
		degrees = 4 * quarter - degrees;
	quadrant = div64_u64(degrees, quarter);
	degrees -= quadrant * quarter;
	radians = div_u64(g6ts_angle_mul(degrees, G6TS_ANGLE_PI), 180);
	if (radians) {
		sin_first = g6ts_sine_radians(radians);
		cos_first = g6ts_sine_radians(G6TS_ANGLE_PI / 2 - radians);
	} else {
		sin_first = 0;
		cos_first = G6TS_ANGLE_ONE;
	}
	*sine = quadrant & 1 ? cos_first : sin_first;
	*cosine = quadrant & 1 ? sin_first : cos_first;
	if (quadrant & 2)
		*sine = -*sine;
	if ((quadrant + 1) & 2)
		*cosine = -*cosine;
}

static s16 g6ts_report_project_axis(s64 component, s64 sine, s64 cosine, s64 tilt_degrees)
{
	bool negative = component < 0;
	s64 magnitude = negative ? -component : component;
	s64 projected;
	int low = 0, high = G6TS_CARTESIAN_MAX;

	if (!magnitude)
		return 0;
	if (magnitude >= G6TS_ANGLE_ONE) {
		low = (tilt_degrees * 100) >> G6TS_ANGLE_FRAC_BITS;
		return negative ? -low : low;
	}
	projected = g6ts_angle_mul(magnitude, sine);
	/* Compare tangents by cross multiplication to avoid division near 90 degrees. */
	while (low < high) {
		int mid = (low + high + 1) / 2;
		s64 radians = div_u64(G6TS_ANGLE_PI * mid, 18000);
		s64 a = g6ts_sine_radians(radians);
		s64 b = g6ts_sine_radians(G6TS_ANGLE_PI / 2 - radians);

		if ((__int128)a * cosine <= (__int128)b * projected)
			low = mid;
		else
			high = mid - 1;
	}
	return negative ? -low : low;
}

void g6ts_pen_cartesian_tilt(const struct g6ts_pen_tilt *polar, bool swap, s16 *x, s16 *y)
{
	s64 tilt, radians, sine, cosine, az_sine, az_cosine;
	unsigned int clamped = polar->tilt;

	*x = 0;
	*y = 0;
	if (!polar->tilt || polar->tilt == G6TS_PEN_TILT_INVALID ||
	    polar->azimuth == G6TS_PEN_TILT_INVALID)
		return;
	if (clamped > G6TS_CARTESIAN_MAX)
		clamped = G6TS_CARTESIAN_MAX;
	tilt = g6ts_report_degrees(clamped);
	radians = div_u64(g6ts_angle_mul(tilt, G6TS_ANGLE_PI), 180);
	sine = g6ts_sine_radians(radians);
	cosine = g6ts_sine_radians(G6TS_ANGLE_PI / 2 - radians);
	g6ts_report_sincos(36000 - (s32)polar->azimuth, &az_sine, &az_cosine);
	*x = g6ts_report_project_axis(swap ? az_cosine : az_sine, sine, cosine, tilt);
	*y = g6ts_report_project_axis(swap ? az_sine : az_cosine, sine, cosine, tilt);
}

static void g6ts_pen_coarse_position(const struct g6ts_pen_position_row primary[G6TS_PEN_BANKS],
				     const u32 scales[G6TS_PEN_BANKS],
				     struct g6ts_pen_position_result *out)
{
	s64 num[G6TS_PEN_BANKS];
	u64 den[G6TS_PEN_BANKS];
	s32 coords[G6TS_PEN_BANKS];
	unsigned int bank, i;

	for (bank = 0; bank < G6TS_PEN_BANKS; bank++) {
		u32 amp[5], min_amp = ~0U;
		s64 sum_xw = 0;
		u64 sum_w = 0;
		s32 first = (s32)primary[bank].first + 2;

		for (i = 0; i < 5; i++) {
			amp[i] = (u32)int_sqrt64(primary[bank].corrected[2 + i]);
			if (amp[i] < min_amp)
				min_amp = amp[i];
		}
		for (i = 0; i < 5; i++) {
			u32 w = amp[i] - min_amp;

			sum_xw += (s64)(first + (s32)i) * w;
			sum_w += w;
		}
		if (!sum_w)
			return;
		num[bank] = sum_xw;
		den[bank] = sum_w;
	}
	for (bank = 0; bank < G6TS_PEN_BANKS; bank++) {
		bool neg = num[bank] < 0;
		u64 abs_num = neg ? (u64)(-num[bank]) : (u64)num[bank];
		u64 rem = 0, q = div64_u64_rem(abs_num << G6TS_TILT_POS_BITS, den[bank], &rem);
		unsigned __int128 raw = ((unsigned __int128)q << 1) | (rem ? 1 : 0);
		s64 centroid = (s64)(g6ts_tilt_round_f32(raw) >> 1);

		if (neg)
			centroid = -centroid;
		if (!g6ts_pen_scale_position_signed(centroid, scales[bank], &coords[bank]))
			return;
	}
	out->coarse_x = coords[0];
	out->coarse_y = coords[1];
	out->coarse_valid = true;
}

int g6ts_pen_solve_position(const struct g6ts_pen_ccp_frame *frame,
			    const struct g6ts_pen_solve_tuning *tuning,
			    enum g6ts_pen_ring_status ring,
			    const u8 evidence[G6TS_PEN_BANKS],
			    struct g6ts_pen_ring_fit cached_rings[G6TS_PEN_BANKS],
			    struct g6ts_pen_position_row cached_secondary[G6TS_PEN_BANKS],
			    struct g6ts_pen_position_result *out)
{
	struct g6ts_pen_position pos;
	s64 tip_q32[G6TS_PEN_BANKS];
	s32 coords[G6TS_PEN_BANKS];
	bool role_zero, ring_ok = false, used_edge[G6TS_PEN_BANKS] = {};
	enum g6ts_pen_ring_status prep_ring;
	unsigned int bank, mode;
	u8 init_state;
	int ret;

	memset(out, 0, sizeof(*out));
	out->polar.tilt = G6TS_PEN_TILT_INVALID;
	out->polar.azimuth = G6TS_PEN_TILT_INVALID;

	if (frame->chip > 2)
		return -EINVAL;
	if ((u8)(frame->qualifier - 2) <= 2 || frame->detection_active != 1) {
		out->x = -1;
		out->y = -1;
		out->coarse_x = -1;
		out->coarse_y = -1;
		out->state[0] = 6;
		out->state[1] = 6;
		return 0;
	}

	role_zero = frame->receiver_state == 0;
	mode = role_zero ? 0 : 1;
	prep_ring = (!role_zero && ring == G6TS_PEN_RING_AVAILABLE) ?
		    G6TS_PEN_RING_AVAILABLE : G6TS_PEN_RING_UNAVAILABLE;
	ret = g6ts_pen_prepare_position(frame, &tuning->prepare, prep_ring, evidence, &pos);
	if (ret)
		return ret;
	out->edge_mode = pos.edge_mode;

	if (!pos.peaks_match) {
		out->x = -1;
		out->y = -1;
		out->coarse_x = -1;
		out->coarse_y = -1;
		out->state[0] = 6;
		out->state[1] = 6;
		return 0;
	}
	g6ts_pen_coarse_position(pos.primary, tuning->scales, out);

	if (prep_ring == G6TS_PEN_RING_AVAILABLE)
		memcpy(cached_secondary, pos.secondary, sizeof(pos.secondary));

	if (role_zero) {
		init_state = 4;
	} else {
		bool primary_valid = false;

		for (bank = 0; bank < G6TS_PEN_BANKS; bank++)
			primary_valid |= (evidence[bank] & G6TS_PEN_PRIMARY_PRESENT) &&
					 !(evidence[bank] & G6TS_PEN_PRIMARY_REJECTED);
		init_state = (ring == G6TS_PEN_RING_AVAILABLE &&
			      (tuning->prepare.prefer_ring || !primary_valid)) ?
			     G6TS_PEN_POSITION_RING : G6TS_PEN_POSITION_TIP;
	}

	for (bank = 0; bank < G6TS_PEN_BANKS; bank++) {
		u8 low = frame->low[bank], high = frame->high[bank];
		s8 peak = pos.primary[bank].peak;

		if (peak == low || peak == high) {
			if (!g6ts_pen_fit_edge(pos.primary, bank, low, high, role_zero,
					       &tuning->edge, &tip_q32[bank])) {
				out->state[0] = G6TS_PEN_POSITION_LOST;
				out->state[1] = G6TS_PEN_POSITION_LOST;
				return 0;
			}
			used_edge[bank] = true;
		} else {
			u8 center = peak - pos.primary[bank].first;

			if (!g6ts_pen_fit_tip(&pos.primary[bank], center,
					      tuning->exponents[mode][bank],
					      &tip_q32[bank])) {
				out->state[0] = G6TS_PEN_POSITION_LOST;
				out->state[1] = G6TS_PEN_POSITION_LOST;
				return 0;
			}
		}
	}

	if (prep_ring == G6TS_PEN_RING_AVAILABLE) {
		ring_ok = true;
		for (bank = 0; bank < G6TS_PEN_BANKS; bank++) {
			g6ts_pen_fit_ring(&cached_secondary[bank], NULL,
					  frame->low[bank], frame->high[bank],
					  false, &cached_rings[bank]);
			ring_ok &= cached_rings[bank].valid;
		}
		if (!ring_ok && init_state == G6TS_PEN_POSITION_RING)
			init_state = G6TS_PEN_POSITION_TIP;
	}

	if (!role_zero && tuning->edge.tail_amplitude_threshold) {
		u32 thr = tuning->edge.tail_amplitude_threshold;

		for (bank = 0; bank < G6TS_PEN_BANKS; bank++) {
			u8 low = frame->low[bank], high = frame->high[bank];
			u8 peak = (u8)pos.primary[bank].peak;
			bool near_edge = (peak >= low && peak <= low + 2) ||
					 (peak + 2 >= high && peak <= high);
			const u32 *powers = pos.primary[bank].corrected;
			unsigned int side_idx;
			bool bank_primary_valid;

			if (near_edge)
				continue;
			side_idx = powers[3] >= powers[5] ? 2 : 6;
			if (int_sqrt64(powers[side_idx]) > thr ||
			    int_sqrt64(powers[6]) > thr) {
				init_state = 6;
			}
			bank_primary_valid = (evidence[bank] & G6TS_PEN_PRIMARY_PRESENT) &&
					     !(evidence[bank] & G6TS_PEN_PRIMARY_REJECTED);
			if (init_state != 4 && !bank_primary_valid &&
			    (powers[3] < powers[2] || powers[5] < powers[6]))
				init_state = G6TS_PEN_POSITION_LOST;
		}
	}

	for (bank = 0; bank < G6TS_PEN_BANKS; bank++) {
		if (!g6ts_pen_scale_position_signed(tip_q32[bank], tuning->scales[bank],
						    &coords[bank])) {
			out->state[0] = G6TS_PEN_POSITION_LOST;
			out->state[1] = G6TS_PEN_POSITION_LOST;
			return 0;
		}
		out->state[bank] = used_edge[bank] ? init_state : 4;
	}

	if (out->state[0] >= G6TS_PEN_POSITION_LOST) {
		out->x = -1;
		out->y = -1;
		if (out->state[0] == 6) {
			out->coarse_x = -1;
			out->coarse_y = -1;
			out->coarse_valid = false;
		}
		return 0;
	}

	out->x = coords[0];
	out->y = coords[1];
	out->pos_state = !role_zero && !used_edge[0] && !used_edge[1];
	out->valid = true;
	out->ring_valid = ring_ok;

	if (!role_zero)
		g6ts_pen_tilt_from_ring(tip_q32, cached_rings, cached_secondary,
					frame->low, frame->high, &tuning->tilt,
					&out->polar);
	return 0;
}
