/* SPDX-License-Identifier: GPL-2.0 */
#ifndef _G6TS_PEN_FILTER_H
#define _G6TS_PEN_FILTER_H

#include "g6ts_pen_report.h"

#define G6TS_PEN_ANGLE_WINDOW_MAX	79
#define G6TS_PEN_PREDICT_QUEUE_MAX	12

struct g6ts_pen_filter_band {
	u32 jitter_sq;
	u32 alpha_base;
	u32 vel_denom;
};

struct g6ts_pen_filter_tuning {
	struct g6ts_pen_filter_band bands[4];
	u32 noise_alpha;
	u32 low_hover_alpha;
	u32 tilt_offset_alpha;
	u32 pressure_alpha;
	u32 ink_mode2_alpha_base;
	u32 fit_change_alpha_cap;
	u32 edge_alpha_cap;
	u16 pressure_deadband;
	u16 tilt_deadband;
	u16 azimuth_deadband;
	u16 jitter_lock_frames;
	u8 fit_change_frames;
	u8 fast_move_enable;
	u8 jitter_lock_enable;
	u8 enabled;
};

struct g6ts_pen_predictor_tuning {
	s16 entry_dist[5];
	s16 clip_outside_margin;
	u16 clip_inner_margin;
	u16 exit_margin[2];
	u16 exit_speed[2];
	u16 entry_scale;
	u8 enabled;
};

struct g6ts_pen_filter_node {
	struct g6ts_pen_sample sample;
	s32 raw_x;
	s32 raw_y;
	s32 tilt_off_x;
	s32 tilt_off_y;
	s32 fit_state[2];
	u32 snr_bits;
	u32 pos_state;
	u8 frame;
	u8 hover_band;
	u8 low_hover;
	u8 noise_mode;
	u8 tilt_off_valid;
	u8 tilt_off_hold;
	u8 tilt_off_force_reset;
	u8 fit_reset_a;
	u8 fit_reset_b;
	u8 edge_flag;
	u8 jitter_locked;
};

struct g6ts_pen_angle_entry {
	s32 value;
	u16 age;
};

struct g6ts_pen_angle_filter {
	struct g6ts_pen_angle_entry entries[G6TS_PEN_ANGLE_WINDOW_MAX];
	u64 last_unwrapped;
	u16 hold_count;
	u16 out_val;
	u8 count;
};

struct g6ts_pen_kalman_state {
	u64 x[4];
	u64 p00;
	u64 p01;
	u64 p11;
	u64 q;
	u64 r;
	u64 vel_ema;
	u64 prev_raw_x;
	u64 prev_raw_y;
	u32 conf_ema;
	u32 stage;
	u8 prev_seq;
};

struct g6ts_pen_filter_state {
	struct g6ts_pen_angle_filter tilt;
	struct g6ts_pen_angle_filter azimuth;
	struct g6ts_pen_kalman_state kalman;
	s32 prev_x;
	s32 prev_y;
	s32 prev_fit_state[2];
	s32 jl_anchor_x;
	s32 jl_anchor_y;
	s32 jl_last_x;
	s32 jl_last_y;
	u32 jl_count;
	u32 tilt_off_x;
	u32 tilt_off_y;
	u32 prev_state;
	u32 tool_mode;
	u32 ink_frame_count;
	u32 active_mode;
	u32 blend_rem;
	u16 prev_pressure;
	u8 fit_change_countdown;
	u8 prev_seq;
	s8 fast_cnt;
	u8 fast_active;
	u8 tilt_off_valid;
	u8 tilt_off_reset;
	u8 jl_locked;
};

struct g6ts_pen_predictor_state {
	struct g6ts_pen_filter_node buf[2];
	struct g6ts_pen_filter_node prev;
	struct g6ts_pen_filter_node stage1[G6TS_PEN_PREDICT_QUEUE_MAX];
	s32 prev2_x;
	s32 prev2_y;
	s32 prev2_raw_x;
	s32 prev2_raw_y;
	u32 entry_edge;
	u32 entry_scale_f32;
	s16 lookahead_dist;
	u8 prev2_seq;
	u8 settled;
	u8 looking;
	u8 oob_hold;
	u8 buf_count;
	u8 has_prev;
	u8 has_prev2;
};

void g6ts_pen_filter_reset(struct g6ts_pen_filter_state *st);
void g6ts_pen_predictor_reset(struct g6ts_pen_predictor_state *st);
u32 g6ts_pen_interp_snr(u8 t0, u32 p0, u8 t1, u32 p1, u8 t2, u32 p2,
			u8 ti, u8 anchor_count);

void g6ts_pen_filter_process(struct g6ts_pen_filter_state *st,
			     const struct g6ts_pen_filter_tuning *tuning,
			     const s32 border_offset[2],
			     u32 tool_mode,
			     struct g6ts_pen_filter_node *nodes,
			     unsigned int count);

unsigned int g6ts_pen_predictor_process(struct g6ts_pen_predictor_state *st,
					const struct g6ts_pen_predictor_tuning *tuning,
					const s32 bounds[4],
					u8 pen_type,
					const struct g6ts_pen_filter_node *in,
					unsigned int in_count,
					struct g6ts_pen_filter_node *out,
					unsigned int out_cap);

#endif
