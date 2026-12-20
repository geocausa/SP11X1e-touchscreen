/* SPDX-License-Identifier: GPL-2.0 */
#ifndef _G6TS_PEN_PALM_H
#define _G6TS_PEN_PALM_H

#include <linux/types.h>

#define G6TS_PEN_PALM_DEFAULT_TIMEOUT_NS	(500ULL * 1000ULL * 1000ULL)

enum g6ts_pen_palm_mode {
	G6TS_PEN_PALM_OFF		= 0,
	G6TS_PEN_PALM_RADIAL		= 1,
	G6TS_PEN_PALM_RADIAL_BORDER	= 2,
	G6TS_PEN_PALM_PROFILE		= 3,
};

struct g6ts_pen_palm_tuning {
	u16 left_span_left;
	u16 left_span_right;
	u16 right_span_left;
	u16 right_span_right;
	u16 fallback_start;
	u16 fallback_end;
	u16 cols;
	u16 rows;
	u32 pitch_mm_bits[2];
	u16 near_tip_dist_sq;
	u8 radial_enable;
	u8 border_enable;
	u8 adaptive_enable;
	bool flip_x;
	bool flip_y;
	bool swap_axes;
};

struct g6ts_pen_palm_state {
	u64 last_pen_ns;
	u64 radial_suppressed;
	u64 border_suppressed;
	u64 near_tip_suppressed;
	u32 pen_x_bits;
	u32 pen_y_bits;
	u16 azimuth_cdeg;
	u16 tilt_cdeg;
	u16 screen_angle;
	s32 delta_accum;
	s32 delta_count;
	s16 adaptive_delta;
	u8 handedness;
	bool pen_active;
	bool seen_tilt_az;
};

void g6ts_pen_palm_reset(struct g6ts_pen_palm_state *state);
s16 g6ts_pen_palm_angle(u32 blob_x_bits, u32 blob_y_bits,
			u32 pen_x_bits, u32 pen_y_bits,
			bool flip_x, bool flip_y, bool swap_axes);
bool g6ts_pen_palm_radial(struct g6ts_pen_palm_state *state,
			  const struct g6ts_pen_palm_tuning *cfg,
			  u32 blob_x_bits, u32 blob_y_bits);
bool g6ts_pen_palm_border(const struct g6ts_pen_palm_state *state,
			  const struct g6ts_pen_palm_tuning *cfg,
			  u32 blob_x_bits, u32 blob_y_bits);
s16 g6ts_pen_palm_update_adaptive(struct g6ts_pen_palm_state *state,
				  const struct g6ts_pen_palm_tuning *cfg,
				  u32 blob_x_bits, u32 blob_y_bits,
				  u16 blob_pixels, u32 frame_rate_bits);
void g6ts_pen_palm_update_pen(struct g6ts_pen_palm_state *state,
			      const struct g6ts_pen_palm_tuning *cfg,
			      u32 x_max, u32 y_max, bool in_range,
			      s32 pen_x, s32 pen_y, u16 tilt_cdeg,
			      u16 azimuth_cdeg, u64 now_ns);
bool g6ts_pen_palm_should_suppress(struct g6ts_pen_palm_state *state,
				   const struct g6ts_pen_palm_tuning *cfg,
				   u32 sensor_x_q24, u32 sensor_y_q24,
				   u64 now_ns, u64 timeout_ns,
				   enum g6ts_pen_palm_mode mode);

#endif
