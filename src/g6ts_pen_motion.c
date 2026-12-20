// SPDX-License-Identifier: GPL-2.0
#include <linux/bitops.h>
#include <linux/limits.h>
#include <linux/math.h>
#include <linux/math64.h>

#include "g6ts_pen_motion.h"

#define G6TS_FP_SIGN		0x80000000U
#define G6TS_FP_INFINITY	0x7f800000U
#define G6TS_FP_NAN		0x7fc00000U
#define G6TS_FP_HIDDEN		BIT(23)
#define G6TS_FP_FRACTION	(G6TS_FP_HIDDEN - 1)

/* Positive finite bits represent significand * 2^power. */
static u32 g6ts_fp_significand(u32 bits)
{
	return (bits & G6TS_FP_FRACTION) |
	       ((bits & G6TS_FP_INFINITY) ? G6TS_FP_HIDDEN : 0);
}

static int g6ts_fp_power(u32 bits)
{
	int exponent = (bits & G6TS_FP_INFINITY) >> 23;

	return (exponent ? exponent : 1) - 150;
}

static unsigned __int128 g6ts_fp_round(unsigned __int128 value, int shift)
{
	unsigned __int128 half, rounded, remainder;

	if (shift <= 0)
		return value << -shift;
	/* The motion intermediates have at most 126 significant bits. */
	if (shift >= 128)
		return 0;
	half = (unsigned __int128)1 << (shift - 1);
	rounded = value >> shift;
	remainder = value & ((half << 1) - 1);
	return rounded + (remainder > half || (remainder == half && (rounded & 1)));
}

static u32 g6ts_fp_pack(unsigned __int128 value, int power)
{
	u64 high = value >> 64;
	int bits = high ? 64 + fls64(high) : fls64(value);
	int shift, exponent;
	u32 sig;

	if (!bits)
		return 0;
	shift = bits - 24;
	if (power + shift < -149)
		shift = -149 - power;
	sig = g6ts_fp_round(value, shift);
	exponent = power + shift + 150;
	if (sig == 2 * G6TS_FP_HIDDEN) {
		exponent++;
		sig >>= 1;
	}
	if (exponent >= 255)
		return G6TS_FP_INFINITY;
	if (sig < G6TS_FP_HIDDEN)
		return sig;
	return (exponent << 23) | (sig & G6TS_FP_FRACTION);
}

static u32 g6ts_fp_multiply(u32 a, u32 b)
{
	u32 sign = (a ^ b) & G6TS_FP_SIGN;

	a &= ~G6TS_FP_SIGN;
	b &= ~G6TS_FP_SIGN;
	if (a > G6TS_FP_INFINITY || b > G6TS_FP_INFINITY)
		return G6TS_FP_NAN;
	if (a == G6TS_FP_INFINITY || b == G6TS_FP_INFINITY)
		return a && b ? sign | G6TS_FP_INFINITY : G6TS_FP_NAN;
	return sign | g6ts_fp_pack((u64)g6ts_fp_significand(a) * g6ts_fp_significand(b),
				   g6ts_fp_power(a) + g6ts_fp_power(b));
}

static u32 g6ts_motion_velocity(s32 displacement, u8 elapsed)
{
	u32 magnitude = displacement < 0 ? -(u32)displacement : (u32)displacement;
	u32 sign = displacement < 0 ? G6TS_FP_SIGN : 0;
	u32 bits, sig, remainder;
	int shift;

	if (!elapsed)
		return magnitude ? sign | G6TS_FP_INFINITY : G6TS_FP_NAN;
	if (!magnitude)
		return 0;

	/* The integer displacement is rounded before the binary32 division. */
	bits = g6ts_fp_pack(magnitude, 0);
	sig = g6ts_fp_significand(bits);
	shift = fls(elapsed) - 1;
	if ((sig << shift) < (u32)elapsed * G6TS_FP_HIDDEN)
		shift++;
	sig = div_u64_rem((u64)sig << shift, elapsed, &remainder);
	sig += 2 * remainder > elapsed || (2 * remainder == elapsed && (sig & 1));
	return sign | g6ts_fp_pack(sig, g6ts_fp_power(bits) - shift);
}

static s32 g6ts_fp_truncate(u32 bits)
{
	bool negative = bits & G6TS_FP_SIGN;
	int power = g6ts_fp_power(bits);
	u32 sig = g6ts_fp_significand(bits);

	if ((bits & ~G6TS_FP_SIGN) > G6TS_FP_INFINITY)
		return 0;
	if (power >= 8)
		return negative ? S32_MIN : S32_MAX;
	if (power <= -24)
		return 0;
	sig = power < 0 ? sig >> -power : sig << power;
	return negative ? -(s32)sig : (s32)sig;
}

static u32 g6ts_motion_speed(u32 x, u32 y)
{
	unsigned __int128 squared;
	u32 y_square, sum, root;
	u64 radicand, midpoint;
	int power, root_power;

	x &= ~G6TS_FP_SIGN;
	y &= ~G6TS_FP_SIGN;
	if (x > G6TS_FP_INFINITY || y > G6TS_FP_INFINITY)
		return G6TS_FP_NAN;
	if (x == G6TS_FP_INFINITY || y == G6TS_FP_INFINITY)
		return G6TS_FP_INFINITY;

	/*
	 * Finite nonzero velocities range from 1/255 to 2^31 in magnitude.
	 * Their exact squares fit on a 2^-62 grid. Round Y first, then fuse
	 * the X square with the rounded Y square.
	 */
	y_square = g6ts_fp_multiply(y, y);
	squared = 0;
	if (x) {
		squared = (u64)g6ts_fp_significand(x) * g6ts_fp_significand(x);
		squared <<= 2 * g6ts_fp_power(x) + 62;
	}
	if (y_square)
		squared += (unsigned __int128)g6ts_fp_significand(y_square) <<
			   (g6ts_fp_power(y_square) + 62);
	sum = g6ts_fp_pack(squared, -62);
	if (!sum)
		return 0;

	power = g6ts_fp_power(sum);
	root_power = ((power + 23) >> 1) - 23;
	radicand = (u64)g6ts_fp_significand(sum) << (power - 2 * root_power + 2);
	root = int_sqrt64(radicand >> 2);
	midpoint = 2 * root + 1;
	return g6ts_fp_pack(root + (radicand >= midpoint * midpoint), root_power);
}

bool g6ts_pen_motion_update(struct g6ts_pen_motion *state,
			    const struct g6ts_pen_motion_tuning *tuning,
			    bool waiting, u8 frame, s32 x, s32 y)
{
	u32 dx = (u32)x - state->x;
	u32 dy = (u32)y - state->y;
	u32 radius = tuning->initial_radius;
	u8 elapsed = frame - state->last_frame;

	if (waiting) {
		state->velocity_x = 0;
		state->velocity_y = 0;
	} else {
		if (!state->anchored) {
			u32 frames = g6ts_fp_pack(elapsed, 0);
			u32 speed = g6ts_motion_speed(state->velocity_x, state->velocity_y);

			dx -= g6ts_fp_truncate(g6ts_fp_multiply(state->velocity_x, frames));
			dy -= g6ts_fp_truncate(g6ts_fp_multiply(state->velocity_y, frames));
			radius = (u32)tuning->base_radius +
				 g6ts_fp_truncate(g6ts_fp_multiply(speed, tuning->speed_gain));
		}
		/* The processor compares signed, wrapping 32-bit squared distances. */
		if ((s32)(dx * dx + dy * dy) >= (s32)(radius * radius))
			return false;
		state->velocity_x = g6ts_motion_velocity((u32)x - state->x, elapsed);
		state->velocity_y = g6ts_motion_velocity((u32)y - state->y, elapsed);
	}
	state->anchored = waiting;
	state->x = x;
	state->y = y;
	state->last_frame = frame;
	return true;
}
