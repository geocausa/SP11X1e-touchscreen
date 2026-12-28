// SPDX-License-Identifier: GPL-2.0
#include <linux/errno.h>
#include <linux/input.h>
#include <linux/minmax.h>

#include "g6ts_pen_input.h"

#define G6TS_PEN_MAX_PRESSURE	4095
#define G6TS_PEN_MAX_TILT	9000
#define G6TS_PEN_TILT_RES	5730

int g6ts_pen_input_configure(struct g6ts_pen_input *pen, struct input_dev *dev,
			     int x_max, int y_max, int x_res, int y_res)
{
	if (x_max <= 0 || y_max <= 0 || x_res <= 0 || y_res <= 0)
		return -EINVAL;

	input_alloc_absinfo(dev);
	if (!dev->absinfo)
		return -ENOMEM;

	__set_bit(INPUT_PROP_DIRECT, dev->propbit);
	input_set_capability(dev, EV_KEY, BTN_TOUCH);
	input_set_capability(dev, EV_KEY, BTN_STYLUS);
	input_set_capability(dev, EV_KEY, BTN_TOOL_PEN);
	input_set_capability(dev, EV_KEY, BTN_TOOL_RUBBER);
	input_set_abs_params(dev, ABS_X, 0, x_max, 0, 0);
	input_set_abs_params(dev, ABS_Y, 0, y_max, 0, 0);
	input_set_abs_params(dev, ABS_PRESSURE, 0, G6TS_PEN_MAX_PRESSURE, 0, 0);
	input_set_abs_params(dev, ABS_TILT_X, -G6TS_PEN_MAX_TILT,
			     G6TS_PEN_MAX_TILT, 0, 0);
	input_set_abs_params(dev, ABS_TILT_Y, -G6TS_PEN_MAX_TILT,
			     G6TS_PEN_MAX_TILT, 0, 0);
	input_abs_set_res(dev, ABS_X, x_res);
	input_abs_set_res(dev, ABS_Y, y_res);
	input_abs_set_res(dev, ABS_TILT_X, G6TS_PEN_TILT_RES);
	input_abs_set_res(dev, ABS_TILT_Y, G6TS_PEN_TILT_RES);
	pen->dev = dev;
	pen->active_tool = 0;
	return 0;
}

void g6ts_pen_input_release(struct g6ts_pen_input *pen)
{
	struct input_dev *dev = pen->dev;

	if (!pen->active_tool)
		return;

	input_report_key(dev, BTN_TOUCH, 0);
	input_report_key(dev, BTN_STYLUS, 0);
	input_report_abs(dev, ABS_PRESSURE, 0);
	input_report_abs(dev, ABS_TILT_X, 0);
	input_report_abs(dev, ABS_TILT_Y, 0);
	input_report_key(dev, pen->active_tool, 0);
	input_sync(dev);
	pen->active_tool = 0;
}

void g6ts_pen_input_report(struct g6ts_pen_input *pen,
			   const struct g6ts_pen_report *report)
{
	struct input_dev *dev = pen->dev;
	unsigned int tool;
	bool contact;
	int pressure, tilt_x, tilt_y;
	u32 x, y;

	if (!(report->flags & G6TS_PEN_IN_RANGE)) {
		g6ts_pen_input_release(pen);
		return;
	}

	tool = report->flags & (G6TS_PEN_INVERT | G6TS_PEN_ERASER) ?
		BTN_TOOL_RUBBER : BTN_TOOL_PEN;
	if (pen->active_tool != tool)
		g6ts_pen_input_release(pen);

	contact = report->flags & (G6TS_PEN_TIP | G6TS_PEN_ERASER);
	x = min_t(u32, report->x, input_abs_get_max(dev, ABS_X));
	y = min_t(u32, report->y, input_abs_get_max(dev, ABS_Y));
	pressure = contact ?
		min_t(int, report->pressure, G6TS_PEN_MAX_PRESSURE) : 0;
	tilt_x = clamp_t(int, report->tilt_x, -G6TS_PEN_MAX_TILT,
			 G6TS_PEN_MAX_TILT);
	tilt_y = clamp_t(int, report->tilt_y, -G6TS_PEN_MAX_TILT,
			 G6TS_PEN_MAX_TILT);

	input_report_key(dev, BTN_TOUCH, contact);
	input_report_key(dev, tool, 1);
	input_report_key(dev, BTN_STYLUS, !!(report->flags & G6TS_PEN_BARREL));
	input_report_abs(dev, ABS_X, x);
	input_report_abs(dev, ABS_Y, y);
	input_report_abs(dev, ABS_PRESSURE, pressure);
	input_report_abs(dev, ABS_TILT_X, tilt_x);
	input_report_abs(dev, ABS_TILT_Y, tilt_y);
	input_sync(dev);
	pen->active_tool = tool;
}
