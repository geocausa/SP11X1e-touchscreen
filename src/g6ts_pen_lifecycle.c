// SPDX-License-Identifier: GPL-2.0
#include "g6ts_pen_lifecycle.h"
#include "g6ts_pen_report.h"

enum g6ts_pen_position_status {
	G6TS_PEN_POSITION_HOVER = 0,
	G6TS_PEN_POSITION_INK = 1,
	G6TS_PEN_POSITION_SUSPEND = 2,
};

#define G6TS_PEN_PRESSURE_ROLE	5
#define G6TS_PEN_LIFT_ROLE	7
#define G6TS_PEN_IDLE_ROLE	8
#define G6TS_PEN_REJECTED	3

static u8 g6ts_pen_loss_limit(const struct g6ts_pen_lifecycle *state,
			      const struct g6ts_pen_lifecycle_timing *timing,
			      bool alternate_timing)
{
	if (alternate_timing)
		return timing->alternate_loss;
	if (state->phase == G6TS_PEN_HOVER || state->phase == G6TS_PEN_INK_PENDING)
		return timing->hover_loss;
	return timing->ink_loss;
}

static enum g6ts_pen_phase g6ts_pen_next_phase(struct g6ts_pen_lifecycle *state,
					       const struct g6ts_pen_lifecycle_timing *timing,
					       const struct g6ts_pen_lifecycle_sample *sample,
					       u8 qualifier)
{
	u8 position = sample->position_state;

	switch (state->phase) {
	case G6TS_PEN_WAIT:
		if (qualifier < 2)
			return position == G6TS_PEN_POSITION_INK ?
				G6TS_PEN_INK_SUSPENDED : G6TS_PEN_HOVER;
		break;
	case G6TS_PEN_HOVER:
		if (position == G6TS_PEN_POSITION_INK &&
		    (qualifier < 2 || sample->role == G6TS_PEN_PRESSURE_ROLE))
			return sample->receiver_mode ?
				G6TS_PEN_INK_PENDING : G6TS_PEN_INK_SUSPENDED;
		break;
	case G6TS_PEN_INK:
		if (position == G6TS_PEN_POSITION_HOVER)
			return G6TS_PEN_INK_TO_HOVER;
		if (position == G6TS_PEN_POSITION_SUSPEND) {
			state->suspension_count = 1;
			return G6TS_PEN_INK_SUSPENDED;
		}
		break;
	case G6TS_PEN_INK_PENDING:
	case G6TS_PEN_INK_TO_HOVER:
		if (position == G6TS_PEN_POSITION_SUSPEND) {
			state->suspension_count = 1;
			return G6TS_PEN_INK_SUSPENDED;
		}
		return position == G6TS_PEN_POSITION_HOVER ? G6TS_PEN_HOVER : G6TS_PEN_INK;
	case G6TS_PEN_INK_SUSPENDED:
		if (position == G6TS_PEN_POSITION_HOVER)
			return G6TS_PEN_HOVER;
		if (position == G6TS_PEN_POSITION_INK && sample->receiver_mode)
			return G6TS_PEN_INK;
		if (position == G6TS_PEN_POSITION_SUSPEND) {
			u8 limit = sample->alternate_timing ? timing->alternate_suspension :
								  timing->suspension;

			if (++state->suspension_count >= limit)
				return G6TS_PEN_HOVER;
		}
		break;
	}
	return state->phase;
}

static bool g6ts_pen_may_track(const struct g6ts_pen_lifecycle_sample *sample)
{
	if (!sample->proximity || sample->role == G6TS_PEN_LIFT_ROLE ||
	    sample->role == G6TS_PEN_IDLE_ROLE)
		return false;
	return !sample->restrict_proximity || sample->proximity_mode == 1 ||
	       (sample->role && sample->role != G6TS_PEN_PRESSURE_ROLE);
}

static bool g6ts_pen_lifecycle_advance(struct g6ts_pen_lifecycle *state,
				       const struct g6ts_pen_lifecycle_timing *timing,
				       const struct g6ts_pen_lifecycle_sample *sample,
				       bool present)
{
	u8 qualifier;

	if (sample->role == G6TS_PEN_LIFT_ROLE) {
		state->phase = G6TS_PEN_WAIT;
		return false;
	}
	if (sample->role == G6TS_PEN_IDLE_ROLE && state->phase == G6TS_PEN_WAIT)
		return false;

	qualifier = present ? sample->qualifier : G6TS_PEN_REJECTED;
	if (qualifier < 2) {
		state->loss_count = 0;
	} else if (state->phase != G6TS_PEN_WAIT &&
		   (sample->receiver_mode != 3 || sample->frame_kind == 6)) {
		u8 limit = g6ts_pen_loss_limit(state, timing, sample->alternate_timing);

		if (++state->loss_count == limit) {
			state->phase = G6TS_PEN_WAIT;
			return present;
		}
	}
	state->phase = g6ts_pen_next_phase(state, timing, sample, qualifier);
	return present;
}

bool g6ts_pen_lifecycle_update(struct g6ts_pen_lifecycle *state,
			       const struct g6ts_pen_lifecycle_timing *timing,
			       const struct g6ts_pen_lifecycle_sample *sample)
{
	bool present = g6ts_pen_may_track(sample) && sample->motion_accepted;

	return g6ts_pen_lifecycle_advance(state, timing, sample, present);
}

bool g6ts_pen_lifecycle_track(struct g6ts_pen_tracking *state,
			      const struct g6ts_pen_lifecycle_timing *timing,
			      const struct g6ts_pen_motion_tuning *motion,
			      const struct g6ts_pen_lifecycle_sample *sample,
			      s32 x, s32 y)
{
	bool waiting = state->lifecycle.phase == G6TS_PEN_WAIT;
	bool present;

	state->frame++;
	present = g6ts_pen_may_track(sample) &&
		  g6ts_pen_motion_update(&state->motion, motion, waiting, state->frame, x, y);
	return g6ts_pen_lifecycle_advance(&state->lifecycle, timing, sample, present);
}

bool g6ts_pen_lifecycle_queue(struct g6ts_pen_tracking *state,
			      const struct g6ts_pen_lifecycle_timing *timing,
			      const struct g6ts_pen_motion_tuning *motion,
			      const struct g6ts_pen_lifecycle_sample *sample,
			      s32 adjust_x, s32 adjust_y, struct g6ts_pen_sample *pen)
{
	enum g6ts_pen_phase old_phase = state->lifecycle.phase;
	enum g6ts_pen_phase phase;

	g6ts_pen_lifecycle_track(state, timing, motion, sample, (u32)pen->x + adjust_x,
				 (u32)pen->y + adjust_y);
	phase = state->lifecycle.phase;
	if (old_phase == G6TS_PEN_WAIT && phase == G6TS_PEN_WAIT)
		return false;

	pen->kind = phase;
	pen->button = sample->receiver_mode;
	pen->eraser_switch = sample->proximity_mode;
	switch (phase) {
	case G6TS_PEN_WAIT:
	case G6TS_PEN_HOVER:
		pen->contact_state = G6TS_PEN_POSITION_HOVER;
		break;
	case G6TS_PEN_INK_PENDING:
	case G6TS_PEN_INK_TO_HOVER:
		pen->contact_state = G6TS_PEN_POSITION_SUSPEND;
		break;
	case G6TS_PEN_INK:
	case G6TS_PEN_INK_SUSPENDED:
		pen->contact_state = sample->position_state;
		break;
	}
	return true;
}
