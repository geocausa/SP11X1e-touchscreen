/* SPDX-License-Identifier: GPL-2.0 */
#ifndef _G6TS_PEN_PRESSURE_H
#define _G6TS_PEN_PRESSURE_H

#include "g6ts_pen_ccp.h"

#define G6TS_PEN_PRESSURE_INVALID	0xffff
#define G6TS_PEN_PRESSURE_SYMBOLS	6
#define G6TS_PEN_PRESSURE_ROLE		5
#define G6TS_PEN_CARRIER_ABSENT		0xff

enum g6ts_pen_contact_state {
	G6TS_PEN_CONTACT_HOVER		= 0,
	G6TS_PEN_CONTACT_INK		= 1,
	G6TS_PEN_CONTACT_UNKNOWN	= 2,
};

struct g6ts_pen_pressure_bank {
	u16 index;
	u8 peak;
	bool present;
};

struct g6ts_pen_pressure {
	struct g6ts_pen_pressure_bank banks[G6TS_PEN_BANKS];
	u16 index;
	/* -1 when there is no digital refinement request. */
	s8 refinement_bin;
};

struct g6ts_pen_pressure_fsk_tuning {
	u8 carriers[G6TS_PEN_PRESSURE_SYMBOLS][2];
	u8 gain;
	u8 single_carrier_scale;
	u8 quiet_amplitude_scale;
	u8 coherent_sum_gain;
	u8 normalised_score_scale;
	u8 correlation_power_gain;
	u8 coherent_radius;
	u8 coherent_radius_alt;
};

struct g6ts_pen_pressure_tuning {
	struct g6ts_pen_pressure_fsk_tuning fsk;
	u32 threshold_bits;
};

struct g6ts_pen_pressure_result {
	u16 pressure;
	u8 contact_state;
};

struct g6ts_pen_pressure_symbols {
	s32 strength[G6TS_PEN_PRESSURE_SYMBOLS];
	u8 word;
};

/* The caller owns the two cached bank indices and clears them on lift. */
int g6ts_pen_estimate_pressure(const struct g6ts_pen_ccp_frame *frame,
			       u16 previous[G6TS_PEN_BANKS], bool digital_only,
			       struct g6ts_pen_pressure *pressure);

/* The aligned, two-bank OLED FSK path returns -ENODATA without usable symbols. */
int g6ts_pen_decode_pressure(const struct g6ts_pen_ccp_frame *frame,
			     const struct g6ts_pen_pressure_fsk_tuning *tuning,
			     struct g6ts_pen_pressure_symbols *symbols);

/* Bit 5 is the first decoded symbol and bit 0 is the last. */
u16 g6ts_pen_refine_pressure(u16 coarse, u8 word, u8 confidence,
			     bool digital_only, bool window_present);
/* Identity curve, with the invalid sentinel retained for report assembly. */
u16 g6ts_pen_scale_pressure(u16 raw);

/* threshold_bits is the receiver's squared confidence threshold in binary32. */
u16 g6ts_pen_finish_pressure(u16 coarse, const struct g6ts_pen_pressure_symbols *symbols,
			     u32 threshold_bits, bool digital_only, bool window_present);

void g6ts_pen_pressure_contact(u16 coarse, const struct g6ts_pen_pressure_symbols *symbols,
			       u32 threshold_bits, bool digital_only, bool window_present,
			       u8 companion, struct g6ts_pen_pressure_result *result);

/* Decode a complete type-11 role-5 pressure window into pressure and contact state. */
int g6ts_pen_process_pressure(const struct g6ts_pen_ccp_frame *frame,
			      const struct g6ts_pen_pressure_tuning *tuning,
			      u16 previous[G6TS_PEN_BANKS],
			      struct g6ts_pen_pressure_result *result);

#endif
