// SPDX-License-Identifier: GPL-2.0
#include <linux/bitops.h>
#include <linux/errno.h>
#include <linux/limits.h>
#include <linux/log2.h>
#include <linux/math.h>
#include <linux/math64.h>
#include <linux/string.h>

#include "g6ts_pen_position.h"

#define G6TS_F32_MANTISSA_BITS	24
#define G6TS_F32_FRACTION_MASK	0x7fffff
#define G6TS_F32_MAX_GAIN	0x4f800000 /* 2^32 */
#define G6TS_RING_FRACTION_BITS	32
#define G6TS_BASELINE_FRACTION_BITS	55
#define G6TS_BASELINE_ONE	BIT_ULL(G6TS_BASELINE_FRACTION_BITS)

static u32 g6ts_pen_power(s16 real, s16 imaginary)
{
	return (u32)(real * real) + (u32)(imaginary * imaginary);
}

static u64 g6ts_pen_round_shift(u64 value, unsigned int shift)
{
	u64 half = 1ULL << (shift - 1);
	u64 whole = value >> shift;
	u64 remainder = value & ((half << 1) - 1);

	return whole + (remainder > half || (remainder == half && (whole & 1)));
}

static unsigned int g6ts_pen_f32_shift(u64 value)
{
	int bits = fls64(value);

	return bits > G6TS_F32_MANTISSA_BITS ? bits - G6TS_F32_MANTISSA_BITS : 0;
}

static u64 g6ts_pen_f32_integer(u64 value)
{
	unsigned int shift = g6ts_pen_f32_shift(value);

	return shift ? g6ts_pen_round_shift(value, shift) << shift : value;
}

static u32 g6ts_pen_edge_power(u32 reference, u32 gain, unsigned int attenuation)
{
	unsigned int mantissa, shift;
	int exponent = (gain >> 23) & 0xff;
	u64 product;

	/*
	 * The input integer and the product are rounded separately to
	 * binary32 precision. Subnormal gains always truncate to zero
	 * with the bounded integer input powers.
	 */
	if (!exponent)
		return 0;

	mantissa = (gain & G6TS_F32_FRACTION_MASK) | (1U << 23);
	product = g6ts_pen_f32_integer(reference) * mantissa;
	shift = g6ts_pen_f32_shift(product);
	if (shift)
		product = g6ts_pen_round_shift(product, shift);
	exponent += (int)shift - (int)attenuation - 150;

	if (exponent < 0)
		return -exponent >= 64 ? 0 : product >> -exponent;
	if (exponent >= 32 || product > (U32_MAX >> exponent))
		return U32_MAX;
	return product << exponent;
}

static int g6ts_pen_prepare_row(const struct g6ts_pen_dft_row *row, int low,
				int high, const u32 gain[2],
				struct g6ts_pen_position_row *position)
{
	int index, first = row->first, last = row->last, peak = row->peak;
	u32 reference;

	if (last - first != G6TS_PEN_ANTENNAS_PER_ROW - 1 ||
	    peak < first || peak > last || peak < low || peak > high)
		return -EPROTO;
	if (gain[0] > G6TS_F32_MAX_GAIN || gain[1] > G6TS_F32_MAX_GAIN)
		return -EINVAL;

	position->first = first;
	position->peak = peak;
	for (index = 0; index < G6TS_PEN_ANTENNAS_PER_ROW; index++) {
		u32 power = g6ts_pen_power(row->real[index], row->imaginary[index]);

		position->measured[index] = power;
		position->corrected[index] = power;
	}
	if (first >= low && last <= high)
		return 0;

	index = (first < low ? low : high) - peak + 4;
	if (index < 0 || index >= G6TS_PEN_ANTENNAS_PER_ROW)
		return -EPROTO;
	reference = position->measured[index];
	for (index = 0; index < G6TS_PEN_ANTENNAS_PER_ROW; index++) {
		int antenna = first + index;

		if (antenna < low)
			position->corrected[index] =
				g6ts_pen_edge_power(reference, gain[0], low - antenna - 1);
		else if (antenna > high)
			position->corrected[index] =
				g6ts_pen_edge_power(reference, gain[1], antenna - peak - 1);
		else
			continue;
		position->measured[index] = 0;
	}
	return 0;
}

static bool g6ts_pen_peak_matches(const struct g6ts_pen_position_row *row)
{
	unsigned int index, peak = 0;

	for (index = 1; index < G6TS_PEN_ANTENNAS_PER_ROW; index++)
		if (row->corrected[index] > row->corrected[peak])
			peak = index;
	return row->first + (int)peak == row->peak;
}

static u32 g6ts_pen_ring_amplitude(u32 power)
{
	u64 rounded = g6ts_pen_f32_integer(power);
	u32 root = int_sqrt64(rounded);
	u32 next = root + 1;
	/* Compare with the midpoint below the next integer in binary32. */
	unsigned int shift = 25 - fls(next) + is_power_of_2(next);
	u64 midpoint = ((u64)next << shift) - 1;

	return root + ((rounded << (2 * shift)) >= midpoint * midpoint);
}

static s64 g6ts_pen_ring_ratio_q32(s32 moment, u32 total)
{
	u32 magnitude = abs(moment);
	u64 sig, remainder;
	int exponent, shift;

	if (!magnitude)
		return 0;
	exponent = fls(magnitude) - fls(total);
	if (exponent >= 0 ? magnitude < ((u64)total << exponent) :
			    ((u64)magnitude << -exponent) < total)
		exponent--;

	shift = 23 - exponent;
	sig = div64_u64_rem((u64)magnitude << shift, total, &remainder);
	sig += remainder * 2 > total || (remainder * 2 == total && (sig & 1));
	shift = G6TS_RING_FRACTION_BITS - shift;
	sig = shift < 0 ? g6ts_pen_round_shift(sig, -shift) : sig << shift;
	return moment < 0 ? -(s64)sig : (s64)sig;
}

static bool g6ts_pen_provisional_ring(const u32 *powers, s8 first, s64 *out)
{
	u32 amplitude[5], baseline = U32_MAX, total = 0;
	s32 moment = 0;
	unsigned int index;

	for (index = 0; index < 5; index++) {
		amplitude[index] = g6ts_pen_ring_amplitude(powers[index + 2]);
		if (amplitude[index] < baseline)
			baseline = amplitude[index];
	}
	for (index = 0; index < 5; index++) {
		s8 antenna = first + (int)index + 2;
		u32 weight = amplitude[index] - baseline;

		total += weight;
		moment += antenna * (s32)weight;
		moment = moment < 0 ? -(s32)g6ts_pen_f32_integer(-moment) :
				      (s32)g6ts_pen_f32_integer(moment);
	}
	if (!total)
		return false;
	*out = g6ts_pen_ring_ratio_q32(moment, total);
	return true;
}

int g6ts_pen_prepare_position(const struct g6ts_pen_ccp_frame *frame,
			      const struct g6ts_pen_position_tuning *tuning,
			      enum g6ts_pen_ring_status ring,
			      const u8 evidence[G6TS_PEN_BANKS],
			      struct g6ts_pen_position *position)
{
	struct g6ts_pen_dft_row row;
	u32 stronger = 0;
	unsigned int bank, mode;
	bool primary_valid = false;
	int ret;

	if (!frame->limits_present)
		return -ENODATA;
	if (tuning->lower_threshold > tuning->upper_threshold)
		return -EINVAL;
	memset(position, 0, sizeof(*position));

	for (bank = 0; bank < G6TS_PEN_BANKS; bank++) {
		u32 power;

		ret = g6ts_pen_ccp_read_row(frame, bank, 0, &row);
		if (ret)
			return ret;
		power = g6ts_pen_power(row.real[4], row.imaginary[4]);
		if (power > stronger)
			stronger = power;
	}
	mode = stronger > tuning->upper_threshold ? 0 :
	       stronger > tuning->lower_threshold ? 1 : 2;
	position->edge_mode = mode;
	position->peaks_match = true;

	for (bank = 0; bank < G6TS_PEN_BANKS; bank++) {
		const u32 *gain = tuning->edge_gain[mode][bank];
		int low = frame->low[bank], high = frame->high[bank];

		ret = g6ts_pen_ccp_read_row(frame, bank, frame->primary_rows[bank], &row);
		if (ret)
			return ret;
		ret = g6ts_pen_prepare_row(&row, low, high, gain, &position->primary[bank]);
		if (ret)
			return ret;
		position->peaks_match &= g6ts_pen_peak_matches(&position->primary[bank]);
		primary_valid |= (evidence[bank] & G6TS_PEN_PRIMARY_PRESENT) &&
				 !(evidence[bank] & G6TS_PEN_PRIMARY_REJECTED);
	}
	if (!position->peaks_match) {
		position->state = G6TS_PEN_POSITION_LOST;
		return 0;
	}
	if (ring == G6TS_PEN_RING_UNKNOWN)
		return 0;
	position->state = G6TS_PEN_POSITION_TIP;
	if (ring != G6TS_PEN_RING_AVAILABLE)
		return 0;
	if (tuning->prefer_ring || !primary_valid)
		position->state = G6TS_PEN_POSITION_RING;

	for (bank = 0; bank < G6TS_PEN_BANKS; bank++) {
		const u32 *gain = tuning->edge_gain[mode][bank];
		int low = frame->low[bank], high = frame->high[bank];

		ret = g6ts_pen_ccp_read_row(frame, bank, frame->secondary_rows[bank], &row);
		if (ret)
			return ret;
		ret = g6ts_pen_prepare_row(&row, low, high, gain, &position->secondary[bank]);
		if (ret)
			return ret;
	}
	for (bank = 0; bank < G6TS_PEN_BANKS; bank++) {
		const u32 *powers = position->secondary[bank].corrected;
		s8 first = position->primary[bank].first;

		if (!g6ts_pen_provisional_ring(powers, first, &position->ring_q32[bank])) {
			memset(position->ring_q32, 0, sizeof(position->ring_q32));
			position->state = G6TS_PEN_POSITION_FLAT_RING;
			return 0;
		}
	}
	position->ring_valid = true;
	return 0;
}

/*
 * The linear fit uses binary64 arithmetic. The largest exact intermediate
 * needs fewer than 73 bits in Q55. Q55 also represents the least significant
 * bit of the smallest nonzero step (1 / 6) after binary64 rounding.
 */
static __int128 g6ts_pen_round_baseline(__int128 value)
{
	unsigned __int128 magnitude;
	u64 significand, remainder, half;
	unsigned int shift;
	bool negative;
	u64 high;
	int bits;

	negative = value < 0;
	magnitude = negative ? -value : value;
	high = magnitude >> 64;
	bits = high ? fls64(high) + 64 : fls64(magnitude);
	if (bits <= 53)
		return value;
	shift = bits - 53;
	significand = magnitude >> shift;
	half = 1ULL << (shift - 1);
	remainder = (u64)magnitude & ((half << 1) - 1);
	significand += remainder > half || (remainder == half && (significand & 1));
	value = (__int128)significand << shift;
	return negative ? -value : value;
}

static __int128 g6ts_pen_baseline_step(int delta, unsigned int span)
{
	unsigned int magnitude = abs(delta);
	u32 remainder;
	u64 significand;
	int exponent, shift;
	__int128 step;

	if (!delta)
		return 0;
	exponent = fls(magnitude) - fls(span);
	if (exponent >= 0 ? magnitude < (span << exponent) :
			    (magnitude << -exponent) < span)
		exponent--;
	shift = 52 - exponent;
	significand = div_u64_rem((u64)magnitude << shift, span, &remainder);
	significand += 2 * remainder > span ||
		       (2 * remainder == span && (significand & 1));
	step = (__int128)significand << (G6TS_BASELINE_FRACTION_BITS - shift);
	return delta < 0 ? -step : step;
}

static s16 g6ts_pen_linear_residual(s16 sample, __int128 baseline)
{
	__int128 difference = g6ts_pen_round_baseline((__int128)sample * G6TS_BASELINE_ONE -
						      baseline);
	bool negative = difference < 0;
	int rounded;

	if (negative)
		difference = -difference;
	difference = g6ts_pen_round_baseline(difference + G6TS_BASELINE_ONE / 2);
	rounded = difference >> G6TS_BASELINE_FRACTION_BITS;
	return negative ? (s16)-rounded : (s16)rounded;
}

static void g6ts_pen_linear_baseline(struct g6ts_pen_dft_row *row,
				     struct g6ts_pen_position_row *power,
				     int first, int last)
{
	__int128 real = (__int128)row->real[first] * G6TS_BASELINE_ONE;
	__int128 imaginary = (__int128)row->imaginary[first] * G6TS_BASELINE_ONE;
	__int128 real_step = g6ts_pen_baseline_step(row->real[last] - row->real[first],
						   last - first);
	__int128 imaginary_step = g6ts_pen_baseline_step(row->imaginary[last] -
							row->imaginary[first], last - first);
	int index;

	for (index = 0; index < G6TS_PEN_ANTENNAS_PER_ROW; index++) {
		if (first < index && index < last) {
			real = g6ts_pen_round_baseline(real + real_step);
			imaginary = g6ts_pen_round_baseline(imaginary + imaginary_step);
			row->real[index] = g6ts_pen_linear_residual(row->real[index], real);
			row->imaginary[index] =
				g6ts_pen_linear_residual(row->imaginary[index], imaginary);
		} else {
			row->real[index] = 0;
			row->imaginary[index] = 0;
		}
		power->measured[index] = g6ts_pen_power(row->real[index], row->imaginary[index]);
		power->corrected[index] = power->measured[index];
	}
}

static void g6ts_pen_fixed_baseline(struct g6ts_pen_dft_row *row,
				    struct g6ts_pen_position_row *power,
				    int first, int last, int reference)
{
	s16 real = row->real[reference], imaginary = row->imaginary[reference];
	int index;

	for (index = 0; index < G6TS_PEN_ANTENNAS_PER_ROW; index++) {
		if (first < index && index < last) {
			row->real[index] -= real;
			row->imaginary[index] -= imaginary;
			power->measured[index] =
				g6ts_pen_power(row->real[index], row->imaginary[index]);
			power->corrected[index] = power->measured[index];
		} else if (index != first) {
			power->corrected[index] = 0;
			power->measured[index] = 0;
		}
	}
}

static void g6ts_pen_edge_baseline(struct g6ts_pen_dft_row *row,
				   struct g6ts_pen_position_row *power, int reference)
{
	s16 real = row->real[reference], imaginary = row->imaginary[reference];
	int index;

	for (index = 0; index < G6TS_PEN_ANTENNAS_PER_ROW; index++) {
		if (power->measured[index]) {
			row->real[index] -= real;
			row->imaginary[index] -= imaginary;
			power->measured[index] = g6ts_pen_power(row->real[index],
								row->imaginary[index]);
		}
		power->corrected[index] = power->measured[index];
	}
}

int g6ts_pen_subtract_baseline(struct g6ts_pen_dft_row *row,
			       struct g6ts_pen_position_row *power,
			       const struct g6ts_pen_position_baseline *baseline)
{
	int radius = baseline->secondary ? 4 : 3;
	int center = baseline->secondary ? 4 : baseline->center;
	int first = center - radius, last = center + radius;
	int antenna = row->peak + center - 4;
	int anchor = baseline->anchor, low = baseline->low, high = baseline->high;
	int distance = radius - 1;
	u8 below = anchor - distance, above = anchor + distance;
	bool near_low = low <= anchor && anchor <= low + 1;
	bool near_high = high - 1 <= anchor && anchor <= high;
	bool clipped = (low <= antenna && antenna < low + radius) ||
		       (high - radius < antenna && antenna <= high);
	int reference;

	if (low > high || center >= G6TS_PEN_ANTENNAS_PER_ROW)
		return -EINVAL;
	if (!clipped) {
		if (first < 0 || last >= G6TS_PEN_ANTENNAS_PER_ROW)
			return -EINVAL;
		g6ts_pen_linear_baseline(row, power, first, last);
	} else if (below == low || below == high || above == low || above == high) {
		if (first < 0 || last >= G6TS_PEN_ANTENNAS_PER_ROW)
			return -EINVAL;
		reference = below == low || below == high ? last : first;
		g6ts_pen_fixed_baseline(row, power, first, last, reference);
	} else if (near_low || near_high) {
		reference = near_low != baseline->flip_edges ? 7 : 1;
		g6ts_pen_edge_baseline(row, power, reference);
	}
	return 0;
}
