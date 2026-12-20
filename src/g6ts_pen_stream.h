/* SPDX-License-Identifier: GPL-2.0 */
#ifndef _G6TS_PEN_STREAM_H
#define _G6TS_PEN_STREAM_H

#include "g6ts_pen_ccp.h"
#include "g6ts_pen_controls.h"
#include "g6ts_pen_manager.h"
#include "g6ts_pen_palm.h"
#include "g6ts_pen_physical.h"
#include "g6ts_pen_pressure.h"
#include "g6ts_pen_tilt.h"

#define G6TS_PEN_STREAM_MAX_REPORTS	16

struct g6ts_pen_button_profile {
	struct g6ts_pen_button_fsk_tuning fsk;
	u16 one_power;
	u16 zero_power;
	struct g6ts_pen_physical_tuning physical;
	struct g6ts_pen_pressure_tuning pressure;
	struct g6ts_pen_solve_tuning position;
	struct g6ts_pen_manager_tuning manager;
	struct g6ts_pen_palm_tuning palm;
};

struct g6ts_pen_button_receiver {
	struct g6ts_pen_button_half first;
	struct g6ts_pen_button_state state;
	u32 cycle;
	u8 mode;
	bool mode_known;
	bool expect_second;
	bool first_ready;
};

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
	struct g6ts_pen_button_receiver button;
	u64 button_pairs;
	u64 button_messages;
	u64 physical_windows;
	u64 physical_decoded;
	u64 pressure_decoded;
	u64 position_decoded;
	struct g6ts_pen_physical_state physical;
	struct g6ts_pen_physical_result physical_result;
	struct g6ts_pen_controls controls;
	struct g6ts_pen_pressure_result pressure_result;
	struct g6ts_pen_position_result position_result;
	struct g6ts_pen_ring_fit cached_rings[G6TS_PEN_BANKS];
	struct g6ts_pen_position_row cached_secondary[G6TS_PEN_BANKS];
	u16 pressure_previous[G6TS_PEN_BANKS];
	s16 physical_reference[2];
	u8 physical_phase_gate;
	struct g6ts_pen_manager manager;
	struct g6ts_pen_report reports[G6TS_PEN_STREAM_MAX_REPORTS];
	u8 report_count;
	u64 reports_emitted;
	struct g6ts_pen_downlink_state downlink;
};

/* Clear live state across lift, suspend and receive faults, retaining counts. */
void g6ts_pen_stream_reset(struct g6ts_pen_stream *stream);

/* Consume one Col02 report starting at its scan time, without its report ID. */
int g6ts_pen_stream_ingest(struct g6ts_pen_stream *stream, const u8 *data, size_t len,
			   const struct g6ts_pen_button_profile *profile);

#endif
