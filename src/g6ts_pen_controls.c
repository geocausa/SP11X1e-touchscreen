// SPDX-License-Identifier: GPL-2.0
#include <linux/array_size.h>
#include <linux/bitops.h>
#include <linux/limits.h>
#include <linux/math.h>

#include "g6ts_pen_controls.h"

#define G6TS_PEN_BUTTON_MESSAGE		6
#define G6TS_PEN_TOOL_MAP_TIP		0
#define G6TS_PEN_TOOL_MAP_BARREL		4
#define G6TS_PEN_TOOL_MAP_ERASER		8
#define G6TS_PEN_TOOL_MAP_DISABLED	0x80
#define G6TS_PEN_INVERT_IDLE_FRAMES	90

static bool g6ts_pen_hamming_valid(u16 word)
{
	/* Received word order for each of the four odd-parity groups. */
	static const u16 groups[] = {
		0xaab2, 0xccd4, 0xf0e8, 0xff00,
	};
	unsigned int i;

	for (i = 0; i < ARRAY_SIZE(groups); i++)
		if (!(hweight16(word & groups[i]) & 1))
			return false;
	return true;
}

static void g6ts_pen_button_half(const struct g6ts_pen_button_half *half, unsigned int shift,
				 const u16 threshold[2], u16 *word, u8 weak[2])
{
	unsigned int i;

	for (i = 0; i < G6TS_PEN_BUTTON_SYMBOLS; i++) {
		unsigned int bit = (half->bits >> i) & 1;
		unsigned int index = (i < 4 ? 11 : 7) - i + shift;
		s32 strength = half->strength[i];
		u32 magnitude = strength < 0 ? -(u32)strength : (u32)strength;

		*word |= bit << index;
		if (strength == S32_MIN || magnitude < threshold[bit])
			weak[i < 4]++;
	}
}

void g6ts_pen_button_update(struct g6ts_pen_button_state *state,
			    enum g6ts_pen_button_signal signal, enum g6ts_pen_button_code code)
{
	if (signal == G6TS_PEN_BUTTON_PRESSED) {
		*state = (struct g6ts_pen_button_state){ .code = code };
		return;
	}

	switch (state->code) {
	case G6TS_PEN_BUTTON_RELEASE:
		if (signal == G6TS_PEN_BUTTON_MISSING) {
			state->code = G6TS_PEN_BUTTON_USE_PHYSICAL;
			state->passive_seen = false;
		}
		break;
	case G6TS_PEN_BUTTON_USE_PHYSICAL:
		if (signal == G6TS_PEN_BUTTON_RELEASED ||
		    (signal == G6TS_PEN_BUTTON_PASSIVE && state->passive_seen))
			state->code = G6TS_PEN_BUTTON_RELEASE;
		else if (signal == G6TS_PEN_BUTTON_PASSIVE)
			state->passive_seen = true;
		break;
	case G6TS_PEN_BUTTON_SELECT_ERASER:
	case G6TS_PEN_BUTTON_SELECT_BARREL:
		if (signal == G6TS_PEN_BUTTON_MISSING) {
			state->passive_seen = false;
			if (++state->misses > 3)
				state->code = G6TS_PEN_BUTTON_USE_PHYSICAL;
		}
		if (signal == G6TS_PEN_BUTTON_RELEASED)
			state->code = G6TS_PEN_BUTTON_RELEASE;
		if (signal == G6TS_PEN_BUTTON_PASSIVE) {
			if (state->passive_seen)
				state->code = G6TS_PEN_BUTTON_RELEASE;
			else
				state->passive_seen = true;
		}
		break;
	}
}

void g6ts_pen_decode_button(struct g6ts_pen_button_state *state,
			    const struct g6ts_pen_button_half *first,
			    const struct g6ts_pen_button_half *second,
			    u16 one_power, u16 zero_power,
			    struct g6ts_pen_button_message *message)
{
	enum g6ts_pen_button_signal signal = G6TS_PEN_BUTTON_MISSING;
	enum g6ts_pen_button_code code = G6TS_PEN_BUTTON_RELEASE;
	u16 threshold[2] = { int_sqrt64(zero_power), int_sqrt64(one_power) };
	u8 weak[2] = {};
	u16 word = 0;

	*message = (struct g6ts_pen_button_message){};
	g6ts_pen_button_half(first, 4, threshold, &word, weak);
	g6ts_pen_button_half(second, 0, threshold, &word, weak);
	if ((word >> 11) != G6TS_PEN_BUTTON_MESSAGE)
		return;

	message->valid = true;
	message->decoded = (weak[0] + weak[1] <= 3 && g6ts_pen_hamming_valid(word)) ||
			   (!weak[1] && (weak[0] > 3 || (hweight16(word >> 8) & 1)));
	if (message->decoded) {
		switch ((word >> 9) & 3) {
		case 0:
			signal = G6TS_PEN_BUTTON_RELEASED;
			break;
		case 1:
			signal = G6TS_PEN_BUTTON_PRESSED;
			code = G6TS_PEN_BUTTON_SELECT_BARREL;
			break;
		case 2:
			signal = G6TS_PEN_BUTTON_PRESSED;
			code = G6TS_PEN_BUTTON_SELECT_ERASER;
			break;
		}
	}
	g6ts_pen_button_update(state, signal, code);
	message->code = state->code;
}

static void g6ts_pen_digital_controls(struct g6ts_pen_controls *state,
				      const struct g6ts_pen_control_sample *sample,
				      const struct g6ts_pen_button_message *message)
{
	if (!message->valid && !state->legacy_tool_valid)
		return;

	switch (message->code) {
	case G6TS_PEN_BUTTON_RELEASE:
		state->tool = G6TS_PEN_TOOL_TIP;
		break;
	case G6TS_PEN_BUTTON_USE_PHYSICAL:
		state->tool = state->physical_tool;
		break;
	case G6TS_PEN_BUTTON_SELECT_ERASER:
		state->tool = G6TS_PEN_TOOL_ERASER;
		break;
	case G6TS_PEN_BUTTON_SELECT_BARREL:
		state->tool = G6TS_PEN_TOOL_BARREL;
		break;
	}
	if (message->suppress_tip && state->tool == G6TS_PEN_TOOL_TIP)
		state->tool = G6TS_PEN_TOOL_IDLE;
	if (sample->physical_override && message->code != G6TS_PEN_BUTTON_SELECT_ERASER)
		state->tool = state->physical_tool;
	state->phase_gate = message->code == G6TS_PEN_BUTTON_SELECT_ERASER;
}

static u8 g6ts_pen_physical_mapping(const struct g6ts_pen_control_tuning *tuning,
				    const struct g6ts_pen_control_sample *sample)
{
	u8 mapping = G6TS_PEN_TOOL_MAP_TIP;

	if (sample->primary == 1 && sample->secondary != 1)
		mapping = tuning->primary;
	if (sample->secondary == 1 && sample->primary != 1)
		mapping = tuning->secondary;
	return mapping == G6TS_PEN_TOOL_MAP_DISABLED ? G6TS_PEN_TOOL_MAP_TIP : mapping;
}

static void g6ts_pen_physical_controls(struct g6ts_pen_controls *state,
				       const struct g6ts_pen_control_tuning *tuning,
				       const struct g6ts_pen_control_sample *sample)
{
	u8 mapping = g6ts_pen_physical_mapping(tuning, sample);

	if (mapping == G6TS_PEN_TOOL_MAP_BARREL)
		state->physical_tool = G6TS_PEN_TOOL_BARREL;
	else if (mapping == G6TS_PEN_TOOL_MAP_ERASER)
		state->physical_tool = G6TS_PEN_TOOL_ERASER;
	else
		state->physical_tool = G6TS_PEN_TOOL_TIP;

	if (sample->invert) {
		state->invert = sample->invert;
		state->invert_idle_frames = 0;
	} else if (sample->session == 2 && mapping != G6TS_PEN_TOOL_MAP_BARREL &&
		   mapping != G6TS_PEN_TOOL_MAP_ERASER) {
		if (state->invert_idle_frames < G6TS_PEN_INVERT_IDLE_FRAMES)
			state->invert_idle_frames++;
		else
			state->invert = 1;
	}
}

void g6ts_pen_controls_update(struct g6ts_pen_controls *state,
			      const struct g6ts_pen_control_tuning *tuning,
			      const struct g6ts_pen_control_sample *sample,
			      const struct g6ts_pen_button_message *message)
{
	if (sample->role == G6TS_PEN_BUTTON_ROLE) {
		g6ts_pen_digital_controls(state, sample, message);
		return;
	}
	if (sample->qualifier == 3 && sample->session == 1 &&
	    !sample->primary && !sample->secondary) {
		if (++state->physical_loss_frames > 1) {
			state->physical_loss_frames = 0;
			state->physical_tool = G6TS_PEN_TOOL_TIP;
		}
		return;
	}
	state->physical_loss_frames = 0;
	if (sample->qualifier > 1)
		return;

	g6ts_pen_physical_controls(state, tuning, sample);
	state->legacy_tool_valid |= sample->legacy_tool_valid;
}
