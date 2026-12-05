// SPDX-License-Identifier: GPL-2.0
#include <linux/bitops.h>
#include <linux/errno.h>
#include <linux/limits.h>
#include <linux/math.h>
#include <linux/string.h>
#include <linux/unaligned.h>

#include "g6ts_pen_controls.h"
#include "g6ts_pen_pressure.h"

#define G6TS_PRESSURE_FRAC_BITS	23
#define G6TS_PRESSURE_MAX_INDEX	256
#define G6TS_PRESSURE_BANK_MASK	0x7f
#define G6TS_PRESSURE_SYMBOL_MASK	0x3f
#define G6TS_FSK_CARRIER_ROWS	16
#define G6TS_FSK_MODE		3
#define G6TS_PRESSURE_SINGLE_STRENGTH	48879

struct g6ts_pressure_segment {
	u8 start;
	s16 coefficient[3];
	u16 offset;
};

/* Each boundary lists the lower-bin peak first, then the upper-bin peak. */
static const struct g6ts_pressure_segment pressure_segments[] = {
	{ 0, { -68,   680,     0 }, 18247 },
	{ 0, { 8675,  9891,    0 },  9399 },
	{ 0, { -113,  363,  1004 }, 18823 },
	{ 0, { 5822,  4030, 5526 }, 14832 },
	{ 1, { -100,  319,   993 }, 19934 },
	{ 1, { 12505, 10806, 12282 }, 9147 },
	{ 3, { 268,   902,     0 }, 21059 },
	{ 3, { 12652, 13845,   0 },  8645 },
	{ 3, { 0,     197,   873 }, 22203 },
	{ 3, { 0,    -525,   629 }, 22917 },
};

/* Binary32 rounding on a signed fixed-point intermediate. */
static s64 g6ts_pressure_round(s64 value)
{
	u64 magnitude = value < 0 ? -value : value;
	u64 whole, half, remainder;
	int shift = fls64(magnitude) - 24;

	if (shift <= 0)
		return value;
	whole = magnitude >> shift;
	half = BIT_ULL(shift - 1);
	remainder = magnitude & ((half << 1) - 1);
	whole += remainder > half || (remainder == half && (whole & 1));
	magnitude = whole << shift;
	return value < 0 ? -(s64)magnitude : (s64)magnitude;
}

static u32 g6ts_pressure_round_root(u64 radicand)
{
	u64 root = int_sqrt64(radicand >> 2);
	u64 midpoint = 2 * root + 1;

	return root + (radicand >= midpoint * midpoint);
}

/* A square root of a positive binary32 integer, returned on the Q23 grid. */
static s64 g6ts_pressure_sqrt(u64 value)
{
	unsigned int exponent;
	int shift;
	u64 radicand;

	if (!value)
		return 0;
	exponent = (fls64(value) - 1 - G6TS_PRESSURE_FRAC_BITS) / 2;
	shift = G6TS_PRESSURE_FRAC_BITS + 2 - 2 * exponent;
	radicand = shift >= 0 ? value << shift : value >> -shift;
	return (s64)g6ts_pressure_round_root(radicand) << exponent;
}

/* Divide positive binary32 values on the same grid, rounding to 24 bits. */
static u32 g6ts_pressure_divide(u64 numerator, u64 denominator, int *exponent)
{
	u32 ratio = BIT(23);
	u64 remainder;
	int bit;

	*exponent = fls64(numerator) - fls64(denominator);
	if (*exponent < 0)
		numerator <<= -*exponent;
	else
		denominator <<= *exponent;
	if (numerator < denominator) {
		(*exponent)--;
		numerator <<= 1;
	}
	remainder = numerator - denominator;
	for (bit = 22; bit >= 0; bit--) {
		remainder <<= 1;
		if (remainder >= denominator) {
			remainder -= denominator;
			ratio |= BIT(bit);
		}
	}
	return ratio + (2 * remainder > denominator ||
			(2 * remainder == denominator && (ratio & 1)));
}

static u16 g6ts_pressure_frequency_index(u64 magnitude, u64 frequency)
{
	int exponent, shift;
	s64 index;
	u32 ratio = g6ts_pressure_divide(magnitude, frequency, &exponent);
	u64 half;

	shift = 23 - exponent;
	index = g6ts_pressure_round((s64)ratio * 22054884 - ((s64)945 << shift));
	half = BIT_ULL(shift - 1);
	index = (index + (s64)half) >> shift;
	if (index < 1)
		return 1;
	return index > G6TS_PRESSURE_MAX_INDEX ? G6TS_PRESSURE_MAX_INDEX : index;
}

static u16 g6ts_pressure_interpolate(const u32 *powers, int peak, int adjacent)
{
	bool squared_norm = peak < adjacent;
	int boundary = squared_norm ? peak : adjacent;
	const struct g6ts_pressure_segment *segment;
	s64 numerator = 0, norm = 0, frequency;
	int bin;

	segment = &pressure_segments[2 * boundary + !squared_norm];
	for (bin = 0; bin < 3; bin++) {
		int coefficient = segment->coefficient[bin];
		s64 power, magnitude;

		if (!coefficient)
			continue;
		power = g6ts_pressure_round((s64)powers[segment->start + bin] <<
					    G6TS_PRESSURE_FRAC_BITS);
		magnitude = g6ts_pressure_sqrt(power);
		numerator = g6ts_pressure_round(numerator + coefficient * magnitude);
		norm = g6ts_pressure_round(norm + (squared_norm ? power : magnitude));
	}
	if (!norm)
		return 1;
	if (squared_norm)
		norm = g6ts_pressure_sqrt(norm);
	frequency = g6ts_pressure_round(segment->offset * norm + numerator);
	if (!frequency)
		return G6TS_PRESSURE_MAX_INDEX;
	return g6ts_pressure_frequency_index(norm, frequency);
}

static void g6ts_pressure_bin_pair(const u32 *powers, u32 enabled, int *peak, int *adjacent)
{
	int bin;

	for (bin = 0; bin < G6TS_PEN_PRESSURE_BINS; bin++) {
		if (!(enabled & BIT(bin)))
			continue;
		if (*peak < 0 || powers[bin] > powers[*peak])
			*peak = bin;
	}
	if (*peak < 0)
		return;
	for (bin = 0; bin < G6TS_PEN_PRESSURE_BINS; bin++) {
		if (!(enabled & BIT(bin)) || abs(bin - *peak) != 1)
			continue;
		if (*adjacent < 0 || powers[bin] > powers[*adjacent])
			*adjacent = bin;
	}
}

int g6ts_pen_estimate_pressure(const struct g6ts_pen_ccp_frame *frame,
			       u16 previous[G6TS_PEN_BANKS], bool digital_only,
			       struct g6ts_pen_pressure *pressure)
{
	unsigned int bank, bin;
	struct g6ts_pen_dft_row row;

	memset(pressure, 0, sizeof(*pressure));
	pressure->refinement_bin = -1;
	if (frame->window_type != G6TS_PEN_PRESSURE_WINDOW ||
	    frame->bins < G6TS_PEN_PRESSURE_BINS || !frame->banks[0] || !frame->banks[1])
		return -EINVAL;

	for (bank = 0; bank < G6TS_PEN_BANKS; bank++) {
		struct g6ts_pen_pressure_bank *estimate = &pressure->banks[bank];
		u32 mask = frame->frequency_mask[bank];
		u32 powers[G6TS_PEN_PRESSURE_BINS];
		int peak = -1, adjacent = -1;

		if (!(mask & G6TS_PRESSURE_BANK_MASK))
			continue;
		estimate->present = true;
		for (bin = 0; bin < G6TS_PEN_PRESSURE_BINS; bin++) {
			g6ts_pen_ccp_read_row(frame, bank, bin, &row);
			powers[bin] = row.power;
		}
		g6ts_pressure_bin_pair(powers, mask, &peak, &adjacent);
		if (adjacent < 0 || !powers[peak] || !powers[adjacent]) {
			estimate->index = previous[bank];
		} else {
			estimate->index = g6ts_pressure_interpolate(powers, peak, adjacent);
			estimate->peak = peak;
			previous[bank] = estimate->index;
		}
	}

	if (digital_only) {
		if (pressure->banks[0].present && pressure->banks[1].present)
			pressure->refinement_bin = G6TS_PEN_PRESSURE_BINS;
	} else if (!pressure->banks[1].present) {
		pressure->index = pressure->banks[0].index;
	} else if (!pressure->banks[0].present) {
		pressure->index = pressure->banks[1].index;
	} else {
		int difference = abs(pressure->banks[0].peak - pressure->banks[1].peak);

		if (difference <= 1)
			pressure->index = pressure->banks[0].index;
		if (!difference && pressure->index)
			pressure->refinement_bin = pressure->banks[0].peak;
	}
	return 0;
}

u16 g6ts_pen_refine_pressure(u16 coarse, u8 word, u8 confidence,
			     bool digital_only, bool window_present)
{
	int low = word & 3, fine = 0;
	int first, second, candidate, bit;

	if (digital_only) {
		if (!window_present)
			return 0;
		if ((confidence & G6TS_PRESSURE_SYMBOL_MASK) != G6TS_PRESSURE_SYMBOL_MASK)
			return G6TS_PEN_PRESSURE_INVALID;
		return (word & G6TS_PRESSURE_SYMBOL_MASK) << 4;
	}
	if (coarse > G6TS_PRESSURE_MAX_INDEX)
		return G6TS_PEN_PRESSURE_INVALID;
	if (!(confidence & 0x38))
		return (coarse << 2) | low;

	for (bit = 5; bit >= 2; bit--) {
		if (!(confidence & BIT(bit))) {
			fine |= BIT(bit - 2);
			break;
		}
		fine |= (word & BIT(bit)) >> 2;
	}
	if (coarse == G6TS_PRESSURE_MAX_INDEX) {
		if (fine == 15 && low == 3)
			return 1024;
		coarse--;
	}
	first = (coarse & 0xe0) + fine;
	second = ((coarse & 0xe0) ^ 0x10) + fine;
	candidate = abs(second - coarse) < abs(first - coarse) ? second : first;
	if (candidate - coarse > 7)
		candidate = candidate >= 16 ? candidate - 16 : coarse;
	else if (candidate - coarse < -7)
		candidate += 16;
	return (candidate << 2) | low;
}

u16 g6ts_pen_scale_pressure(u16 raw)
{
	if (raw == G6TS_PEN_PRESSURE_INVALID)
		return raw;
	return raw <= 1024 ? raw * 4 : 4096;
}

struct g6ts_fsk_reference {
	u32 divisor[2];
	u32 floor[2];
	u32 score;
	s8 antenna;
	u8 bank;
	u8 carrier;
};

static u32 g6ts_fsk_power_at(const struct g6ts_pen_dft_row *row, unsigned int offset)
{
	int real = row->real[offset], imaginary = row->imaginary[offset];

	return (u32)(real * real) + (u32)(imaginary * imaginary);
}

static u32 g6ts_fsk_score(u32 power, u32 divisor)
{
	int exponent;
	u32 significand;

	significand = g6ts_pressure_divide(g6ts_pressure_round(power),
					   g6ts_pressure_round(divisor + 1), &exponent);
	/* A positive normalized binary32 encoding sorts in numeric order. */
	return ((exponent + 126) << 23) + significand;
}

static u16 g6ts_fsk_threshold(const struct g6ts_pen_ccp_frame *frame,
			      unsigned int bank, unsigned int carrier, bool alt)
{
	return get_unaligned_le16(frame->reference_threshold +
				  (alt ? 8 : 0) + (2 * bank + carrier) * 2);
}

static int g6ts_fsk_select_reference(const struct g6ts_pen_ccp_frame *frame,
				     const u8 carriers[2], u8 gain,
				     bool alt_thresholds, int skip_bank,
				     bool check_ratio,
				     struct g6ts_fsk_reference *best)
{
	struct g6ts_pen_dft_row row;
	unsigned int bank, carrier;
	u32 minimum = ~0U, maximum = 0;

	for (bank = 0; bank < G6TS_PEN_BANKS; bank++) {
		struct g6ts_fsk_reference candidate = { .bank = bank };
		s8 first_peak = 0;

		if ((int)bank == skip_bank)
			continue;

		for (carrier = 0; carrier < 2; carrier++) {
			unsigned int bin = carriers[carrier];
			unsigned int index = bank * G6TS_FSK_CARRIER_ROWS + bin;
			u16 threshold = g6ts_fsk_threshold(frame, bank, carrier,
							   alt_thresholds);
			u32 amplitude, power, center, score;

			if (!threshold || threshold == 0xffff)
				return -ENODATA;
			g6ts_pen_ccp_read_row(frame, bank, bin, &row);
			if (carrier && row.peak != first_peak)
				return -ENODATA;
			first_peak = row.peak;
			center = g6ts_fsk_power_at(&row, 4);
			if (center < minimum)
				minimum = center;
			if (center > maximum)
				maximum = center;

			candidate.floor[carrier] = 2U * gain * threshold;
			amplitude = get_unaligned_le16(frame->reference_amplitude + index * 2);
			candidate.divisor[carrier] = (2U * amplitude * amplitude) / 9;
			power = get_unaligned_le32(frame->reference_power + index * 4);
			if (power <= candidate.floor[carrier])
				continue;
			score = g6ts_fsk_score(power, candidate.divisor[carrier]);
			if (score <= candidate.score)
				continue;
			candidate.score = score;
			candidate.antenna = row.peak;
			candidate.carrier = carrier;
		}
		if (candidate.score > best->score)
			*best = candidate;
	}
	if ((check_ratio && 4ULL * minimum < maximum) || !best->score)
		return -ENODATA;
	return 0;
}

static s32 g6ts_fsk_symbol(const struct g6ts_pen_ccp_frame *frame,
			   const struct g6ts_fsk_reference *reference,
			   const u8 carriers[2], u8 scale)
{
	struct g6ts_pen_dft_row zero, one;
	bool have_zero = carriers[0] != G6TS_PEN_CARRIER_ABSENT;
	bool have_one = carriers[1] != G6TS_PEN_CARRIER_ABSENT;
	const struct g6ts_pen_dft_row *origin;
	u32 zero_power, one_power;
	u8 offset;

	if (!have_zero && !have_one)
		return 0;
	if (have_zero)
		g6ts_pen_ccp_read_row(frame, reference->bank, carriers[0], &zero);
	if (have_one)
		g6ts_pen_ccp_read_row(frame, reference->bank, carriers[1], &one);
	origin = have_one && (!have_zero || reference->carrier) ? &one : &zero;
	offset = reference->antenna - origin->first;
	if (offset >= G6TS_PEN_ANTENNAS_PER_ROW)
		return 0;
	if (!have_zero || !have_one) {
		u32 threshold = scale * reference->divisor[have_one];
		bool strong = g6ts_fsk_power_at(origin, offset) > threshold;

		return strong == have_one ? G6TS_PRESSURE_SINGLE_STRENGTH :
					    -G6TS_PRESSURE_SINGLE_STRENGTH;
	}
	zero_power = g6ts_fsk_power_at(&zero, offset);
	one_power = g6ts_fsk_power_at(&one, offset);
	if (zero_power < reference->floor[0] && one_power < reference->floor[1])
		return 0;
	if (!reference->divisor[0] || !reference->divisor[1])
		return 0;
	return (s32)(one_power / reference->divisor[1] - zero_power / reference->divisor[0]);
}

struct g6ts_fsk_corr_tuning {
	u8 gain;
	u8 single_carrier_scale;
	u8 quiet_amplitude_scale;
	u8 coherent_sum_gain;
	u8 normalised_score_scale;
	u8 correlation_power_gain;
	u8 coherent_radius;
	u8 coherent_radius_alt;
};

struct g6ts_fsk_corr_reference {
	s8 antenna;
	u8 bank;		/* Wire bank index (0 or 1). */
	u8 carrier;		/* Winning reference tone (0 or 1). */
	u8 kind;		/* 0 = coherent, 1 = normalised, 2 = FSK fallback. */
};

static bool g6ts_fsk_corr_enabled(const struct g6ts_fsk_corr_tuning *ct)
{
	return ct->coherent_sum_gain || ct->normalised_score_scale ||
	       ct->correlation_power_gain;
}

static u8 g6ts_fsk_override_mode3(const struct g6ts_pen_ccp_frame *frame,
				  const u8 carriers[2], bool alt_thresholds,
				  const struct g6ts_fsk_corr_tuning *ct)
{
	bool quiet[G6TS_PEN_BANKS] = {};
	bool clean[G6TS_PEN_BANKS] = {};
	struct g6ts_pen_dft_row row;
	u32 p[G6TS_PEN_BANKS][2];
	u32 floor[G6TS_PEN_BANKS][2];
	unsigned int bank, c;

	for (bank = 0; bank < G6TS_PEN_BANKS; bank++) {
		u16 thresh[2];

		for (c = 0; c < 2; c++) {
			thresh[c] = g6ts_fsk_threshold(frame, bank, c, alt_thresholds);
			if (!thresh[c] || thresh[c] == 0xffff)
				return G6TS_FSK_MODE;
			floor[bank][c] = 2U * ct->gain * thresh[c];
			g6ts_pen_ccp_read_row(frame, bank, carriers[c], &row);
			p[bank][c] = g6ts_fsk_power_at(&row, 4);
		}
		if (ct->quiet_amplitude_scale) {
			u32 s = ct->quiet_amplitude_scale;
			u32 lim0 = int_sqrt64((u64)s * s * thresh[0]);
			u32 lim1 = int_sqrt64((u64)s * s * thresh[1]);
			u16 amp0 = get_unaligned_le16(frame->reference_amplitude +
						      (bank * G6TS_FSK_CARRIER_ROWS +
						       carriers[0]) * 2);
			u16 amp1 = get_unaligned_le16(frame->reference_amplitude +
						      (bank * G6TS_FSK_CARRIER_ROWS +
						       carriers[1]) * 2);

			quiet[bank] = amp0 < lim0 && amp1 < lim1;
		}
	}

	if (quiet[0] && quiet[1])
		return 2;
	if (quiet[0])
		return 0;
	if (quiet[1])
		return 1;

	/*
	 * Clean single-tone dominance check at the center antenna (offset 4).
	 * On bank 1 tone 0, compare against bank 0 tone 1 to mirror Windows.
	 */
	clean[0] = (p[0][0] > floor[0][0] && p[0][1] < (p[0][0] >> 2)) ||
		   (p[0][1] > floor[0][1] && p[0][0] < (p[0][1] >> 2));
	clean[1] = (p[1][0] > floor[1][0] && p[0][1] < (p[1][0] >> 2)) ||
		   (p[1][1] > floor[1][1] && p[1][0] < (p[1][1] >> 2));

	if (clean[0] && clean[1])
		return 2;
	if (clean[0])
		return 0;
	if (clean[1])
		return 1;
	return G6TS_FSK_MODE;
}

static s32 g6ts_fsk_norm_div(s32 diff, u32 opp_power, u32 opp_scaled_thresh)
{
	u64 diff_mag;
	u32 ratio_sig, quot_sig;
	int ratio_exp, quot_exp, total_exp, shift;
	u64 val;

	if (!opp_scaled_thresh)
		return 0;
	if (!opp_power) {
		if (!diff)
			return 0;
		return diff > 0 ? S32_MAX : S32_MIN;
	}
	if (!diff)
		return 0;

	/* Exact binary32 ratio = f32(opp_power) / f32(opp_scaled_thresh). */
	ratio_sig = g6ts_pressure_divide(g6ts_pressure_round(opp_power),
					 g6ts_pressure_round(opp_scaled_thresh),
					 &ratio_exp);
	if (ratio_sig == BIT(24)) {
		ratio_sig >>= 1;
		ratio_exp++;
	}

	/* Exact binary32 quotient = f32(|diff|) / ratio. */
	diff_mag = diff < 0 ? (u64)(-(s64)diff) : (u64)diff;
	quot_sig = g6ts_pressure_divide(g6ts_pressure_round(diff_mag),
					ratio_sig, &quot_exp);
	if (quot_sig == BIT(24)) {
		quot_sig >>= 1;
		quot_exp++;
	}
	/* ratio = ratio_sig * 2^(ratio_exp - 23), quot_sig = round(diff_mag / ratio_sig) * 2^(23 - quot_exp) */
	total_exp = quot_exp - (ratio_exp - 23);
	shift = total_exp - 23;
	if (shift >= 31)
		return diff > 0 ? S32_MAX : S32_MIN;
	if (shift < -24)
		return 0;
	val = shift >= 0 ? ((u64)quot_sig << shift) : ((u64)quot_sig >> -shift);
	if (diff < 0)
		return val >= (u64)S32_MAX + 1 ? S32_MIN : -(s32)val;
	return val >= (u64)S32_MAX ? S32_MAX : (s32)val;
}

static bool g6ts_fsk_select_corr_reference(const struct g6ts_pen_ccp_frame *frame,
					   const u8 carriers[2], u8 mode,
					   bool alt_thresholds,
					   const struct g6ts_fsk_corr_tuning *ct,
					   struct g6ts_fsk_corr_reference *out)
{
	/*
	 * Mode 0 evaluates bank 0; mode 1 evaluates bank 1; mode 2 starts at
	 * bank 0 and retries bank 1 if the opposing tone exceeds the
	 * normalised threshold.
	 */
	unsigned int bank = mode == 1 ? 1 : 0;
	bool saved = false;
	struct g6ts_fsk_corr_reference first_cand = {};

	if (carriers[0] == G6TS_PEN_CARRIER_ABSENT ||
	    carriers[1] == G6TS_PEN_CARRIER_ABSENT)
		return false;

	for (; bank < G6TS_PEN_BANKS; bank++) {
		struct g6ts_pen_dft_row rows[2];
		u32 powers[2][G6TS_PEN_ANTENNAS_PER_ROW];
		u16 thresh[2];
		u32 best_sum_sq[2] = { 0, 0 };
		u32 best_pow[2] = { 0, 0 };
		u8 best_cnt[2] = { 1, 1 };
		u8 best_ant[2] = { 0, 0 };
		bool any_sample = false;
		u8 low = frame->low[bank];
		u8 high = frame->high[bank];
		unsigned int c, center, j, win_tone, opp_tone;
		s8 off;
		u32 opp_pow;

		for (c = 0; c < 2; c++) {
			thresh[c] = g6ts_fsk_threshold(frame, bank, c, alt_thresholds);
			if (!thresh[c] || thresh[c] == 0xffff)
				return false;
			g6ts_pen_ccp_read_row(frame, bank, carriers[c], &rows[c]);
			for (j = 0; j < G6TS_PEN_ANTENNAS_PER_ROW; j++)
				powers[c][j] = g6ts_fsk_power_at(&rows[c], j);
		}

		for (c = 0; c < 2; c++) {
			s8 first_ant = rows[c].first;

			for (center = 0; center < G6TS_PEN_ANTENNAS_PER_ROW; center++) {
				u8 ant = (u8)(first_ant + (s8)center);
				unsigned int lo, hi;
				s32 re = 0, im = 0;
				u32 sum_sq, peak_p = 0;
				u8 cnt = 0, peak_ant = 0;

				if (ant < low || ant > high)
					continue;
				lo = (center == 0 || ant == low) ? center : center - 1;
				hi = (center == 8 || ant == high) ? center : center + 1;
				for (j = lo; j <= hi; j++) {
					re += rows[c].real[j];
					im += rows[c].imaginary[j];
					if (powers[c][j] > peak_p) {
						peak_p = powers[c][j];
						peak_ant = (u8)(first_ant + (s8)j);
					}
					cnt++;
					any_sample = true;
				}
				if (!cnt)
					continue;
				sum_sq = (u32)(re * re + im * im);
				if (sum_sq / ((u32)cnt * cnt) >
				    best_sum_sq[c] / ((u32)best_cnt[c] * best_cnt[c])) {
					best_sum_sq[c] = sum_sq;
					best_pow[c] = peak_p;
					best_cnt[c] = cnt;
					best_ant[c] = peak_ant;
				}
			}
		}

		if (!any_sample)
			return false;

		win_tone = best_sum_sq[0] <= best_sum_sq[1] ? 1 : 0;
		opp_tone = win_tone ^ 1;

		if (best_pow[win_tone] <= 2U * ct->gain * thresh[win_tone] ||
		    best_sum_sq[win_tone] <=
		    2U * best_cnt[win_tone] * ct->coherent_sum_gain * thresh[win_tone]) {
			if (saved) {
				first_cand.kind = 1;
				*out = first_cand;
				return true;
			}
			return false;
		}

		off = (s8)(best_ant[win_tone] - (u8)rows[win_tone].first);
		opp_pow = (u8)off < G6TS_PEN_ANTENNAS_PER_ROW ? powers[opp_tone][(u8)off] : 0;

		if (opp_pow < (u32)ct->normalised_score_scale * thresh[opp_tone]) {
			*out = (struct g6ts_fsk_corr_reference){
				.antenna = (s8)best_ant[win_tone],
				.bank = bank,
				.carrier = win_tone,
				.kind = 0,
			};
			return true;
		}

		if (mode != 2) {
			*out = (struct g6ts_fsk_corr_reference){
				.antenna = (s8)best_ant[win_tone],
				.bank = bank,
				.carrier = win_tone,
				.kind = 2,
			};
			return false;
		}

		if (bank == 1) {
			first_cand.kind = 1;
			*out = first_cand;
			return true;
		}

		first_cand = (struct g6ts_fsk_corr_reference){
			.antenna = (s8)best_ant[win_tone],
			.bank = bank,
			.carrier = win_tone,
			.kind = 0,
		};
		saved = true;
	}

	return false;
}

static s32 g6ts_fsk_corr_symbol(const struct g6ts_pen_ccp_frame *frame,
				const struct g6ts_fsk_corr_reference *ref,
				const u8 carriers[2], bool alt_thresholds,
				const struct g6ts_fsk_corr_tuning *ct,
				bool prefer_origin)
{
	struct g6ts_pen_dft_row rows[2];
	u32 powers[2][G6TS_PEN_ANTENNAS_PER_ROW];
	u16 thresh[2];
	bool have_zero = carriers[0] != G6TS_PEN_CARRIER_ABSENT;
	bool have_one = carriers[1] != G6TS_PEN_CARRIER_ABSENT;
	unsigned int j, ref_tone, lo, hi, cnt = 0;
	s8 offset;

	if (!have_zero && !have_one)
		return 0;

	thresh[0] = g6ts_fsk_threshold(frame, ref->bank, 0, alt_thresholds);
	thresh[1] = g6ts_fsk_threshold(frame, ref->bank, 1, alt_thresholds);

	if (have_zero) {
		g6ts_pen_ccp_read_row(frame, ref->bank, carriers[0], &rows[0]);
		for (j = 0; j < G6TS_PEN_ANTENNAS_PER_ROW; j++)
			powers[0][j] = g6ts_fsk_power_at(&rows[0], j);
	}
	if (have_one) {
		g6ts_pen_ccp_read_row(frame, ref->bank, carriers[1], &rows[1]);
		for (j = 0; j < G6TS_PEN_ANTENNAS_PER_ROW; j++)
			powers[1][j] = g6ts_fsk_power_at(&rows[1], j);
	}

	if (!have_zero || !have_one) {
		unsigned int idx = have_one ? 1 : 0;

		offset = ref->antenna - rows[idx].first;
		if ((u8)offset >= G6TS_PEN_ANTENNAS_PER_ROW)
			return 0;
		if (powers[idx][(u8)offset] > 2U * ct->single_carrier_scale * thresh[idx])
			return have_one ? G6TS_PRESSURE_SINGLE_STRENGTH :
					  -G6TS_PRESSURE_SINGLE_STRENGTH;
		return have_one ? -G6TS_PRESSURE_SINGLE_STRENGTH :
				  G6TS_PRESSURE_SINGLE_STRENGTH;
	}

	offset = ref->antenna - rows[ref->carrier].first;
	if ((u8)offset >= G6TS_PEN_ANTENNAS_PER_ROW)
		return 0;

	if (ref->kind == 0) {
		u32 p0 = powers[0][(u8)offset];
		u32 p1 = powers[1][(u8)offset];
		u32 qtr;
		s32 re0 = 0, im0 = 0, re1 = 0, im1 = 0;
		s32 sq0, sq1, e0, e1;
		u8 radius = alt_thresholds ? ct->coherent_radius_alt : ct->coherent_radius;

		if (p0 < 2U * ct->correlation_power_gain * thresh[0] &&
		    p1 < 2U * ct->correlation_power_gain * thresh[1])
			return 0;

		ref_tone = prefer_origin ? ref->carrier : (p0 <= p1 ? 1 : 0);
		lo = (u8)offset >= radius ? (u8)offset - radius : 0;
		hi = (u8)offset + radius < G6TS_PEN_ANTENNAS_PER_ROW ?
		     (u8)offset + radius : (G6TS_PEN_ANTENNAS_PER_ROW - 1);
		qtr = powers[ref_tone][(u8)offset] >> 2;

		for (j = lo; j <= hi; j++) {
			if (j != (u8)offset && powers[ref_tone][j] <= qtr)
				continue;
			cnt++;
			re0 += rows[0].real[j];
			im0 += rows[0].imaginary[j];
			re1 += rows[1].real[j];
			im1 += rows[1].imaginary[j];
		}
		sq0 = (s32)((u32)(re0 * re0) + (u32)(im0 * im0));
		sq1 = (s32)((u32)(re1 * re1) + (u32)(im1 * im1));
		e0 = sq0 / (s32)(2U * cnt * thresh[0] + 1U);
		e1 = sq1 / (s32)(2U * cnt * thresh[1] + 1U);
		return (s32)((u32)e1 - (u32)e0);
	}

	/* ref->kind == 1: normalised carrier strength. */
	if (!thresh[0] || !thresh[1])
		return 0;
	{
		u32 p0 = powers[0][(u8)offset];
		u32 p1 = powers[1][(u8)offset];
		s32 diff = (s32)(p1 / (2U * thresh[1]) - p0 / (2U * thresh[0]));
		u32 opp_p = diff > 0 ? p0 : p1;
		u16 opp_t = diff > 0 ? thresh[0] : thresh[1];

		return g6ts_fsk_norm_div(diff, opp_p,
					 (u32)opp_t * ct->normalised_score_scale);
	}
}

static bool g6ts_fsk_complete(const struct g6ts_pen_ccp_frame *frame)
{
	return frame->bins == G6TS_FSK_CARRIER_ROWS && frame->reference_threshold &&
	       frame->reference_power && frame->reference_amplitude && frame->banks[0] &&
	       frame->banks[1];
}

int g6ts_pen_decode_pressure(const struct g6ts_pen_ccp_frame *frame,
			     const struct g6ts_pen_pressure_fsk_tuning *tuning,
			     struct g6ts_pen_pressure_symbols *symbols)
{
	struct g6ts_fsk_reference reference = {};
	struct g6ts_fsk_corr_reference corr = {};
	struct g6ts_fsk_corr_tuning ct = {
		.gain = tuning->gain,
		.single_carrier_scale = tuning->single_carrier_scale,
		.quiet_amplitude_scale = tuning->quiet_amplitude_scale,
		.coherent_sum_gain = tuning->coherent_sum_gain,
		.normalised_score_scale = tuning->normalised_score_scale,
		.correlation_power_gain = tuning->correlation_power_gain,
		.coherent_radius = tuning->coherent_radius,
		.coherent_radius_alt = tuning->coherent_radius_alt,
	};
	bool corr_enabled = g6ts_fsk_corr_enabled(&ct);
	unsigned int symbol, tone;
	bool use_corr = false;
	u8 mode = frame->digital_receiver_mode;
	int skip_bank = -1;
	int ret;

	memset(symbols, 0, sizeof(*symbols));
	if (frame->window_type != G6TS_PEN_PRESSURE_WINDOW ||
	    mode > G6TS_FSK_MODE || !g6ts_fsk_complete(frame))
		return -ENODATA;
	for (symbol = 0; symbol < G6TS_PEN_PRESSURE_SYMBOLS; symbol++) {
		for (tone = 0; tone < 2; tone++) {
			u8 carrier = tuning->carriers[symbol][tone];

			if (symbol && carrier == G6TS_PEN_CARRIER_ABSENT)
				continue;
			if (carrier >= G6TS_FSK_CARRIER_ROWS)
				return -EINVAL;
		}
	}
	if (mode == G6TS_FSK_MODE && corr_enabled)
		mode = g6ts_fsk_override_mode3(frame, tuning->carriers[0], false, &ct);
	if (mode != G6TS_FSK_MODE) {
		if (!corr_enabled)
			return -ENODATA;
		if (g6ts_fsk_select_corr_reference(frame, tuning->carriers[0], mode,
						   false, &ct, &corr)) {
			use_corr = true;
		} else if (corr.kind == 2) {
			skip_bank = mode <= 1 ? (int)mode : -1;
		} else {
			return -ENODATA;
		}
	}
	if (!use_corr) {
		ret = g6ts_fsk_select_reference(frame, tuning->carriers[0], tuning->gain,
						false, skip_bank, !corr_enabled,
						&reference);
		if (ret)
			return ret;
	}
	for (symbol = 0; symbol < G6TS_PEN_PRESSURE_SYMBOLS; symbol++) {
		s32 strength = use_corr ?
			g6ts_fsk_corr_symbol(frame, &corr, tuning->carriers[symbol],
					     false, &ct, symbol == 0) :
			g6ts_fsk_symbol(frame, &reference, tuning->carriers[symbol],
					tuning->single_carrier_scale);

		symbols->strength[symbol] = strength;
		symbols->word = (symbols->word << 1) | (strength > 0);
	}
	return 0;
}

int g6ts_pen_decode_button_half(const struct g6ts_pen_ccp_frame *frame,
				const struct g6ts_pen_button_fsk_tuning *tuning, u8 active_mode,
				struct g6ts_pen_button_half *half)
{
	struct g6ts_pen_button_half result = {};
	struct g6ts_fsk_reference reference;
	struct g6ts_fsk_corr_reference corr = {};
	struct g6ts_fsk_corr_tuning ct = {
		.gain = tuning->gain,
		.single_carrier_scale = 0,
		.quiet_amplitude_scale = tuning->quiet_amplitude_scale,
		.coherent_sum_gain = tuning->coherent_sum_gain,
		.normalised_score_scale = tuning->normalised_score_scale,
		.correlation_power_gain = tuning->correlation_power_gain,
		.coherent_radius = tuning->coherent_radius,
		.coherent_radius_alt = tuning->coherent_radius_alt,
	};
	bool corr_enabled = g6ts_fsk_corr_enabled(&ct);
	unsigned int symbol;
	bool use_corr = false;
	int ret;

	*half = result;
	if (frame->window_type != G6TS_PEN_BUTTON_WINDOW || active_mode > G6TS_FSK_MODE ||
	    !g6ts_fsk_complete(frame))
		return -ENODATA;
	for (symbol = 0; symbol < G6TS_PEN_BUTTON_SYMBOLS; symbol++) {
		if (tuning->carriers[symbol][0] >= G6TS_FSK_CARRIER_ROWS ||
		    tuning->carriers[symbol][1] >= G6TS_FSK_CARRIER_ROWS)
			return -EINVAL;
	}

	/* Each four-symbol group picks its reference from the first pair. */
	for (symbol = 0; symbol < G6TS_PEN_BUTTON_SYMBOLS; symbol++) {
		bool alt_thresholds = symbol < 4;

		if (symbol % 4 == 0) {
			u8 mode = active_mode;
			int skip_bank = -1;

			use_corr = false;
			if (mode == G6TS_FSK_MODE && corr_enabled)
				mode = g6ts_fsk_override_mode3(frame, tuning->carriers[symbol],
							       alt_thresholds, &ct);
			if (mode != G6TS_FSK_MODE) {
				if (!corr_enabled)
					return -ENODATA;
				if (g6ts_fsk_select_corr_reference(frame, tuning->carriers[symbol],
								   mode, alt_thresholds, &ct,
								   &corr)) {
					use_corr = true;
				} else if (corr.kind == 2) {
					skip_bank = mode <= 1 ? (int)mode : -1;
				} else {
					return -ENODATA;
				}
			}
			if (!use_corr) {
				reference = (struct g6ts_fsk_reference){};
				ret = g6ts_fsk_select_reference(frame, tuning->carriers[symbol],
								tuning->gain, alt_thresholds,
								skip_bank, !corr_enabled,
								&reference);
				if (ret)
					return ret;
				corr.kind = 2;
			}
		}
		result.strength[symbol] = use_corr ?
			g6ts_fsk_corr_symbol(frame, &corr, tuning->carriers[symbol],
					     alt_thresholds, &ct, (symbol % 4) == 0) :
			g6ts_fsk_symbol(frame, &reference, tuning->carriers[symbol], 0);
		result.bits |= (result.strength[symbol] > 0) << symbol;
	}
	*half = result;
	return 0;
}

/* Return the integer part of the rounded binary32 square root. */
static u32 g6ts_pressure_confidence_floor(u32 threshold)
{
	u32 exponent, significand, root;
	int shift;

	if (threshold == BIT(31))	/* negative zero */
		return 0;
	if (threshold >= 0x5e800000)	/* sqrt(threshold) >= 2^31 or invalid */
		return BIT(31);
	if (threshold < 0x3f800000)	/* sqrt(threshold) < 1 */
		return 0;
	exponent = (threshold >> 23) - 127;
	significand = (threshold & 0x7fffff) | BIT(23);
	root = g6ts_pressure_round_root((u64)significand << (25 + (exponent & 1)));
	shift = 23 - (int)(exponent / 2);
	return shift >= 0 ? root >> shift : root << -shift;
}

void g6ts_pen_pressure_contact(u16 coarse, const struct g6ts_pen_pressure_symbols *symbols,
			       u32 threshold_bits, bool digital_only, bool window_present,
			       u8 companion, struct g6ts_pen_pressure_result *result)
{
	u32 cutoff = g6ts_pressure_confidence_floor(threshold_bits);
	unsigned int i;
	u8 word = 0, confidence = 0, contact;
	u16 raw;

	if (symbols) {
		word = symbols->word & G6TS_PRESSURE_SYMBOL_MASK;
		for (i = 0; i < G6TS_PEN_PRESSURE_SYMBOLS; i++) {
			s64 magnitude = symbols->strength[i];

			magnitude = magnitude < 0 ? -magnitude : magnitude;
			confidence = (confidence << 1) | (g6ts_pressure_round(magnitude) > cutoff);
		}
	}
	raw = g6ts_pen_refine_pressure(coarse, word, confidence, digital_only, window_present);
	if (digital_only) {
		contact = window_present ? G6TS_PEN_CONTACT_UNKNOWN : G6TS_PEN_CONTACT_HOVER;
	} else {
		contact = G6TS_PEN_CONTACT_INK;
		if (confidence & 0x38) {
			unsigned int fine = 0;
			int bit;

			for (bit = 5; bit >= 2; bit--) {
				if (!(confidence & BIT(bit))) {
					fine |= BIT(bit - 2);
					break;
				}
				fine |= (word & BIT(bit)) >> 2;
			}
			if (companion <= 1 && !fine && !(word & 3))
				contact = coarse ? G6TS_PEN_CONTACT_UNKNOWN
						 : G6TS_PEN_CONTACT_HOVER;
		}
	}
	*result = (struct g6ts_pen_pressure_result){
		.pressure = g6ts_pen_scale_pressure(raw),
		.contact_state = contact,
	};
}

u16 g6ts_pen_finish_pressure(u16 coarse, const struct g6ts_pen_pressure_symbols *symbols,
			     u32 threshold_bits, bool digital_only, bool window_present)
{
	struct g6ts_pen_pressure_result result;

	g6ts_pen_pressure_contact(coarse, symbols, threshold_bits, digital_only,
				  window_present, 0, &result);
	return result.pressure;
}

int g6ts_pen_process_pressure(const struct g6ts_pen_ccp_frame *frame,
			      const struct g6ts_pen_pressure_tuning *tuning,
			      u16 previous[G6TS_PEN_BANKS],
			      struct g6ts_pen_pressure_result *result)
{
	struct g6ts_pen_pressure_symbols symbols = {};
	struct g6ts_pen_pressure estimated = {};
	bool digital_only, fsk_enabled;
	int ret;

	if (frame->window_type != G6TS_PEN_PRESSURE_WINDOW ||
	    frame->chip != G6TS_PEN_PRESSURE_ROLE)
		return -ENODATA;

	if (frame->qualifier >= 2 && frame->qualifier <= 4) {
		bool has_reference = false;
		unsigned int bin;

		if (frame->reference_power) {
			for (bin = 0; bin < 7; bin++) {
				if (get_unaligned_le32(frame->reference_power + bin * 4) ||
				    get_unaligned_le32(frame->reference_power + (16 + bin) * 4)) {
					has_reference = true;
					break;
				}
			}
		}
		*result = (struct g6ts_pen_pressure_result){
			.pressure = 0,
			.contact_state = has_reference ? G6TS_PEN_CONTACT_HOVER
						       : G6TS_PEN_CONTACT_UNKNOWN,
		};
		return 0;
	}

	digital_only = frame->digital_only == 1;
	fsk_enabled = frame->ring_code < 2 || frame->ring_code > 4;
	if (!digital_only) {
		ret = g6ts_pen_estimate_pressure(frame, previous, false, &estimated);
		if (ret)
			return ret;
	}
	if (frame->ring_code <= 1)
		g6ts_pen_decode_pressure(frame, &tuning->fsk, &symbols);
	g6ts_pen_pressure_contact(estimated.index, &symbols, tuning->threshold_bits,
				  digital_only, fsk_enabled, frame->ring_code, result);
	return 0;
}
