// SPDX-License-Identifier: GPL-2.0
#include "g6ts_pen_report.h"

#define G6TS_PEN_REPORT_PRESSURE_MAX	4095
#define G6TS_PEN_SCAN_GUARD		150

static void g6ts_pen_prepare_report(struct g6ts_pen_prepared *out,
				    const struct g6ts_pen_sample *sample, u8 mode)
{
	bool contact;

	if (!sample->kind) {
		out->pressure = 0;
		out->polar = (struct g6ts_pen_tilt){};
		out->flags = 0;
		return;
	}
	out->x = sample->x < 0 ? 0 : sample->x;
	out->y = sample->y < 0 ? 0 : sample->y;
	out->scan_time = sample->scan_time;
	out->status = mode ? mode : sample->status;
	contact = sample->contact_state == 1 || (mode == 2 && sample->kind != 4);
	out->pressure = contact ? sample->pressure : 0;
	out->flags = G6TS_PEN_IN_RANGE;
	if (contact)
		out->flags |= sample->button == 3 ? G6TS_PEN_ERASER : G6TS_PEN_TIP;
	if (sample->button == 2)
		out->flags |= G6TS_PEN_BARREL;
	else if (sample->button == 3 && (sample->eraser_switch == 1 || !sample->contact_state))
		out->flags |= G6TS_PEN_INVERT;
	out->polar = (struct g6ts_pen_tilt){};
	if (sample->contact_state && sample->polar.tilt != G6TS_PEN_TILT_INVALID)
		out->polar = sample->polar;
}

void g6ts_pen_build_report(struct g6ts_pen_report_state *state,
			   const struct g6ts_pen_sample *sample, u8 mode,
			   const struct g6ts_pen_report_geometry *geometry,
			   struct g6ts_pen_report *report)
{
	struct g6ts_pen_prepared *prepared = &state->previous;
	u16 scan;
	u32 x, y;

	g6ts_pen_prepare_report(prepared, sample, mode);
	x = prepared->x;
	y = prepared->y;
	if (geometry->orient && prepared->polar.tilt != G6TS_PEN_TILT_INVALID &&
	    prepared->polar.azimuth != G6TS_PEN_TILT_INVALID) {
		if (geometry->flip_x)
			x = geometry->x_max - x;
		if (geometry->flip_y)
			y = geometry->y_max - y;
		if (geometry->swap_position) {
			u32 temporary = x;

			x = y;
			y = temporary;
		}
	}
	scan = prepared->scan_time;
	if (scan <= state->last_scan && state->last_scan - scan < G6TS_PEN_SCAN_GUARD)
		scan = state->last_scan + 1;
	state->last_scan = prepared->flags ? scan : 0;
	report->x = x;
	report->y = y;
	report->flags = prepared->flags;
	report->pressure = prepared->pressure > G6TS_PEN_REPORT_PRESSURE_MAX ?
		G6TS_PEN_REPORT_PRESSURE_MAX : prepared->pressure;
	report->scan_time = scan;
	g6ts_pen_cartesian_tilt(&prepared->polar, geometry->swap_tilt,
				&report->tilt_x, &report->tilt_y);
}
