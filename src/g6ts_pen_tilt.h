/* SPDX-License-Identifier: GPL-2.0 */
#ifndef _G6TS_PEN_TILT_H
#define _G6TS_PEN_TILT_H

#include "g6ts_pen_position.h"

#define G6TS_PEN_TILT_INVALID	0xffff

struct g6ts_pen_tilt_tuning {
	u32 pitch_mm[G6TS_PEN_BANKS];
	u32 inverse_length;
	u32 ring_margin;
	u32 tip_margin;
	bool flip_x;
	bool flip_y;
};

struct g6ts_pen_tilt {
	u16 tilt;
	u16 azimuth;
};

struct g6ts_pen_solve_tuning {
	struct g6ts_pen_position_tuning prepare;
	struct g6ts_pen_edge_fit_tuning edge;
	struct g6ts_pen_tilt_tuning tilt;
	/* Binary32 tip exponents for mode 0 (role 0) and mode 1 (roles 1, 2). */
	u32 exponents[2][G6TS_PEN_BANKS];
	/* Binary32 logical units per antenna interval for each bank. */
	u32 scales[G6TS_PEN_BANKS];
};

struct g6ts_pen_position_result {
	s32 x;
	s32 y;
	s32 coarse_x;
	s32 coarse_y;
	struct g6ts_pen_tilt polar;
	u8 state[G6TS_PEN_BANKS];
	u8 edge_mode;
	u8 pos_state;
	bool valid;
	bool coarse_valid;
	bool ring_valid;
};

/* Offset is in signed Q32 antenna units. Tuning values are binary32 encodings. */
bool g6ts_pen_polar_angles(const s64 offset[G6TS_PEN_BANKS],
			   const struct g6ts_pen_tilt_tuning *tuning,
			   struct g6ts_pen_tilt *angles);

/* Refit both ring axes and apply the panel margins before computing angles. */
bool g6ts_pen_tilt_from_ring(const s64 tip[G6TS_PEN_BANKS], const struct g6ts_pen_ring_fit *rings,
			     const struct g6ts_pen_position_row *initial,
			     const u8 low[G6TS_PEN_BANKS],
			     const u8 high[G6TS_PEN_BANKS],
			     const struct g6ts_pen_tilt_tuning *tuning,
			     struct g6ts_pen_tilt *angles);

/*
 * Solve one parsed position window (roles 0, 1, 2) through edge mode selection,
 * tip/edge centroid fitting, logical panel scaling, ring fitting and polar tilt.
 */
int g6ts_pen_solve_position(const struct g6ts_pen_ccp_frame *frame,
			    const struct g6ts_pen_solve_tuning *tuning,
			    enum g6ts_pen_ring_status ring,
			    const u8 evidence[G6TS_PEN_BANKS],
			    struct g6ts_pen_ring_fit cached_rings[G6TS_PEN_BANKS],
			    struct g6ts_pen_position_row cached_secondary[G6TS_PEN_BANKS],
			    struct g6ts_pen_position_result *out);

void g6ts_pen_cartesian_tilt(const struct g6ts_pen_tilt *polar, bool swap, s16 *x, s16 *y);

#endif
