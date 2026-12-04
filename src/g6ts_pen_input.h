/* SPDX-License-Identifier: GPL-2.0 */
#ifndef _G6TS_PEN_INPUT_H
#define _G6TS_PEN_INPUT_H

#include <linux/types.h>

struct input_dev;

enum g6ts_pen_flags {
	G6TS_PEN_IN_RANGE = 0x01,
	G6TS_PEN_TIP = 0x02,
	G6TS_PEN_BARREL = 0x04,
	G6TS_PEN_INVERT = 0x08,
	G6TS_PEN_ERASER = 0x10,
};

struct g6ts_pen_report {
	u32 x;
	u32 y;
	u16 pressure;
	s16 tilt_x;
	s16 tilt_y;
	u8 flags;
	u16 scan_time;
};

struct g6ts_pen_input {
	struct input_dev *dev;
	unsigned int active_tool;
};

/*
 * Configure an allocated pen device before registration. Serialize report and
 * release calls with the receiver's frame, lift, reset and suspend handling.
 */
int g6ts_pen_input_configure(struct g6ts_pen_input *pen, struct input_dev *dev,
			     int x_max, int y_max, int x_res, int y_res);
void g6ts_pen_input_report(struct g6ts_pen_input *pen,
			   const struct g6ts_pen_report *report);
void g6ts_pen_input_release(struct g6ts_pen_input *pen);

#endif
