/* SPDX-License-Identifier: GPL-2.0 */
#ifndef _G6TS_PEN_POSITION_H
#define _G6TS_PEN_POSITION_H

#include "g6ts_pen_ccp.h"

#define G6TS_PEN_EDGE_MODES	3

enum g6ts_pen_position_state {
	G6TS_PEN_POSITION_UNKNOWN	= 0,
	G6TS_PEN_POSITION_TIP		= 1,
	G6TS_PEN_POSITION_RING		= 2,
	G6TS_PEN_POSITION_LOST		= 5,
	G6TS_PEN_POSITION_FLAT_RING	= 6,
};

struct g6ts_pen_position_tuning {
	u32 upper_threshold;
	u32 lower_threshold;
	/* Binary32 encodings of the low and high edge gains for each bank. */
	u32 edge_gain[G6TS_PEN_EDGE_MODES][G6TS_PEN_BANKS][2];
	bool prefer_ring;
};

struct g6ts_pen_position_row {
	u32 measured[G6TS_PEN_ANTENNAS_PER_ROW];
	u32 corrected[G6TS_PEN_ANTENNAS_PER_ROW];
	s8 first;
	s8 peak;
};

struct g6ts_pen_position_baseline {
	u8 center;
	u8 anchor;
	u8 low;
	u8 high;
	bool secondary;
	bool flip_edges;
};

struct g6ts_pen_position {
	struct g6ts_pen_position_row primary[G6TS_PEN_BANKS];
	struct g6ts_pen_position_row secondary[G6TS_PEN_BANKS];
	s64 ring_q32[G6TS_PEN_BANKS];
	enum g6ts_pen_position_state state;
	u8 edge_mode;
	bool peaks_match;
	bool ring_valid;
};

struct g6ts_pen_ring_fit {
	s64 centroid_q32;
	s16 antenna;
	u8 center;
	bool valid;
	bool measured;
};

/*
 * Prepare a parsed position frame using the caller's local panel tuning.
 * Provisional ring coordinates use signed Q32 antenna units. Consume the
 * results only after a successful return.
 */
int g6ts_pen_prepare_position(const struct g6ts_pen_ccp_frame *frame,
			      const struct g6ts_pen_position_tuning *tuning,
			      enum g6ts_pen_ring_status ring,
			      const u8 evidence[G6TS_PEN_BANKS],
			      struct g6ts_pen_position *position);

/* Apply the baseline to a selected row and its prepared power arrays. */
int g6ts_pen_subtract_baseline(struct g6ts_pen_dft_row *row,
			       struct g6ts_pen_position_row *power,
			       const struct g6ts_pen_position_baseline *baseline);

/* Search conditioned powers when supplied and always fit the original samples. */
void g6ts_pen_fit_ring(const struct g6ts_pen_position_row *initial,
		       const struct g6ts_pen_position_row *conditioned,
		       u8 low, u8 high, bool allow_edge, struct g6ts_pen_ring_fit *fit);

/* Refit a selected ring center with the original corrected powers for tilt. */
bool g6ts_pen_refit_ring(const struct g6ts_pen_position_row *initial,
			 const struct g6ts_pen_ring_fit *fit, u8 low, u8 high, s64 *centroid);

/* The exponent and scale are local binary32 tuning encodings. */
bool g6ts_pen_fit_tip(const struct g6ts_pen_position_row *conditioned,
		      u8 center, u32 exponent_bits, s64 *centroid);
bool g6ts_pen_scale_position(s64 centroid, u32 scale_bits, u32 *logical);

#endif
