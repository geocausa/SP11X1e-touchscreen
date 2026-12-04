/* SPDX-License-Identifier: GPL-2.0 */
#ifndef _G6TS_PEN_PRESSURE_H
#define _G6TS_PEN_PRESSURE_H

#include "g6ts_pen_ccp.h"

#define G6TS_PEN_PRESSURE_INVALID	0xffff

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

/* The caller owns the two cached bank indices and clears them on lift. */
int g6ts_pen_estimate_pressure(const struct g6ts_pen_ccp_frame *frame,
			       u16 previous[G6TS_PEN_BANKS], bool digital_only,
			       struct g6ts_pen_pressure *pressure);

/* Bit 5 is the first decoded symbol and bit 0 is the last. */
u16 g6ts_pen_refine_pressure(u16 coarse, u8 word, u8 confidence,
			     bool digital_only, bool window_present);
/* Identity curve, with the invalid sentinel retained for report assembly. */
u16 g6ts_pen_scale_pressure(u16 raw);

#endif
