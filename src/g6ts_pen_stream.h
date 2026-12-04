/* SPDX-License-Identifier: GPL-2.0 */
#ifndef _G6TS_PEN_STREAM_H
#define _G6TS_PEN_STREAM_H

#include "g6ts_pen_ccp.h"

struct g6ts_pen_stream {
	struct g6ts_pen_ccp_tracker tracker;
	u64 position_windows;
	u64 pressure_windows;
	u64 button_windows;
	u64 lift_windows;
	u64 malformed_reports;
	u16 last_position_scan;
	u16 last_pressure_scan;
	u16 last_button_scan;
	u8 evidence[G6TS_PEN_BANKS];
	enum g6ts_pen_ring_status ring;
};

/* Clear live state across lift, suspend and receive faults, retaining counts. */
void g6ts_pen_stream_reset(struct g6ts_pen_stream *stream);

/* Consume one Col02 report starting at its scan time, without its report ID. */
int g6ts_pen_stream_ingest(struct g6ts_pen_stream *stream, const u8 *data, size_t len);

#endif
