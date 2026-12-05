/* SPDX-License-Identifier: GPL-2.0 */
#ifndef _G6TS_PEN_REPORT_H
#define _G6TS_PEN_REPORT_H

#include "g6ts_pen_input.h"
#include "g6ts_pen_tilt.h"

struct g6ts_pen_sample {
	s32 x;
	s32 y;
	u32 kind;
	u32 button;
	u32 eraser_switch;
	struct g6ts_pen_tilt polar;
	u16 pressure;
	u16 scan_time;
	u8 contact_state;
	u8 status;
};

struct g6ts_pen_prepared {
	u32 x;
	u32 y;
	struct g6ts_pen_tilt polar;
	u16 pressure;
	u16 scan_time;
	u8 flags;
	u8 status;
};

struct g6ts_pen_report_state {
	struct g6ts_pen_prepared previous;
	u16 last_scan;
};

struct g6ts_pen_report_geometry {
	u32 x_max;
	u32 y_max;
	bool orient;
	bool flip_x;
	bool flip_y;
	bool swap_position;
	bool swap_tilt;
};

/* Initialise state to zero and serialize updates with the receiver's frames. */
void g6ts_pen_build_report(struct g6ts_pen_report_state *state,
			   const struct g6ts_pen_sample *sample, u8 mode,
			   const struct g6ts_pen_report_geometry *geometry,
			   struct g6ts_pen_report *report);

#endif
