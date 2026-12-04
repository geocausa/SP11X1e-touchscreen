// SPDX-License-Identifier: GPL-2.0
#include <linux/bitops.h>
#include <linux/errno.h>
#include <linux/math.h>
#include <linux/string.h>

#include "g6ts_pen_pressure.h"

#define G6TS_PRESSURE_FRAC_BITS	23
#define G6TS_PRESSURE_MAX_INDEX	256
#define G6TS_PRESSURE_BANK_MASK	0x7f
#define G6TS_PRESSURE_SYMBOLS	0x3f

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

/* A square root of a positive binary32 integer, returned on the Q23 grid. */
static s64 g6ts_pressure_sqrt(u64 value)
{
	unsigned int exponent;
	int shift;
	u64 radicand, root, midpoint;

	if (!value)
		return 0;
	exponent = (fls64(value) - 1 - G6TS_PRESSURE_FRAC_BITS) / 2;
	shift = G6TS_PRESSURE_FRAC_BITS + 2 - 2 * exponent;
	radicand = shift >= 0 ? value << shift : value >> -shift;
	root = int_sqrt64(radicand >> 2);
	midpoint = 2 * root + 1;
	root += radicand >= midpoint * midpoint;
	return root << exponent;
}

static u16 g6ts_pressure_frequency_index(u64 magnitude, u64 frequency)
{
	int exponent = fls64(magnitude) - fls64(frequency);
	u32 ratio = BIT(23);
	u64 remainder, half;
	s64 index;
	int bit, shift;

	/* The frequency denominator is several thousand times the magnitude. */
	magnitude <<= -exponent;
	if (magnitude < frequency) {
		exponent--;
		magnitude <<= 1;
	}
	remainder = magnitude - frequency;
	for (bit = 22; bit >= 0; bit--) {
		remainder <<= 1;
		if (remainder >= frequency) {
			remainder -= frequency;
			ratio |= BIT(bit);
		}
	}
	ratio += 2 * remainder > frequency ||
		 (2 * remainder == frequency && (ratio & 1));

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
		if ((confidence & G6TS_PRESSURE_SYMBOLS) != G6TS_PRESSURE_SYMBOLS)
			return G6TS_PEN_PRESSURE_INVALID;
		return (word & G6TS_PRESSURE_SYMBOLS) << 4;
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
