/* SPDX-License-Identifier: GPL-2.0 */
#ifndef _G6TS_PEN_PHYSICAL_H
#define _G6TS_PEN_PHYSICAL_H

#include "g6ts_pen_ccp.h"
#include "g6ts_pen_controls.h"

struct g6ts_pen_physical_state {
	u32 legacy_data;
	u32 legacy_slots;
	u16 word;
	u16 word_bits;
	u16 invert_data;
	u16 invert_slots;
	u8 hold_count[2];
	bool hold_confirmed;
	u8 override;
};

struct g6ts_pen_physical_sample {
	/* Powers of rows 0 through 3 after selecting the receiver's DFT bank. */
	u32 power[G6TS_PEN_PHYSICAL_BINS];
	/* Complex references at the saved position and at DFT row 0, lane 4. */
	s16 reference[2];
	s16 observed[2];
	u8 mode;
	u8 phase_gate;
	bool enabled;
};

struct g6ts_pen_physical_tuning {
	u32 minimum_relative_power;
	struct g6ts_pen_control_tuning map;
};

struct g6ts_pen_physical_result {
	u32 legacy_data;
	u8 invert;
	bool primary;
	bool secondary;
	u8 override;
};

/* The caller provides a previous detector-0 reference and the host phase gate. */
int g6ts_pen_physical_reference(const struct g6ts_pen_ccp_frame *frame, s16 reference[2]);
int g6ts_pen_physical_prepare(const struct g6ts_pen_ccp_frame *frame, const s16 reference[2],
			      u8 phase_gate, struct g6ts_pen_physical_sample *sample);

/* Clear session state while retaining the receiver's legacy word and invert fragments. */
void g6ts_pen_physical_reset(struct g6ts_pen_physical_state *state);
void g6ts_pen_physical_update(struct g6ts_pen_physical_state *state,
			      const struct g6ts_pen_physical_tuning *tuning,
			     const struct g6ts_pen_physical_sample *sample,
			     struct g6ts_pen_physical_result *result);

#endif
