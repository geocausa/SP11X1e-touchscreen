/* SPDX-License-Identifier: GPL-2.0 */
#ifndef _G6TS_PEN_CONTROLS_H
#define _G6TS_PEN_CONTROLS_H

#include <linux/types.h>

#define G6TS_PEN_BUTTON_SYMBOLS	8
#define G6TS_PEN_BUTTON_ROLE		4

struct g6ts_pen_ccp_frame;

struct g6ts_pen_button_fsk_tuning {
	u8 carriers[G6TS_PEN_BUTTON_SYMBOLS][2];
	u8 gain;
	u8 quiet_amplitude_scale;
	u8 coherent_sum_gain;
	u8 normalised_score_scale;
	u8 correlation_power_gain;
	u8 coherent_radius;
	u8 coherent_radius_alt;
};

struct g6ts_pen_button_half {
	s32 strength[G6TS_PEN_BUTTON_SYMBOLS];
	u8 bits;		/* Bit 0 is the first received symbol. */
};

enum g6ts_pen_button_code {
	G6TS_PEN_BUTTON_RELEASE,
	G6TS_PEN_BUTTON_USE_PHYSICAL,
	G6TS_PEN_BUTTON_SELECT_ERASER,
	G6TS_PEN_BUTTON_SELECT_BARREL,
};

enum g6ts_pen_button_signal {
	G6TS_PEN_BUTTON_PRESSED,
	G6TS_PEN_BUTTON_RELEASED,
	G6TS_PEN_BUTTON_PASSIVE,
	G6TS_PEN_BUTTON_MISSING,
};

struct g6ts_pen_button_state {
	enum g6ts_pen_button_code code;
	bool passive_seen;
	u8 misses;
};

struct g6ts_pen_button_message {
	u32 code;
	bool valid;
	bool suppress_tip;
	bool decoded;
};

struct g6ts_pen_downlink_state {
	/* Pen ID 36-bit (4-bit CRC-4 + 32-bit ID) reassembly buffer. */
	u64 pen_id_bits;
	u8 pen_id_count;
	s8 pen_id_marker;	/* -1 when no sync marker (0x17) received yet. */
	u32 pen_id_last_cycle;
	u32 last_button_cycle;
	u32 pen_id;
	bool pen_id_valid;
	/* Battery percentage (7-bit 0..100 + charging flag) reassembly buffer. */
	u8 battery_bits;
	u8 battery_accum;
	u8 battery_percent;
	bool battery_charging;
	bool battery_valid;
	/* Local ID (0..7) and application ACK status. */
	u32 last_local_id_cycle;
	u8 local_id;
	bool local_id_valid;
	bool local_id_reset;
	u8 app_ack;
	bool app_ack_valid;
};

enum g6ts_pen_tool_mode {
	G6TS_PEN_TOOL_IDLE,
	G6TS_PEN_TOOL_TIP,
	G6TS_PEN_TOOL_BARREL,
	G6TS_PEN_TOOL_ERASER,
};

struct g6ts_pen_control_tuning {
	u8 primary;
	u8 secondary;
};

struct g6ts_pen_controls {
	u32 tool;
	u32 invert;
	u32 physical_tool;
	u8 invert_idle_frames;
	u8 physical_loss_frames;
	bool legacy_tool_valid;
	bool phase_gate;
};

struct g6ts_pen_control_sample {
	u32 invert;
	u32 session;
	u8 role;
	u8 qualifier;
	u8 primary;
	u8 secondary;
	bool physical_override;
	bool legacy_tool_valid;
};

/*
 * Decode the aligned mode-3 carrier path. active_mode comes from the most
 * recent digital receiver mode update before this button window.
 */
int g6ts_pen_decode_button_half(const struct g6ts_pen_ccp_frame *frame,
				const struct g6ts_pen_button_fsk_tuning *tuning, u8 active_mode,
				struct g6ts_pen_button_half *half);

void g6ts_pen_button_update(struct g6ts_pen_button_state *state,
			    enum g6ts_pen_button_signal signal, enum g6ts_pen_button_code code);

/*
 * Decode the first and second demodulated halves of a downlink message.
 * Apply the receiver's hold on invalid button words. Other message types
 * are handled by their respective decoders.
 */
void g6ts_pen_decode_button(struct g6ts_pen_button_state *state,
			    const struct g6ts_pen_button_half *first,
			    const struct g6ts_pen_button_half *second,
			    u16 one_power, u16 zero_power,
			    struct g6ts_pen_button_message *message);

/*
 * Reset transient Pen ID / battery / local-ID downlink state.
 */
void g6ts_pen_downlink_reset(struct g6ts_pen_downlink_state *downlink);

/*
 * Decode all native Windows downlink message types (buttons 0x06, Pen ID
 * 0x16/0x17 with ITU-T CRC-4, battery/status 0x02, and local ID 0x04/0x05)
 * from a paired set of demodulated halves and their cycle counter.
 */
void g6ts_pen_decode_downlink(struct g6ts_pen_button_state *state,
			      struct g6ts_pen_downlink_state *downlink,
			      const struct g6ts_pen_button_half *first,
			      const struct g6ts_pen_button_half *second,
			      u16 one_power, u16 zero_power, u32 cycle,
			      struct g6ts_pen_button_message *message);

/*
 * Update the values used as receiver_mode and proximity_mode at the
 * lifecycle handoff. The caller resets state at receiver session reset.
 */
void g6ts_pen_controls_update(struct g6ts_pen_controls *state,
			      const struct g6ts_pen_control_tuning *tuning,
			      const struct g6ts_pen_control_sample *sample,
			      const struct g6ts_pen_button_message *message);

#endif
