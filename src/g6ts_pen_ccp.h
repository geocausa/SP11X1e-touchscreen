/* SPDX-License-Identifier: GPL-2.0 */
#ifndef _G6TS_PEN_CCP_H
#define _G6TS_PEN_CCP_H

#include <linux/types.h>

#define G6TS_PEN_BANKS			2
#define G6TS_PEN_ANTENNAS_PER_ROW	9
#define G6TS_PEN_CHIPS			9
#define G6TS_PEN_PRESSURE_BINS		6
#define G6TS_PEN_PHYSICAL_WINDOW		9
#define G6TS_PEN_PHYSICAL_BINS		4
#define G6TS_PEN_BUTTON_WINDOW		10
#define G6TS_PEN_PRESSURE_WINDOW		11

enum g6ts_pen_ccp_result {
	G6TS_PEN_CCP_NONE,
	G6TS_PEN_CCP_POSITION,
	G6TS_PEN_CCP_LIFT,
	G6TS_PEN_CCP_PRESSURE,
	G6TS_PEN_CCP_BUTTON,
	G6TS_PEN_CCP_CYCLE_START,
	G6TS_PEN_CCP_PHYSICAL,
};

enum g6ts_pen_position_evidence {
	G6TS_PEN_PRIMARY_PRESENT	= 0x01,
	G6TS_PEN_SECONDARY_PRESENT	= 0x02,
	G6TS_PEN_PRIMARY_REJECTED	= 0x04,
	G6TS_PEN_SECONDARY_REJECTED	= 0x08,
	G6TS_PEN_REFRESH_HOLD		= 0x10,
	G6TS_PEN_KEEP_SECONDARY		= 0x20,
};

struct g6ts_pen_ccp_frame {
	const u8 *banks[G6TS_PEN_BANKS];
	u32 timestamp;
	u16 status;
	u8 bins;
	u8 window;
	u8 window_type;
	u8 receiver_state;
	u8 primary_rows[G6TS_PEN_BANKS];
	u8 secondary_rows[G6TS_PEN_BANKS];
	u8 evidence[G6TS_PEN_BANKS];
	u8 chip;
	u8 ring_code;
	u8 qualifier;
	u8 digital_only;
	u8 detection_active;
	bool limits_present;
	u8 low[G6TS_PEN_BANKS];
	u8 high[G6TS_PEN_BANKS];
	u8 digital_receiver_mode;
	u32 frequency_mask[G6TS_PEN_BANKS];
	const u8 *reference_power;
	const u8 *reference_amplitude;
	const u8 *reference_threshold;
	u32 cycle;		/* First four payload bytes of the 0x5f record. */
	u32 frame_counter;
	bool frame_counter_present;
};

struct g6ts_pen_dft_row {
	u32 frequency;
	u32 power;
	s16 real[G6TS_PEN_ANTENNAS_PER_ROW];
	s16 imaginary[G6TS_PEN_ANTENNAS_PER_ROW];
	s8 first;
	s8 last;
	s8 peak;
	s8 trailing;
};

enum g6ts_pen_ring_status {
	G6TS_PEN_RING_UNKNOWN,
	G6TS_PEN_RING_UNAVAILABLE,
	G6TS_PEN_RING_AVAILABLE,
};

struct g6ts_pen_ccp_tracker {
	u16 known_chips;
	u8 ring_codes[G6TS_PEN_CHIPS];
	u8 hold[G6TS_PEN_BANKS];
};

/*
 * Parse the records after the seven-byte CapImg 0xff00 section header.
 * Window results borrow their banks and any reference data from the receive
 * buffer. Non-window results leave the frame cleared.
 */
int g6ts_pen_ccp_parse(const u8 *data, size_t len,
		       struct g6ts_pen_ccp_frame *frame);
int g6ts_pen_ccp_read_row(const struct g6ts_pen_ccp_frame *frame,
			  unsigned int bank, unsigned int bin,
			  struct g6ts_pen_dft_row *row);

/*
 * Track successive parsed position frames on one receiver. Reset the
 * history at lift, transport loss and resume before processing new frames.
 */
void g6ts_pen_ccp_reset(struct g6ts_pen_ccp_tracker *tracker);
enum g6ts_pen_ring_status
g6ts_pen_ccp_track(struct g6ts_pen_ccp_tracker *tracker,
		   const struct g6ts_pen_ccp_frame *frame,
		   u8 evidence[G6TS_PEN_BANKS]);

#endif
