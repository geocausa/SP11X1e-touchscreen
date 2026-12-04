// SPDX-License-Identifier: GPL-2.0
#include <linux/bitops.h>
#include <linux/errno.h>
#include <linux/limits.h>

#include "g6ts_pen_physical.h"

#define G6TS_PHYSICAL_ROLE	3
#define G6TS_PHYSICAL_CENTER	4
#define G6TS_PHYSICAL_ERASER_MAP	8
#define G6TS_PHYSICAL_HOLD	3
#define G6TS_PHYSICAL_WORD_BITS	14
#define G6TS_PHYSICAL_LEGACY_SLOTS	0x7ff

enum g6ts_pen_physical_symbol {
	G6TS_PHYSICAL_ABSENT,
	G6TS_PHYSICAL_PHASE,
	G6TS_PHYSICAL_SYNC,
	G6TS_PHYSICAL_ZERO,
	G6TS_PHYSICAL_ONE,
};

int g6ts_pen_physical_reference(const struct g6ts_pen_ccp_frame *frame, s16 reference[2])
{
	struct g6ts_pen_dft_row row;
	int ret;

	if (frame->chip != 0)
		return -ENODATA;

	ret = g6ts_pen_ccp_read_row(frame, 0, 0, &row);
	if (ret)
		return ret;

	reference[0] = row.real[G6TS_PHYSICAL_CENTER];
	reference[1] = row.imaginary[G6TS_PHYSICAL_CENTER];
	return 0;
}

int g6ts_pen_physical_prepare(const struct g6ts_pen_ccp_frame *frame, const s16 reference[2],
			      u8 phase_gate, struct g6ts_pen_physical_sample *sample)
{
	/* The native frame builder stores the second wire bank first. */
	unsigned int bank = frame->digital_receiver_mode == 1 ? 1 : 0;
	unsigned int bin;

	if (frame->window_type != G6TS_PEN_PHYSICAL_WINDOW || frame->chip != G6TS_PHYSICAL_ROLE ||
	    frame->bins < G6TS_PEN_PHYSICAL_BINS)
		return -ENODATA;

	*sample = (struct g6ts_pen_physical_sample){
		.reference = { reference[0], reference[1] },
		.mode = frame->digital_receiver_mode,
		.phase_gate = phase_gate,
		.enabled = frame->qualifier < 2 || frame->qualifier > 4,
	};
	for (bin = 0; bin < G6TS_PEN_PHYSICAL_BINS; bin++) {
		struct g6ts_pen_dft_row row;
		int ret, real, imaginary;

		ret = g6ts_pen_ccp_read_row(frame, bank, bin, &row);
		if (ret)
			return ret;

		real = row.real[G6TS_PHYSICAL_CENTER];
		imaginary = row.imaginary[G6TS_PHYSICAL_CENTER];
		sample->power[bin] = (u32)(real * real) + (u32)(imaginary * imaginary);
		if (!bin) {
			sample->observed[0] = real;
			sample->observed[1] = imaginary;
		}
	}
	return 0;
}

static u32 g6ts_pen_physical_gain(u32 power, u8 percent)
{
	u64 product = (u64)power * percent;
	u64 floor = product / 100;

	/*
	 * For exactly integral products, the binary64 encodings of .57 and
	 * 1.14 can put the rounded product one ulp below the integer.
	 * Compare their encoding error with half an ulp at the product.
	 */
	if (floor && !(product % 100) && percent != 62 &&
	    11ULL * power * (percent == 114 ? 2 : 1) >
	    (25ULL << (fls64(floor) - 1)))
		floor--;

	return floor > U32_MAX ? U32_MAX : floor;
}

static enum g6ts_pen_physical_symbol
g6ts_pen_physical_symbol(const struct g6ts_pen_physical_tuning *tuning, const u32 power[4],
			 u8 *override)
{
	u32 carriers[] = {
		g6ts_pen_physical_gain(power[1], 114),
		g6ts_pen_physical_gain(power[2], 62),
		g6ts_pen_physical_gain(power[3], 57),
	};
	unsigned int strongest = 0;
	unsigned int i;
	u32 level;

	for (i = 1; i < 3; i++)
		if (carriers[i] > carriers[strongest])
			strongest = i;
	level = carriers[strongest];

	if (4ULL * power[0] > 5ULL * level) {
		*override = 1;
		return G6TS_PHYSICAL_PHASE;
	}
	if (6ULL * power[0] >= 5ULL * level) {
		*override = 2;
		return G6TS_PHYSICAL_PHASE;
	}
	if (100ULL * level < (u64)tuning->minimum_relative_power * power[0])
		return G6TS_PHYSICAL_ABSENT;

	*override = 0;
	return G6TS_PHYSICAL_SYNC + strongest;
}

static u8 g6ts_pen_physical_parity(u8 nibble)
{
	return (hweight16(nibble & 0xb) & 1) |
	       ((hweight16(nibble & 0xd) & 1) << 1) |
	       ((hweight16(nibble & 0x7) & 1) << 2);
}

static void g6ts_pen_physical_fragment(u32 *data, u32 *slots, u8 slot, u8 value)
{
	u32 flag = BIT(slot);
	/* The wire uses 32-bit shifts even for the high slots. */
	unsigned int shift = (3 * slot) % 32;
	u32 fragment = (u32)value << shift;

	if ((*slots & flag) && (*data & (7U << shift)) != fragment) {
		*data = fragment;
		*slots = flag;
		return;
	}
	*data |= fragment;
	*slots |= flag;
}

static void g6ts_pen_physical_word(struct g6ts_pen_physical_state *state)
{
	u8 data = state->word >> 6;
	u8 parity = g6ts_pen_physical_parity(data) |
		    (g6ts_pen_physical_parity(data >> 4) << 3);
	u8 value = data & 7;

	if ((state->word & 0x3f) != parity)
		return;

	if (data & BIT(7)) {
		g6ts_pen_physical_fragment(&state->legacy_data, &state->legacy_slots,
					   (data >> 3) & 0xf, value);
	} else if ((data >> 5) == 0) {
		u32 fragments = state->invert_data;
		u32 slots = state->invert_slots;

		g6ts_pen_physical_fragment(&fragments, &slots, (data >> 3) & 3, value);
		state->invert_data = fragments;
		state->invert_slots = slots;
	}
}

static void g6ts_pen_physical_read(struct g6ts_pen_physical_state *state,
				   enum g6ts_pen_physical_symbol symbol,
				  struct g6ts_pen_physical_result *result)
{
	if (symbol == G6TS_PHYSICAL_SYNC) {
		state->word = 0;
		state->word_bits = 0;
	} else {
		state->word = (state->word << 1) | (symbol == G6TS_PHYSICAL_ONE);
		if (++state->word_bits == G6TS_PHYSICAL_WORD_BITS)
			g6ts_pen_physical_word(state);
	}

	if (state->invert_slots & BIT(0)) {
		result->invert = state->invert_data ? 1 : 2;
		state->invert_slots = 0;
	}
	if (state->legacy_slots == G6TS_PHYSICAL_LEGACY_SLOTS) {
		result->legacy_data = state->legacy_data;
		state->legacy_data = 0;
		state->legacy_slots = 0;
	}
}

static u8 g6ts_pen_physical_hold(struct g6ts_pen_physical_state *state, u8 detected, u8 mode)
{
	if (mode != 3) {
		state->hold_count[0] = 0;
		state->hold_count[1] = 0;
		state->hold_confirmed = false;
	} else if (detected < 2) {
		u8 *count = &state->hold_count[detected];

		state->hold_count[!detected] = 0;
		if (*count < G6TS_PHYSICAL_HOLD)
			++*count;
		if (*count == G6TS_PHYSICAL_HOLD)
			state->hold_confirmed = true;
		else if (state->hold_confirmed)
			return state->override;
	}

	state->override = detected;
	return detected;
}

void g6ts_pen_physical_reset(struct g6ts_pen_physical_state *state)
{
	u16 word = state->word;
	u16 word_bits = state->word_bits;
	u16 invert_data = state->invert_data;
	u16 invert_slots = state->invert_slots;

	*state = (struct g6ts_pen_physical_state){
		.word = word,
		.word_bits = word_bits,
		.invert_data = invert_data,
		.invert_slots = invert_slots,
	};
}

void g6ts_pen_physical_update(struct g6ts_pen_physical_state *state,
			      const struct g6ts_pen_physical_tuning *tuning,
			     const struct g6ts_pen_physical_sample *sample,
			     struct g6ts_pen_physical_result *result)
{
	bool primary_eraser = tuning->map.primary == G6TS_PHYSICAL_ERASER_MAP;
	bool secondary_eraser = tuning->map.secondary == G6TS_PHYSICAL_ERASER_MAP;
	enum g6ts_pen_physical_symbol symbol;
	u8 detected;
	s32 dot;

	*result = (struct g6ts_pen_physical_result){};
	if (!sample->enabled)
		return;

	symbol = g6ts_pen_physical_symbol(tuning, sample->power, &detected);
	if (symbol == G6TS_PHYSICAL_ABSENT)
		return;

	if (symbol == G6TS_PHYSICAL_PHASE) {
		dot = (sample->reference[0] >> 4) * (sample->observed[0] >> 4) +
		      (sample->reference[1] >> 4) * (sample->observed[1] >> 4);
		result->primary = dot > 0;
		result->secondary = dot < 0;
		if (detected == 1) {
			if ((result->primary && !primary_eraser) ||
			    (result->secondary && !secondary_eraser) || sample->phase_gate)
				detected = 0;
		} else if (state->override == 0 && dot) {
			if ((result->primary && primary_eraser) ||
			    (result->secondary && secondary_eraser)) {
				result->primary = false;
				result->secondary = false;
			}
			detected = 0;
		} else if (state->override == 1 && dot) {
			if ((result->primary && !primary_eraser) ||
			    (result->secondary && !secondary_eraser)) {
				result->primary = primary_eraser;
				result->secondary = secondary_eraser;
			}
			detected = 1;
		}
	}

	result->override = g6ts_pen_physical_hold(state, detected, sample->mode);
	if (result->override != detected) {
		if (result->override == 1) {
			result->primary = primary_eraser;
			result->secondary = secondary_eraser;
		} else if (result->override == 0) {
			result->primary &= !primary_eraser;
			result->secondary &= !secondary_eraser;
		}
	}
	if (symbol >= G6TS_PHYSICAL_SYNC && !result->override)
		g6ts_pen_physical_read(state, symbol, result);
}
