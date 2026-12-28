// SPDX-License-Identifier: GPL-2.0
#include <linux/bitops.h>
#include <linux/limits.h>
#include <linux/math64.h>
#include <linux/string.h>

#include "g6ts_pen_palm.h"

#define G6TS_F32_SIGN_MASK	0x80000000U
#define G6TS_F32_EXP_MASK	0x7f800000U
#define G6TS_F32_FRAC_MASK	0x007fffffU
#define G6TS_F32_INF		0x7f800000U
#define G6TS_F32_QNAN		0x7fc00000U
#define G6TS_F32_RAD_TO_DEG	0x42652ee1U	/* 57.29578018f */
#define G6TS_F32_TEN		0x41200000U	/* 10.0f */
#define G6TS_F32_SEVEN_HUNDRED	0x442f0000U	/* 700.0f */

/* Q56 fixed-point constants for exact pure-integer atanf. */
#define G6TS_Q56_ONE		(1ULL << 56)
#define G6TS_Q56_TAN_PI_12	19307773895663010ULL
#define G6TS_Q56_SQRT3		124807414223828208ULL
#define G6TS_Q56_PI_6		37729268452380501ULL
#define G6TS_Q56_PI_2		113187805357141502ULL

static bool f32_is_nan(u32 a)
{
	return (a & 0x7fffffffU) > G6TS_F32_INF;
}

static bool f32_is_inf(u32 a)
{
	return (a & 0x7fffffffU) == G6TS_F32_INF;
}

static bool f32_is_zero(u32 a)
{
	return (a & 0x7fffffffU) == 0;
}

static u32 f32_pack(u32 sign, int exp, u64 sig)
{
	u64 half, rem, q;
	int shift;

	if (!sig)
		return sign;
	shift = fls64(sig) - 24;
	if (shift > 0) {
		exp += shift;
		half = 1ULL << (shift - 1);
		rem = sig & ((half << 1) - 1);
		q = sig >> shift;
		if (rem > half || (rem == half && (q & 1))) {
			q++;
			if (q == (1ULL << 24)) {
				q >>= 1;
				exp++;
			}
		}
		sig = q;
	} else if (shift < 0) {
		sig <<= -shift;
		exp += shift;
	}
	if (exp >= 255)
		return sign | G6TS_F32_INF;
	if (exp <= 0) {
		int sub = 1 - exp;

		if (sub > 25)
			return sign;
		half = 1ULL << (sub - 1);
		rem = sig & ((half << 1) - 1);
		q = sig >> sub;
		if (rem > half || (rem == half && (q & 1)))
			q++;
		return sign | (u32)q;
	}
	return sign | ((u32)exp << 23) | ((u32)sig & G6TS_F32_FRAC_MASK);
}

static void f32_unpack(u32 a, u32 *sign, int *exp, u32 *sig)
{
	*sign = a & G6TS_F32_SIGN_MASK;
	*exp = (a >> 23) & 0xff;
	*sig = a & G6TS_F32_FRAC_MASK;
	if (*exp) {
		*sig |= 1U << 23;
	} else if (*sig) {
		int lead = 24 - fls(*sig);

		*sig <<= lead;
		*exp = 1 - lead;
	}
}

static u32 f32_from_u32(u32 v)
{
	if (!v)
		return 0;
	return f32_pack(0, 127 + 23, v);
}

static u32 f32_from_s32(s32 v)
{
	if (!v)
		return 0;
	if (v < 0)
		return f32_pack(G6TS_F32_SIGN_MASK, 127 + 23, (u64)(-(s64)v));
	return f32_pack(0, 127 + 23, (u64)v);
}

static u32 f32_from_q24(u32 q24)
{
	if (!q24)
		return 0;
	return f32_pack(0, 127 - 1, q24);
}

static u32 f32_add(u32 a, u32 b)
{
	u32 sa, sb, siga, sigb;
	int ea, eb, diff;
	u64 ma, mb;

	if (f32_is_nan(a) || f32_is_nan(b))
		return G6TS_F32_QNAN;
	if (f32_is_inf(a))
		return (f32_is_inf(b) && (a ^ b) == G6TS_F32_SIGN_MASK) ? G6TS_F32_QNAN : a;
	if (f32_is_inf(b))
		return b;
	if (f32_is_zero(a))
		return f32_is_zero(b) ? (a & b) : b;
	if (f32_is_zero(b))
		return a;

	f32_unpack(a, &sa, &ea, &siga);
	f32_unpack(b, &sb, &eb, &sigb);
	if (ea < eb || (ea == eb && siga < sigb)) {
		u32 tu;
		int ti;

		tu = sa; sa = sb; sb = tu;
		ti = ea; ea = eb; eb = ti;
		tu = siga; siga = sigb; sigb = tu;
	}
	diff = ea - eb;
	if (diff > 27)
		return a;
	ma = (u64)siga << 3;
	mb = (u64)sigb << 3;
	if (diff) {
		u64 sticky = (mb & ((1ULL << diff) - 1)) != 0;

		mb = (mb >> diff) | sticky;
	}
	if (sa == sb)
		return f32_pack(sa, ea - 3, ma + mb);
	if (ma == mb)
		return 0;
	return f32_pack(sa, ea - 3, ma - mb);
}

static u32 f32_sub(u32 a, u32 b)
{
	return f32_add(a, b ^ G6TS_F32_SIGN_MASK);
}

static u32 f32_mul(u32 a, u32 b)
{
	u32 sa, sb, siga, sigb, sign;
	int ea, eb;

	if (f32_is_nan(a) || f32_is_nan(b))
		return G6TS_F32_QNAN;
	sign = (a ^ b) & G6TS_F32_SIGN_MASK;
	if (f32_is_inf(a) || f32_is_inf(b))
		return (f32_is_zero(a) || f32_is_zero(b)) ? G6TS_F32_QNAN : (sign | G6TS_F32_INF);
	if (f32_is_zero(a) || f32_is_zero(b))
		return sign;

	f32_unpack(a, &sa, &ea, &siga);
	f32_unpack(b, &sb, &eb, &sigb);
	return f32_pack(sign, ea + eb - 127 - 23, (u64)siga * sigb);
}

static u32 f32_div(u32 a, u32 b)
{
	u32 sa, sb, siga, sigb, sign;
	int ea, eb, exp;
	u64 num, q, rem;

	if (f32_is_nan(a) || f32_is_nan(b))
		return G6TS_F32_QNAN;
	sign = (a ^ b) & G6TS_F32_SIGN_MASK;
	if (f32_is_inf(a))
		return f32_is_inf(b) ? G6TS_F32_QNAN : (sign | G6TS_F32_INF);
	if (f32_is_inf(b))
		return sign;
	if (f32_is_zero(b))
		return f32_is_zero(a) ? G6TS_F32_QNAN : (sign | G6TS_F32_INF);
	if (f32_is_zero(a))
		return sign;

	f32_unpack(a, &sa, &ea, &siga);
	f32_unpack(b, &sb, &eb, &sigb);
	num = (u64)siga << 26;
	q = div64_u64_rem(num, sigb, &rem);
	if (rem)
		q |= 1;
	exp = ea - eb + 127 - 3;
	return f32_pack(sign, exp, q);
}

static int f32_cmp(u32 a, u32 b)
{
	s32 sa, sb;

	if (f32_is_zero(a) && f32_is_zero(b))
		return 0;
	sa = (a & G6TS_F32_SIGN_MASK) ? -(s32)(a & 0x7fffffffU) : (s32)(a & 0x7fffffffU);
	sb = (b & G6TS_F32_SIGN_MASK) ? -(s32)(b & 0x7fffffffU) : (s32)(b & 0x7fffffffU);
	return (sa > sb) - (sa < sb);
}

static s32 f32_to_s32_trunc(u32 a)
{
	u32 sign, sig;
	int exp, shift;
	u64 val;

	if (f32_is_nan(a) || f32_is_zero(a))
		return 0;
	if (f32_is_inf(a))
		return (a & G6TS_F32_SIGN_MASK) ? S32_MIN : S32_MAX;
	f32_unpack(a, &sign, &exp, &sig);
	shift = (exp - 127) - 23;
	if (shift >= 8)
		return sign ? S32_MIN : S32_MAX;
	if (shift < -24)
		return 0;
	val = shift >= 0 ? ((u64)sig << shift) : ((u64)sig >> -shift);
	if (sign)
		return val >= (u64)S32_MAX + 1 ? S32_MIN : -(s32)val;
	return val >= (u64)S32_MAX ? S32_MAX : (s32)val;
}

static u64 q56_mul(u64 a, u64 b)
{
	return (u64)(((unsigned __int128)a * b + (1ULL << 55)) >> 56);
}

/* Compute floor(num / den * 2^56) for 0 <= num <= den < 2^63 without __udivti3. */
static u64 q56_div_unit(u64 num, u64 den)
{
	u64 q = 0, rem = num;
	int i;

	for (i = 0; i < 56; i++) {
		q <<= 1;
		rem <<= 1;
		if (rem >= den) {
			rem -= den;
			q |= 1;
		}
	}
	if ((rem << 1) >= den)
		q++;
	return q;
}

/* Pure-integer atanf(x) accurate to < 1 ULP of binary32 across all inputs. */
static u32 f32_atan(u32 x_bits)
{
	u32 sign, sig;
	int exp, shift;
	bool invert = false, reduce = false;
	u64 a_q56, t, t2, term, sum, res;

	if (f32_is_nan(x_bits))
		return G6TS_F32_QNAN;
	sign = x_bits & G6TS_F32_SIGN_MASK;
	if (f32_is_zero(x_bits))
		return sign;
	if (f32_is_inf(x_bits))
		return f32_pack(sign, 127 - 33, G6TS_Q56_PI_2);

	f32_unpack(x_bits & ~G6TS_F32_SIGN_MASK, &sign, &exp, &sig);
	sign = x_bits & G6TS_F32_SIGN_MASK;
	shift = exp - 127;

	/* |x| < 2^-13: atan(x) == x in binary32. */
	if (shift < -13)
		return x_bits;
	/* |x| >= 2^25: atan(|x|) == pi/2 in binary32. */
	if (shift >= 25)
		return f32_pack(sign, 127 - 33, G6TS_Q56_PI_2);

	/* Map |x| into Q56 value in [0, 1], inverting if |x| > 1. */
	if (shift >= 0) {
		u32 mag = x_bits & ~G6TS_F32_SIGN_MASK;

		if (mag > 0x3f800000U) {
			u32 inv = f32_div(0x3f800000U, mag);
			u32 inv_sign;

			invert = true;
			f32_unpack(inv, &inv_sign, &exp, &sig);
			shift = exp - 127;
		}
	}

	/* Now |x| <= 1, so sig * 2^(shift - 23) <= 1. Convert to Q56. */
	if (shift + 33 >= 0)
		a_q56 = (u64)sig << (shift + 33);
	else
		a_q56 = (u64)sig >> -(shift + 33);

	/* Second reduction: if a > tan(pi/12), t = (a*sqrt(3) - 1) / (a + sqrt(3)). */
	if (a_q56 > G6TS_Q56_TAN_PI_12) {
		u64 num = q56_mul(a_q56, G6TS_Q56_SQRT3);
		u64 den = a_q56 + G6TS_Q56_SQRT3;
		bool neg_t = num < G6TS_Q56_ONE;
		u64 diff = neg_t ? (G6TS_Q56_ONE - num) : (num - G6TS_Q56_ONE);

		reduce = true;
		t = q56_div_unit(diff, den);
		t2 = q56_mul(t, t);
		sum = t;
		term = q56_mul(t, t2);
		sum -= div64_u64(term, 3);
		term = q56_mul(term, t2);
		sum += div64_u64(term, 5);
		term = q56_mul(term, t2);
		sum -= div64_u64(term, 7);
		term = q56_mul(term, t2);
		sum += div64_u64(term, 9);
		term = q56_mul(term, t2);
		sum -= div64_u64(term, 11);
		term = q56_mul(term, t2);
		sum += div64_u64(term, 13);
		res = neg_t ? (G6TS_Q56_PI_6 - sum) : (G6TS_Q56_PI_6 + sum);
	} else {
		t = a_q56;
		t2 = q56_mul(t, t);
		sum = t;
		term = q56_mul(t, t2);
		sum -= div64_u64(term, 3);
		term = q56_mul(term, t2);
		sum += div64_u64(term, 5);
		term = q56_mul(term, t2);
		sum -= div64_u64(term, 7);
		term = q56_mul(term, t2);
		sum += div64_u64(term, 9);
		term = q56_mul(term, t2);
		sum -= div64_u64(term, 11);
		term = q56_mul(term, t2);
		sum += div64_u64(term, 13);
		res = sum;
	}

	if (invert)
		res = G6TS_Q56_PI_2 - res;
	(void)reduce;
	return f32_pack(sign, 127 - 33, res);
}

void g6ts_pen_palm_reset(struct g6ts_pen_palm_state *state)
{
	u8 handedness = state->handedness;
	u16 screen_angle = state->screen_angle;

	memset(state, 0, sizeof(*state));
	state->handedness = handedness;
	state->screen_angle = screen_angle;
}

s16 g6ts_pen_palm_angle(u32 blob_x_bits, u32 blob_y_bits,
			u32 pen_x_bits, u32 pen_y_bits,
			bool flip_x, bool flip_y, bool swap_axes)
{
	static const u8 map_normal[16] = {
		1, 1, 0, 3, 2, 2, 4, 5, 5, 4, 2, 2, 3, 0, 1, 1,
	};
	static const u8 map_swapped[16] = {
		1, 1, 0, 3, 2, 2, 4, 5, 5, 4, 2, 2, 2, 2, 4, 5,
	};
	u32 dy = f32_sub(blob_y_bits, pen_y_bits);
	u32 dx = f32_sub(blob_x_bits, pen_x_bits);
	u32 ang = f32_mul(f32_atan(f32_div(dy, dx)), G6TS_F32_RAD_TO_DEG);
	s16 deg = (s16)f32_to_s32_trunc(ang);
	unsigned int idx = ((unsigned int)flip_x << 3) |
			   ((unsigned int)flip_y << 2) |
			   ((unsigned int)(f32_cmp(blob_x_bits, pen_x_bits) > 0) << 1) |
			   (unsigned int)(f32_cmp(blob_y_bits, pen_y_bits) > 0);
	u8 op = swap_axes ? map_swapped[idx] : map_normal[idx];

	switch (op) {
	case 0:
		return (s16)-deg;
	case 1:
		return (s16)(180 - deg);
	case 2:
		return (s16)(deg + 180);
	case 3:
		return (s16)(360 - deg);
	case 4:
		return (s16)(deg + 360);
	case 5:
		return deg;
	default:
		return 0;
	}
}

bool g6ts_pen_palm_radial(struct g6ts_pen_palm_state *state,
			  const struct g6ts_pen_palm_tuning *cfg,
			  u32 blob_x_bits, u32 blob_y_bits)
{
	u16 az_deg = state->azimuth_cdeg / 100;
	bool has_tilt_az = state->tilt_cdeg != 0 && state->azimuth_cdeg != 0xffff;
	s16 az_start, az_end, theta, d_blob, d_span;

	if (!cfg->radial_enable)
		return false;
	if (!state->seen_tilt_az) {
		if (!has_tilt_az)
			return false;
		state->seen_tilt_az = true;
	}

	if (has_tilt_az) {
		u16 span_l = state->handedness ? cfg->left_span_left : cfg->right_span_left;
		u16 span_r = state->handedness ? cfg->left_span_right : cfg->right_span_right;

		az_start = (s16)(az_deg - span_l);
		if (az_start < 0)
			az_start += 360;
		az_end = (s16)(az_deg + span_r);
		if (az_end >= 360)
			az_end -= 360;
	} else {
		u16 ang = state->screen_angle;

		if (!state->handedness) {
			ang = (u16)(ang + 90);
			if (ang == 360)
				ang = 0;
		}
		az_start = (s16)(cfg->fallback_start + ang);
		if (az_start >= 360)
			az_start -= 360;
		az_end = (s16)(cfg->fallback_end + ang);
		if (az_end >= 360)
			az_end -= 360;
	}

	theta = g6ts_pen_palm_angle(blob_x_bits, blob_y_bits,
				    state->pen_x_bits, state->pen_y_bits,
				    cfg->flip_x, cfg->flip_y, cfg->swap_axes);

	if (cfg->adaptive_enable == 1) {
		s16 delta = state->adaptive_delta;
		s32 edge_diff = 0;

		if (delta < 0)
			edge_diff = delta + az_start;
		else if (delta > 0)
			edge_diff = delta - az_end;
		if (edge_diff < 0)
			edge_diff = -edge_diff;
		if (edge_diff > 10) {
			az_start = (s16)((s16)(az_start - delta) % 360);
			az_end = (s16)((s16)(az_end - delta) % 360);
		}
	}

	d_blob = (s16)(theta - az_start);
	if (az_start > theta)
		d_blob += 360;
	d_span = (s16)(az_end - az_start);
	if (az_start > az_end)
		d_span += 360;
	return d_blob <= d_span;
}

bool g6ts_pen_palm_border(const struct g6ts_pen_palm_state *state,
			  const struct g6ts_pen_palm_tuning *cfg,
			  u32 blob_x_bits, u32 blob_y_bits)
{
	/* [handedness (0/1)][angle_idx (0..3)][edge (0=L,1=R,2=T,3=B)] */
	static const u8 border_mask[32] = {
		1, 0, 0, 1,	/* right-hand,   0 deg */
		0, 1, 0, 1,	/* right-hand,  90 deg */
		0, 1, 1, 0,	/* right-hand, 180 deg */
		1, 0, 1, 0,	/* right-hand, 270 deg */
		0, 1, 0, 1,	/* left-hand,    0 deg */
		0, 1, 1, 0,	/* left-hand,   90 deg */
		1, 0, 1, 0,	/* left-hand,  180 deg */
		0, 1, 0, 1,	/* left-hand,  270 deg */
	};
	u32 x = blob_x_bits, y = blob_y_bits;
	u32 margin_x, hi_x, margin_y, hi_y;
	unsigned int idx;

	if (!cfg->border_enable || !cfg->cols || !cfg->rows ||
	    f32_is_zero(cfg->pitch_mm_bits[0]) || f32_is_zero(cfg->pitch_mm_bits[1]))
		return false;

	idx = state->handedness ? 16U : 0U;
	switch (state->screen_angle) {
	case 90:
		idx |= 4U;
		break;
	case 180:
		idx |= 8U;
		break;
	case 270:
		idx |= 12U;
		break;
	default:
		break;
	}

	if (cfg->flip_x)
		x = f32_sub(f32_from_u32(cfg->cols - 1), x);
	if (cfg->flip_y)
		y = f32_sub(f32_from_u32(cfg->rows - 1), y);

	margin_x = f32_div(G6TS_F32_TEN, cfg->pitch_mm_bits[0]);
	hi_x = f32_sub(f32_from_u32(cfg->cols - 1), margin_x);
	margin_y = f32_div(G6TS_F32_TEN, cfg->pitch_mm_bits[1]);
	hi_y = f32_sub(f32_from_u32(cfg->rows - 1), margin_y);

	if (f32_cmp(x, hi_x) > 0)
		idx |= 1U;
	else if (f32_cmp(x, margin_x) < 0)
		idx |= 0U;
	else if (f32_cmp(y, hi_y) > 0)
		idx |= 3U;
	else if (f32_cmp(y, margin_y) < 0)
		idx |= 2U;
	else
		return false;

	return border_mask[idx] != 0;
}

s16 g6ts_pen_palm_update_adaptive(struct g6ts_pen_palm_state *state,
				  const struct g6ts_pen_palm_tuning *cfg,
				  u32 blob_x_bits, u32 blob_y_bits,
				  u16 blob_pixels, u32 frame_rate_bits)
{
	s16 theta = g6ts_pen_palm_angle(blob_x_bits, blob_y_bits,
					state->pen_x_bits, state->pen_y_bits,
					cfg->flip_x, cfg->flip_y, cfg->swap_axes);
	u16 az_deg;
	u32 count_bits, limit_bits;

	if (blob_pixels < 16)
		return theta;

	az_deg = state->azimuth_cdeg / 100;
	state->delta_accum += (s32)az_deg - (s32)theta;
	state->delta_count++;
	count_bits = f32_from_s32(state->delta_count);
	limit_bits = f32_mul(frame_rate_bits, G6TS_F32_SEVEN_HUNDRED);
	if (f32_cmp(count_bits, limit_bits) >= 0 && state->delta_count > 0) {
		state->adaptive_delta = (s16)(state->delta_accum / state->delta_count);
		state->delta_accum = 0;
		state->delta_count = 0;
	}
	return theta;
}

void g6ts_pen_palm_update_pen(struct g6ts_pen_palm_state *state,
			      const struct g6ts_pen_palm_tuning *cfg,
			      u32 x_max, u32 y_max, bool in_range,
			      s32 pen_x, s32 pen_y, u16 tilt_cdeg,
			      u16 azimuth_cdeg, u64 now_ns)
{
	if (!in_range || !cfg || !cfg->cols || !cfg->rows || !x_max || !y_max) {
		state->pen_active = false;
		state->seen_tilt_az = false;
		state->delta_accum = 0;
		state->delta_count = 0;
		return;
	}

	if (pen_x < 0)
		pen_x = 0;
	if (pen_y < 0)
		pen_y = 0;

	state->pen_x_bits = f32_div(f32_mul(f32_from_u32((u32)pen_x),
					    f32_from_u32(cfg->cols - 1)),
				    f32_from_u32(x_max));
	state->pen_y_bits = f32_div(f32_mul(f32_from_u32((u32)pen_y),
					    f32_from_u32(cfg->rows - 1)),
				    f32_from_u32(y_max));
	state->tilt_cdeg = tilt_cdeg;
	state->azimuth_cdeg = azimuth_cdeg;
	state->last_pen_ns = now_ns;
	state->pen_active = true;
}

static bool g6ts_pen_palm_near_tip(const struct g6ts_pen_palm_state *state,
				   const struct g6ts_pen_palm_tuning *cfg,
				   u32 blob_x_bits, u32 blob_y_bits)
{
	u32 dx, dy, dist_sq, limit;

	if (!cfg->near_tip_dist_sq)
		return false;
	dx = f32_sub(state->pen_x_bits, blob_x_bits);
	dy = f32_sub(state->pen_y_bits, blob_y_bits);
	dist_sq = f32_add(f32_mul(dx, dx), f32_mul(dy, dy));
	limit = f32_from_u32(cfg->near_tip_dist_sq);
	return f32_cmp(dist_sq, limit) <= 0;
}

bool g6ts_pen_palm_should_suppress(struct g6ts_pen_palm_state *state,
				   const struct g6ts_pen_palm_tuning *cfg,
				   u32 sensor_x_q24, u32 sensor_y_q24,
				   u64 now_ns, u64 timeout_ns,
				   enum g6ts_pen_palm_mode mode)
{
	struct g6ts_pen_palm_tuning eff;
	u32 blob_x_bits, blob_y_bits;

	if (!cfg || mode == G6TS_PEN_PALM_OFF)
		return false;

	if (!state->pen_active)
		return false;
	if (timeout_ns && now_ns >= state->last_pen_ns &&
	    now_ns - state->last_pen_ns > timeout_ns) {
		state->pen_active = false;
		state->seen_tilt_az = false;
		state->delta_accum = 0;
		state->delta_count = 0;
		return false;
	}

	blob_x_bits = f32_from_q24(sensor_x_q24);
	blob_y_bits = f32_from_q24(sensor_y_q24);

	if (g6ts_pen_palm_near_tip(state, cfg, blob_x_bits, blob_y_bits)) {
		state->near_tip_suppressed++;
		return true;
	}

	eff = *cfg;
	if (mode == G6TS_PEN_PALM_RADIAL) {
		eff.radial_enable = 1;
		eff.border_enable = 0;
	} else if (mode == G6TS_PEN_PALM_RADIAL_BORDER) {
		eff.radial_enable = 1;
		eff.border_enable = 1;
	}

	if (g6ts_pen_palm_radial(state, &eff, blob_x_bits, blob_y_bits)) {
		state->radial_suppressed++;
		return true;
	}
	if (g6ts_pen_palm_border(state, &eff, blob_x_bits, blob_y_bits)) {
		state->border_suppressed++;
		return true;
	}
	return false;
}
