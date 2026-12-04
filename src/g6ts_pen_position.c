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
#define G6TS_POSITION_FRACTION_BITS	32
#define G6TS_POSITION_WEIGHT_BITS	52
#define G6TS_BASELINE_FRACTION_BITS	55
#define G6TS_BASELINE_ONE	BIT_ULL(G6TS_BASELINE_FRACTION_BITS)
#define G6TS_TIP_LOG_BITS	63
#define G6TS_TIP_LOG_ONE	BIT_ULL(G6TS_TIP_LOG_BITS)
#define G6TS_TIP_LN2_Q63	0x58b90bfbe8e7bcd6ULL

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
	shift = G6TS_POSITION_FRACTION_BITS - shift;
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
	u32 stronger = 0, upper = tuning->upper_threshold, lower = tuning->lower_threshold;
	unsigned int bank, mode;
	bool primary_valid = false;
	int ret;

	if (!frame->limits_present)
		return -ENODATA;
	if (lower > upper)
		return -EINVAL;
	if (frame->receiver_state != 1 && frame->receiver_state != 2) {
		upper >>= 2;
		lower >>= 2;
	}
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
	mode = stronger > upper ? 0 : stronger > lower ? 1 : 2;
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

static int g6ts_pen_u128_bits(unsigned __int128 magnitude)
{
	u64 high = magnitude >> 64;

	return high ? fls64(high) + 64 : fls64(magnitude);
}

static __int128 g6ts_pen_round_f64(__int128 value)
{
	unsigned __int128 magnitude;
	u64 significand, remainder, half;
	unsigned int bits, shift;
	bool negative;

	negative = value < 0;
	magnitude = negative ? -value : value;
	bits = g6ts_pen_u128_bits(magnitude);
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

/* Q55 preserves the smallest binary64 step (1 / 6) of the linear fit. */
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
	__int128 difference = g6ts_pen_round_f64((__int128)sample * G6TS_BASELINE_ONE -
						 baseline);
	bool negative = difference < 0;
	int rounded;

	if (negative)
		difference = -difference;
	difference = g6ts_pen_round_f64(difference + G6TS_BASELINE_ONE / 2);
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
			real = g6ts_pen_round_f64(real + real_step);
			imaginary = g6ts_pen_round_f64(imaginary + imaginary_step);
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

/* Round sqrt(power) to binary64 before expressing it as an unsigned Q52. */
static unsigned __int128 g6ts_pen_fit_amplitude(u32 power)
{
	unsigned __int128 amplitude;
	u64 scaled = (u64)power << 32;
	u64 root, remainder;
	unsigned int bit, fraction;

	if (!power)
		return 0;
	fraction = G6TS_POSITION_WEIGHT_BITS - (fls(power) - 1) / 2;
	root = int_sqrt64(scaled);
	remainder = scaled - root * root;
	for (bit = 16; bit < fraction && remainder; bit++) {
		u64 trial = (root << 2) | 1;

		remainder <<= 2;
		root <<= 1;
		if (remainder >= trial) {
			remainder -= trial;
			root++;
		}
	}
	root <<= fraction - bit;
	root += remainder > root;
	amplitude = root;
	return amplitude << (G6TS_POSITION_WEIGHT_BITS - fraction);
}

static __int128 g6ts_pen_fit_power(u32 power)
{
	unsigned __int128 amplitude = g6ts_pen_fit_amplitude(power);
	u64 significand;
	int shift;

	if (!power)
		return 0;

	/* Squaring the normalized significand keeps the product within 128 bits. */
	shift = g6ts_pen_u128_bits(amplitude) - 53;
	significand = amplitude >> shift;
	return g6ts_pen_round_f64((__int128)significand * significand) >>
	       (G6TS_POSITION_WEIGHT_BITS - 2 * shift);
}

static unsigned int g6ts_pen_ring_center(const u32 *powers)
{
	__int128 amplitude[G6TS_PEN_ANTENNAS_PER_ROW];
	__int128 score, best;
	unsigned int candidate, center = 1;

	for (candidate = 0; candidate < G6TS_PEN_ANTENNAS_PER_ROW; candidate++)
		amplitude[candidate] = g6ts_pen_fit_amplitude(powers[candidate]);
	score = g6ts_pen_round_f64(amplitude[0] + amplitude[1]);
	score = g6ts_pen_round_f64(score + amplitude[2]);
	best = score;
	for (candidate = 2; candidate < G6TS_PEN_ANTENNAS_PER_ROW - 1; candidate++) {
		score = g6ts_pen_round_f64(score + amplitude[candidate + 1]);
		score = g6ts_pen_round_f64(score - amplitude[candidate - 2]);
		if (score > best) {
			best = score;
			center = candidate;
		}
	}
	return center;
}

static bool g6ts_pen_fit_ratio(__int128 numerator, __int128 denominator, s64 *ratio)
{
	unsigned __int128 dividend, divisor;
	u64 quotient = 0;
	bool negative;
	int bit;

	if (!denominator)
		return false;
	negative = (numerator < 0) != (denominator < 0);
	dividend = (numerator < 0 ? -numerator : numerator);
	dividend <<= G6TS_POSITION_FRACTION_BITS;
	divisor = denominator < 0 ? -denominator : denominator;
	bit = g6ts_pen_u128_bits(dividend) - g6ts_pen_u128_bits(divisor);
	if (bit > 63)
		return false;
	for (; bit >= 0; bit--) {
		unsigned __int128 shifted = divisor << bit;

		if (dividend >= shifted) {
			dividend -= shifted;
			quotient |= BIT_ULL(bit);
		}
	}
	if (dividend * 2 > divisor || (dividend * 2 == divisor && (quotient & 1)))
		quotient++;
	if (quotient > S64_MAX)
		return false;
	*ratio = negative ? -(s64)quotient : (s64)quotient;
	return true;
}

static bool g6ts_pen_ring_centroid(const u32 *powers, unsigned int center,
				   unsigned int antenna, s64 *centroid)
{
	__int128 power[5], baseline, total = 0, moment = 0;
	s64 origin = (s64)antenna << G6TS_POSITION_FRACTION_BITS;
	s64 offset;
	int index;

	if (center < 2 || center >= G6TS_PEN_ANTENNAS_PER_ROW - 2)
		return false;
	for (index = 0; index < 5; index++)
		power[index] = g6ts_pen_fit_power(powers[center + index - 2]);
	baseline = power[0] < power[4] ? power[0] : power[4];
	for (index = 0; index < 5; index++) {
		__int128 weight = g6ts_pen_round_f64(power[index] - baseline);
		__int128 term = g6ts_pen_round_f64((index - 2) * weight);

		moment = g6ts_pen_round_f64(moment + term);
		total = g6ts_pen_round_f64(total + weight);
	}
	if (!g6ts_pen_fit_ratio(moment, total, &offset) || offset > S64_MAX - origin)
		return false;
	if (origin + offset == -(s64)BIT_ULL(G6TS_POSITION_FRACTION_BITS))
		return false;
	*centroid = origin + offset;
	return true;
}

void g6ts_pen_fit_ring(const struct g6ts_pen_position_row *initial,
		       const struct g6ts_pen_position_row *conditioned,
		       u8 low, u8 high, bool allow_edge, struct g6ts_pen_ring_fit *fit)
{
	const u32 *search = conditioned ? conditioned->corrected : initial->corrected;
	const u32 *powers = initial->corrected;
	int center = g6ts_pen_ring_center(search);
	int antenna = initial->peak + center - 4;

	fit->center = center;
	fit->antenna = antenna;
	fit->centroid_q32 = 0;
	fit->valid = false;
	fit->measured = false;
	if (low + 2 > antenna || antenna > high - 2) {
		if (!allow_edge)
			return;
		fit->measured = true;
		powers = initial->measured;
		antenna = (u8)antenna;
	}
	fit->valid = g6ts_pen_ring_centroid(powers, center, antenna, &fit->centroid_q32);
}

static u64 g6ts_pen_tip_log_fraction(u32 power, unsigned int exponent)
{
	u64 mantissa = (u64)power << (G6TS_TIP_LOG_BITS - exponent);
	u64 fraction = 0;
	int bit;

	/* Each squaring exposes the next digit of log2(mantissa). */
	for (bit = G6TS_TIP_LOG_BITS - 1; bit >= 0 && mantissa != G6TS_TIP_LOG_ONE; bit--) {
		unsigned __int128 product = mantissa;

		product *= mantissa;
		mantissa = product >> G6TS_TIP_LOG_BITS;
		if (product >> 127) {
			mantissa = product >> (G6TS_TIP_LOG_BITS + 1);
			fraction |= BIT_ULL(bit);
		}
	}
	return fraction;
}

static u64 g6ts_pen_tip_mul_q63(u64 left, u64 right)
{
	unsigned __int128 product = left;

	return (product * right) >> G6TS_TIP_LOG_BITS;
}

static u64 g6ts_pen_tip_exp_fraction(u64 fraction)
{
	u64 x = g6ts_pen_tip_mul_q63(fraction, G6TS_TIP_LN2_Q63);
	u64 term = G6TS_TIP_LOG_ONE, sum = term;
	unsigned int order;

	/* exp(x), where 0 <= x < ln(2). The Q63 terms vanish before order 24. */
	for (order = 1; term; order++) {
		term = div_u64(g6ts_pen_tip_mul_q63(term, x), order);
		sum += term;
	}
	return sum;
}

static __int128 g6ts_pen_tip_weight(u32 power, u32 exponent_bits)
{
	unsigned __int128 logarithm, scaled;
	unsigned int weight_exp, power_exp;
	u32 mantissa;

	if (!power)
		return 0;
	if (exponent_bits == 0x40000000)	/* p = 2 */
		return (__int128)power << G6TS_POSITION_WEIGHT_BITS;
	if (exponent_bits == 0x3f800000)	/* p = 1 */
		return g6ts_pen_fit_amplitude(power);

	power_exp = fls(power) - 1;
	logarithm = power_exp;
	logarithm = (logarithm << G6TS_TIP_LOG_BITS) | g6ts_pen_tip_log_fraction(power, power_exp);
	mantissa = (exponent_bits & G6TS_F32_FRACTION_MASK) | BIT(23);
	/* The fitted weight is power^(p / 2). */
	logarithm = (logarithm * mantissa) >> (151 - (exponent_bits >> 23));
	weight_exp = logarithm >> G6TS_TIP_LOG_BITS;
	scaled = g6ts_pen_tip_exp_fraction((u64)logarithm & (G6TS_TIP_LOG_ONE - 1));
	scaled = g6ts_pen_round_f64(scaled);
	return (scaled << weight_exp) >> (G6TS_TIP_LOG_BITS - G6TS_POSITION_WEIGHT_BITS);
}

static bool g6ts_pen_fit_three(const u32 *powers, int peak, int center,
			       u32 exponent_bits, s64 *centroid)
{
	s64 origin = (s64)peak * (s64)BIT_ULL(G6TS_POSITION_FRACTION_BITS);
	__int128 left, middle, right, baseline, total;
	s64 offset;

	/* The installed OLED uses normal binary32 exponents in this range. */
	if (center < 1 || center >= G6TS_PEN_ANTENNAS_PER_ROW - 1 ||
	    origin < 0 || exponent_bits < 0x3f000000 || exponent_bits > 0x40000000)
		return false;
	left = g6ts_pen_tip_weight(powers[center - 1], exponent_bits);
	middle = g6ts_pen_tip_weight(powers[center], exponent_bits);
	right = g6ts_pen_tip_weight(powers[center + 1], exponent_bits);
	baseline = left < middle ? left : middle;
	if (right < baseline)
		baseline = right;
	left = g6ts_pen_round_f64(left - baseline);
	middle = g6ts_pen_round_f64(middle - baseline);
	right = g6ts_pen_round_f64(right - baseline);
	total = g6ts_pen_round_f64(g6ts_pen_round_f64(left + middle) + right);
	if (!g6ts_pen_fit_ratio(right - left, total, &offset) || origin + offset < 0)
		return false;
	*centroid = origin + offset;
	return true;
}

bool g6ts_pen_fit_tip(const struct g6ts_pen_position_row *conditioned,
		      u8 center, u32 exponent_bits, s64 *centroid)
{
	return g6ts_pen_fit_three(conditioned->measured, conditioned->peak,
				  center, exponent_bits, centroid);
}

bool g6ts_pen_refit_ring(const struct g6ts_pen_position_row *initial,
			 const struct g6ts_pen_ring_fit *fit, u8 low, u8 high, s64 *centroid)
{
	int center = fit->center, antenna = (u8)fit->antenna;

	if (center < 2 || center > 6)
		return false;
	if (antenna == low) {
		center++;
		antenna++;
	} else if (antenna == high) {
		center--;
		antenna--;
	} else if (antenna != low + 1 && antenna != high - 1) {
		return g6ts_pen_ring_centroid(initial->corrected, center, antenna, centroid);
	}
	return g6ts_pen_fit_three(initial->corrected, antenna, center, 0x40000000, centroid);
}

bool g6ts_pen_scale_position(s64 centroid, u32 scale_bits, u32 *logical)
{
	unsigned __int128 scaled, half = 1;
	unsigned int exponent, shift;
	u32 mantissa;

	exponent = scale_bits >> 23;
	if (centroid < 0 || !exponent || scale_bits > G6TS_F32_MAX_GAIN)
		return false;
	shift = G6TS_POSITION_FRACTION_BITS + 150 - exponent;
	if (shift >= 89) {
		*logical = 0;
		return true;
	}
	mantissa = (scale_bits & G6TS_F32_FRACTION_MASK) | BIT(23);
	scaled = centroid;
	scaled *= mantissa;
	scaled = g6ts_pen_round_f64(scaled + (half << (shift - 1))) >> shift;
	if (scaled > U32_MAX)
		return false;
	*logical = scaled;
	return true;
}

bool g6ts_pen_scale_position_signed(s64 centroid, u32 scale_bits, s32 *logical)
{
	__int128 scaled, half = 1;
	unsigned int exponent, shift;
	u32 mantissa;

	exponent = scale_bits >> 23;
	if (!exponent || scale_bits > G6TS_F32_MAX_GAIN)
		return false;
	shift = G6TS_POSITION_FRACTION_BITS + 150 - exponent;
	if (shift >= 89) {
		*logical = 0;
		return true;
	}
	mantissa = (scale_bits & G6TS_F32_FRACTION_MASK) | BIT(23);
	scaled = (__int128)centroid * mantissa;
	scaled = g6ts_pen_round_f64(scaled + (half << (shift - 1)));
	/* ARM64 fcvtzs truncates toward zero. */
	if (scaled < 0)
		scaled = -((-scaled) >> shift);
	else
		scaled >>= shift;
	if (scaled < S32_MIN || scaled > S32_MAX)
		return false;
	*logical = scaled;
	return true;
}

static u32 g6ts_pen_u32_to_f32(u32 value)
{
	unsigned int bits, shift;
	u64 mantissa;

	if (!value)
		return 0;
	bits = fls(value);
	if (bits > G6TS_F32_MANTISSA_BITS) {
		shift = bits - G6TS_F32_MANTISSA_BITS;
		mantissa = g6ts_pen_round_shift(value, shift);
		if (mantissa == BIT_ULL(G6TS_F32_MANTISSA_BITS)) {
			mantissa >>= 1;
			bits++;
		}
	} else {
		mantissa = (u64)value << (G6TS_F32_MANTISSA_BITS - bits);
	}
	return ((bits + 126U) << 23) | ((u32)mantissa & G6TS_F32_FRACTION_MASK);
}

static s64 g6ts_pen_f32_to_q32(u32 bits)
{
	bool negative = !!(bits >> 31);
	unsigned int exponent = (bits >> 23) & 0xff;
	u64 mantissa = (bits & G6TS_F32_FRACTION_MASK) | BIT(23);
	int shift;
	u64 mag;

	if (!exponent || exponent == 0xff)
		return 0;
	shift = (int)exponent - (150 - G6TS_POSITION_FRACTION_BITS);
	if (shift <= -24 || shift >= 39)
		return 0;
	mag = shift < 0 ? mantissa >> -shift : mantissa << shift;
	return negative ? -(s64)mag : (s64)mag;
}

static u64 g6ts_pen_sqrt_q32(u64 ratio_q32)
{
	unsigned __int128 target = (unsigned __int128)ratio_q32 << G6TS_POSITION_FRACTION_BITS;
	u64 low = 0, high = ratio_q32 < (1ULL << 48) ? ratio_q32 : (1ULL << 48);

	if (high < BIT_ULL(G6TS_POSITION_FRACTION_BITS))
		high = BIT_ULL(G6TS_POSITION_FRACTION_BITS);
	while (low < high) {
		u64 mid = low + ((high - low + 1) >> 1);

		if ((unsigned __int128)mid * mid <= target)
			low = mid;
		else
			high = mid - 1;
	}
	/* Round to nearest Q32 integer. */
	if (target - (unsigned __int128)low * low > (unsigned __int128)low)
		low++;
	return low;
}

bool g6ts_pen_fit_edge(const struct g6ts_pen_position_row rows[G6TS_PEN_BANKS],
		       unsigned int bank, u8 low, u8 high, bool role_zero,
		       const struct g6ts_pen_edge_fit_tuning *tuning, s64 *centroid)
{
	const s64 clamp_q32 = (s64)0x99999aULL << 8; /* (double)0.6f in Q32 */
	unsigned int other = bank ^ 1, adj;
	bool is_high;
	u32 slope_bits, intercept_bits, sum_u32;
	__int128 amp_c, amp_adj, amp_sum;
	s64 ratio_q32, offset_q32;

	if (bank >= G6TS_PEN_BANKS || rows[bank].peak < 0)
		return false;
	if (rows[bank].peak == high) {
		is_high = true;
		adj = 3;
	} else if (rows[bank].peak == low) {
		is_high = false;
		adj = 5;
	} else {
		return false;
	}

	amp_c = g6ts_pen_fit_amplitude(rows[bank].corrected[4]);
	amp_adj = g6ts_pen_fit_amplitude(rows[bank].corrected[adj]);
	slope_bits = tuning->coeffs[bank][is_high][0];
	intercept_bits = tuning->coeffs[bank][is_high][1];

	/* Minimum summed amplitude check across both banks (0x29ac0..0x29b40). */
	amp_sum = g6ts_pen_fit_amplitude(rows[other].corrected[4]);
	amp_sum = g6ts_pen_round_f64(amp_sum + g6ts_pen_fit_amplitude(rows[other].corrected[3]));
	amp_sum = g6ts_pen_round_f64(amp_sum + g6ts_pen_fit_amplitude(rows[other].corrected[5]));
	amp_sum = g6ts_pen_round_f64(amp_sum + amp_c);
	amp_sum = g6ts_pen_round_f64(amp_sum + amp_adj);
	sum_u32 = (u32)(amp_sum >> G6TS_POSITION_WEIGHT_BITS);
	if (role_zero)
		sum_u32 <<= 2;
	if (g6ts_pen_u32_to_f32(sum_u32) < tuning->min_amplitude[bank])
		return false;

	if (!amp_adj) {
		if (!amp_c)
			return false;
		offset_q32 = (slope_bits >> 31) ? -clamp_q32 : clamp_q32;
	} else {
		s64 slope_q32 = g6ts_pen_f32_to_q32(slope_bits);
		s64 intercept_q32 = g6ts_pen_f32_to_q32(intercept_bits);
		u64 root_q32;

		if (!g6ts_pen_fit_ratio(amp_c, amp_adj, &ratio_q32) || ratio_q32 < 0)
			return false;
		root_q32 = g6ts_pen_sqrt_q32(ratio_q32);
		offset_q32 = (((__int128)root_q32 * slope_q32) >> G6TS_POSITION_FRACTION_BITS) +
			     intercept_q32;
		if (offset_q32 > clamp_q32)
			offset_q32 = clamp_q32;
		else if (offset_q32 < -clamp_q32)
			offset_q32 = -clamp_q32;
	}

	*centroid = ((s64)(u8)rows[bank].peak << G6TS_POSITION_FRACTION_BITS) +
		    (is_high ? -offset_q32 : offset_q32);
	return true;
}
