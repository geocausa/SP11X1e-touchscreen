/* SPDX-License-Identifier: GPL-2.0 */
#ifndef _G6TS_PEN_MOTION_H
#define _G6TS_PEN_MOTION_H

#include <linux/types.h>

struct g6ts_pen_motion {
	s32 x;
	s32 y;
	u32 velocity_x;
	u32 velocity_y;
	u8 last_frame;
	bool anchored;
};

struct g6ts_pen_motion_tuning {
	u16 initial_radius;
	u16 base_radius;
	u32 speed_gain;		/* IEEE binary32 bits from the panel project */
};

bool g6ts_pen_motion_update(struct g6ts_pen_motion *state,
			    const struct g6ts_pen_motion_tuning *tuning,
			    bool waiting, u8 frame, s32 x, s32 y);

#endif
