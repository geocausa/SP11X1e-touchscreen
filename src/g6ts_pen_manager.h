/* SPDX-License-Identifier: GPL-2.0 */
#ifndef _G6TS_PEN_MANAGER_H
#define _G6TS_PEN_MANAGER_H

#include "g6ts_pen_filter.h"
#include "g6ts_pen_lifecycle.h"
#include "g6ts_pen_report.h"

#define G6TS_PEN_FUSION_QUEUE_MAX	8
#define G6TS_PEN_SUSPEND_QUEUE_MAX	12

struct g6ts_pen_manager_tuning {
	struct g6ts_pen_lifecycle_timing lifecycle;
	struct g6ts_pen_motion_tuning motion;
	struct g6ts_pen_report_geometry report;
	struct g6ts_pen_filter_tuning filter;
	struct g6ts_pen_predictor_tuning predictor;
	s32 border_offset[2];
	s32 bounds_margin;
	u32 outer_span[2];
	u32 resolution[2];
};

struct g6ts_pen_manager_input {
	s32 x;
	s32 y;
	s32 coarse_x;
	s32 coarse_y;
	struct g6ts_pen_tilt polar;
	u32 tool;
	u32 invert;
	u16 pressure;
	u16 scan_time;
	u8 role;
	u8 frame_kind;
	u8 qualifier;
	u8 contact_state;
	u8 axis_state[2];
	u8 pos_state;
	bool valid;
	bool coarse_valid;
	bool digital_only;
	s32 fit_state[2];
	u32 snr_bits;
	u32 tool_mode;
	u8 hover_band;
	u8 pen_type;
	u8 low_hover;
	u8 noise_mode;
	u8 tilt_off_valid;
	u8 edge_flag;
};

struct g6ts_pen_fusion_node {
	struct g6ts_pen_filter_node data;
	u8 flags;
};

struct g6ts_pen_fusion_state {
	struct g6ts_pen_fusion_node queue[G6TS_PEN_FUSION_QUEUE_MAX];
	u8 queue_count;
	s32 anchor_x[2];
	s32 anchor_y[2];
	u32 anchor_snr[2];
	u8 anchor_frame[2];
	u8 anchor_valid;
	u8 anchor_stored;
	u32 prev_kind;
	u16 prev_pressure;
	u16 target_pressure;
	s16 pressure_step;
	bool pressure_need_init;
	bool pressure_need_backfill;
	bool pressure_first;
	u16 tilt_buf[4];
	u16 az_buf[4];
	u8 tilt_state;
	bool tilt_init;
};

struct g6ts_pen_suspend_queue {
	struct g6ts_pen_sample items[G6TS_PEN_SUSPEND_QUEUE_MAX];
	u8 count;
};

struct g6ts_pen_manager {
	struct g6ts_pen_tracking tracking;
	struct g6ts_pen_fusion_state fusion;
	struct g6ts_pen_filter_state filter;
	struct g6ts_pen_predictor_state predictor;
	struct g6ts_pen_suspend_queue suspend;
	struct g6ts_pen_report_state report;
	struct g6ts_pen_report last_report;
	struct g6ts_pen_filter_node work_fused[G6TS_PEN_FUSION_QUEUE_MAX];
	struct g6ts_pen_filter_node work_pred[G6TS_PEN_PREDICT_QUEUE_MAX];
	struct g6ts_pen_sample work_resolved[G6TS_PEN_SUSPEND_QUEUE_MAX];
};

void g6ts_pen_manager_reset(struct g6ts_pen_manager *mgr);

/*
 * Process one decoded receiver window through border offset, bounds validation,
 * lifecycle/motion tracking, position/pressure/tilt fusion, filtering,
 * edge prediction, suspend resolution, and report formatting.
 * Returns the number of reports written to out.
 */
unsigned int g6ts_pen_manager_step(struct g6ts_pen_manager *mgr,
				   const struct g6ts_pen_manager_tuning *tuning,
				   const struct g6ts_pen_manager_input *in,
				   struct g6ts_pen_report *out,
				   unsigned int out_cap);

#endif
