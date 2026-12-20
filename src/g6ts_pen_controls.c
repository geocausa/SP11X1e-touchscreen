// SPDX-License-Identifier: GPL-2.0
#include <linux/array_size.h>
#include <linux/bitops.h>
#include <linux/limits.h>
#include <linux/math.h>
#include <linux/string.h>

#include "g6ts_pen_controls.h"

#define G6TS_PEN_MSG_STATUS		0x02
#define G6TS_PEN_MSG_LOCAL_ID_0		0x04
#define G6TS_PEN_MSG_LOCAL_ID_1		0x05
#define G6TS_PEN_BUTTON_MESSAGE		0x06
#define G6TS_PEN_MSG_PEN_ID_DATA	0x16
#define G6TS_PEN_MSG_PEN_ID_SYNC	0x17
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

static u8 g6ts_pen_crc4_itut(u32 data)
{
	u8 r = 0;
	int bit;

	for (bit = 31; bit >= 0; bit--) {
		u8 fb = ((data >> bit) & 1) ^ ((r >> 3) & 1);

		r = ((r << 1) & 0x0e) ^ (fb ? 0x03 : 0);
	}
	return r;
}

static void g6ts_pen_downlink_clear_partial(struct g6ts_pen_downlink_state *dl)
{
	dl->pen_id_bits = 0;
	dl->pen_id_count = 0;
	dl->pen_id_marker = -1;
	dl->pen_id_last_cycle = 0;
	dl->battery_bits = 0;
	dl->battery_accum = 0;
}

void g6ts_pen_downlink_reset(struct g6ts_pen_downlink_state *downlink)
{
	memset(downlink, 0, sizeof(*downlink));
	downlink->pen_id_marker = -1;
}

static void g6ts_pen_downlink_pen_id(struct g6ts_pen_downlink_state *dl,
				     u8 msg_type, u8 payload, u32 cycle)
{
	u64 packet;
	u32 value;
	u8 crc;

	if (msg_type == G6TS_PEN_MSG_PEN_ID_SYNC) {
		if (dl->pen_id_marker < 0) {
			dl->pen_id_marker = (s8)dl->pen_id_count;
			dl->pen_id_last_cycle = cycle;
		} else {
			dl->pen_id_bits = 0;
			dl->pen_id_count = 0;
			dl->pen_id_marker = -1;
			dl->pen_id_last_cycle = 0;
		}
		return;
	}

	if (dl->pen_id_count &&
	    cycle != dl->pen_id_last_cycle + 1 &&
	    cycle != dl->last_button_cycle + 1) {
		dl->pen_id_bits = 0;
		dl->pen_id_count = 0;
		dl->pen_id_marker = -1;
		dl->pen_id_last_cycle = 0;
		return;
	}

	dl->pen_id_bits = ((dl->pen_id_bits << 6) | (payload & 0x3f)) &
			  ((1ULL << 36) - 1);
	dl->pen_id_count += 6;
	dl->pen_id_last_cycle = cycle;
	if (dl->pen_id_count < 36)
		return;

	if (dl->pen_id_marker >= 0) {
		unsigned int start = (unsigned int)dl->pen_id_marker;

		if (start == 0)
			packet = dl->pen_id_bits;
		else
			packet = ((dl->pen_id_bits << start) |
				  (dl->pen_id_bits >> (36 - start))) &
				 ((1ULL << 36) - 1);
		crc = (u8)(packet >> 32) & 0x0f;
		value = (u32)(packet & 0xffffffffU);
		if (crc == g6ts_pen_crc4_itut(value)) {
			dl->pen_id = value;
			dl->pen_id_valid = true;
		}
	}

	dl->pen_id_bits = 0;
	dl->pen_id_count = 0;
	dl->pen_id_marker = -1;
	dl->pen_id_last_cycle = 0;
}

static void g6ts_pen_downlink_status(struct g6ts_pen_downlink_state *dl, u8 payload)
{
	u8 sub = (payload >> 3) & 7;

	if (sub == 1) {
		u8 val = payload & 7;

		dl->app_ack = val ? val : 5;
		dl->app_ack_valid = true;
		return;
	}
	if (sub != 2)
		return;

	/* Battery percentage reassembly (0x21fc8): 7-bit percentage + 1-bit charging. */
	{
		bool cont = !!(payload & BIT(2));
		u8 two_bits = payload & 3;
		u8 rem, take;

		if (!dl->battery_bits && cont)
			return;
		if (!cont) {
			dl->battery_bits = 0;
			dl->battery_accum = 0;
		}
		rem = 7 - dl->battery_bits;
		take = rem >= 2 ? 2 : rem;
		dl->battery_accum = (u8)((dl->battery_accum << take) |
					 (two_bits >> (2 - take)));
		dl->battery_bits += take;
		if (dl->battery_bits != 7)
			return;
		if (dl->battery_accum <= 100) {
			dl->battery_percent = dl->battery_accum;
			dl->battery_charging = !!(two_bits & 1);
			dl->battery_valid = true;
			dl->battery_bits = 0;
			dl->battery_accum = 0;
		}
	}
}

void g6ts_pen_decode_downlink(struct g6ts_pen_button_state *state,
			      struct g6ts_pen_downlink_state *downlink,
			      const struct g6ts_pen_button_half *first,
			      const struct g6ts_pen_button_half *second,
			      u16 one_power, u16 zero_power, u32 cycle,
			      struct g6ts_pen_button_message *message)
{
	enum g6ts_pen_button_signal signal = G6TS_PEN_BUTTON_MISSING;
	enum g6ts_pen_button_code code = G6TS_PEN_BUTTON_RELEASE;
	u16 threshold[2] = { int_sqrt64(zero_power), int_sqrt64(one_power) };
	u8 weak[2] = {};
	u16 word = 0;
	u8 msg_type, payload;
	bool full_valid;

	*message = (struct g6ts_pen_button_message){};
	g6ts_pen_button_half(first, 4, threshold, &word, weak);
	g6ts_pen_button_half(second, 0, threshold, &word, weak);
	msg_type = word >> 11;
	payload = (((word >> 9) & 3) << 4) | ((word >> 4) & 0x0f);
	full_valid = weak[0] + weak[1] <= 3 && g6ts_pen_hamming_valid(word);

	if (msg_type == G6TS_PEN_BUTTON_MESSAGE) {
		message->valid = true;
		message->decoded = full_valid ||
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
		if (downlink) {
			if (!full_valid)
				g6ts_pen_downlink_clear_partial(downlink);
			if (message->decoded)
				downlink->last_button_cycle = cycle;
		}
		g6ts_pen_button_update(state, signal, code);
		message->code = state->code;
		return;
	}

	if (!downlink)
		return;
	if (!full_valid) {
		g6ts_pen_downlink_clear_partial(downlink);
		return;
	}

	switch (msg_type) {
	case G6TS_PEN_MSG_PEN_ID_DATA:
	case G6TS_PEN_MSG_PEN_ID_SYNC:
		g6ts_pen_downlink_pen_id(downlink, msg_type, payload, cycle);
		break;
	case G6TS_PEN_MSG_STATUS:
		g6ts_pen_downlink_status(downlink, payload);
		break;
	case G6TS_PEN_MSG_LOCAL_ID_0:
	case G6TS_PEN_MSG_LOCAL_ID_1:
		downlink->local_id = ((msg_type & 1) << 2) | ((payload >> 4) & 3);
		downlink->local_id_reset = (cycle - downlink->last_local_id_cycle) >= 6;
		downlink->last_local_id_cycle = cycle;
		downlink->local_id_valid = true;
		break;
	default:
		break;
	}
}

void g6ts_pen_decode_button(struct g6ts_pen_button_state *state,
			    const struct g6ts_pen_button_half *first,
			    const struct g6ts_pen_button_half *second,
			    u16 one_power, u16 zero_power,
			    struct g6ts_pen_button_message *message)
{
	g6ts_pen_decode_downlink(state, NULL, first, second, one_power, zero_power,
				 0, message);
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
