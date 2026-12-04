/* SPDX-License-Identifier: GPL-2.0 */
#ifndef _G6TS_PEN_LIFECYCLE_H
#define _G6TS_PEN_LIFECYCLE_H

#include <linux/types.h>

enum g6ts_pen_phase {
	G6TS_PEN_WAIT,
	G6TS_PEN_HOVER,
	G6TS_PEN_INK,
	G6TS_PEN_INK_PENDING,
	G6TS_PEN_INK_TO_HOVER,
	G6TS_PEN_INK_SUSPENDED,
};

struct g6ts_pen_lifecycle {
	u32 loss_count;
	u32 suspension_count;
	enum g6ts_pen_phase phase;
};

struct g6ts_pen_lifecycle_timing {
	u8 ink_loss;
	u8 hover_loss;
	u8 alternate_loss;
	u8 suspension;
	u8 alternate_suspension;
};

struct g6ts_pen_lifecycle_sample {
	u32 receiver_mode;
	u32 proximity_mode;
	u8 role;
	u8 frame_kind;
	u8 position_state;
	u8 qualifier;
	bool alternate_timing;
	bool proximity;
	bool restrict_proximity;
	bool motion_accepted;
};

/*
 * Consume a prepared Windows-equivalent receiver sample. Return whether its
 * proximity survived the role and motion gates. The phase is updated even
 * on signal loss. The caller clears the state on transport reset.
 */
bool g6ts_pen_lifecycle_update(struct g6ts_pen_lifecycle *state,
			       const struct g6ts_pen_lifecycle_timing *timing,
			       const struct g6ts_pen_lifecycle_sample *sample);

#endif
