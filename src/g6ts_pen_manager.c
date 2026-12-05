// SPDX-License-Identifier: GPL-2.0
#include <linux/bitops.h>
#include <linux/math64.h>
#include <linux/string.h>

#include "g6ts_pen_manager.h"

#define G6TS_PEN_ROLE_PRESSURE		5
#define G6TS_PEN_ROLE_LIFT		7
#define G6TS_PEN_ROLE_IDLE		8

#define G6TS_PEN_NODE_HAS_POS		BIT(0)
#define G6TS_PEN_NODE_HAS_PRS		BIT(1)
#define G6TS_PEN_NODE_HAS_TOOL		BIT(2)
#define G6TS_PEN_NODE_HAS_TILT		BIT(3)
#define G6TS_PEN_NODE_HAS_CS		BIT(4)

#define G6TS_PEN_PRESSURE_DROP_LIMIT	300
#define G6TS_PEN_FUSION_TRIM_LIMIT	4
#define G6TS_PEN_ANGLE_HALF_TURN	20000
#define G6TS_PEN_ANGLE_FULL_TURN	36000

static void g6ts_pen_fusion_clear_tilt(struct g6ts_pen_fusion_state *f)
{
	unsigned int i;

	for (i = 0; i < 4; i++) {
		f->tilt_buf[i] = G6TS_PEN_TILT_INVALID;
		f->az_buf[i] = G6TS_PEN_TILT_INVALID;
	}
	f->tilt_state = 0;
	f->tilt_init = true;
}

static void g6ts_pen_fusion_reset_session(struct g6ts_pen_fusion_state *f)
{
	f->queue_count = 0;
	f->anchor_valid = 0;
	f->prev_pressure = 0;
	f->target_pressure = 0;
	f->pressure_step = 0;
	f->pressure_need_init = false;
	f->pressure_need_backfill = false;
	f->pressure_first = false;
	g6ts_pen_fusion_clear_tilt(f);
}

void g6ts_pen_manager_reset(struct g6ts_pen_manager *mgr)
{
	memset(mgr, 0, sizeof(*mgr));
	g6ts_pen_fusion_clear_tilt(&mgr->fusion);
	g6ts_pen_filter_reset(&mgr->filter);
	g6ts_pen_predictor_reset(&mgr->predictor);
}

static u16 g6ts_pen_tilt_filter_step(u16 buf[4], u16 in)
{
	u16 out = buf[0];

	if (in == G6TS_PEN_TILT_INVALID) {
		if (buf[1] == G6TS_PEN_TILT_INVALID)
			return out;
		buf[0] = buf[1];
		buf[1] = buf[2];
		buf[2] = buf[3];
		buf[3] = G6TS_PEN_TILT_INVALID;
		return out;
	}
	if (out == G6TS_PEN_TILT_INVALID) {
		buf[0] = in;
		buf[1] = in;
		buf[2] = in;
		buf[3] = in;
		return in;
	}
	if (buf[3] == G6TS_PEN_TILT_INVALID) {
		unsigned int k;
		s32 prev, diff, step;

		for (k = 1; k < 4; k++) {
			if (buf[k] == G6TS_PEN_TILT_INVALID)
				break;
		}
		prev = buf[k - 1];
		diff = (s32)in - prev;
		if (diff > G6TS_PEN_ANGLE_HALF_TURN)
			diff -= G6TS_PEN_ANGLE_FULL_TURN;
		else if (diff < -G6TS_PEN_ANGLE_HALF_TURN)
			diff += G6TS_PEN_ANGLE_FULL_TURN;
		step = diff / (s32)(5 - k);
		for (; k < 4; k++) {
			prev += step;
			if (prev > G6TS_PEN_ANGLE_FULL_TURN)
				prev -= G6TS_PEN_ANGLE_FULL_TURN;
			else if (prev < 0)
				prev += G6TS_PEN_ANGLE_FULL_TURN;
			buf[k] = (u16)prev;
		}
		out = buf[0];
	}
	buf[0] = buf[1];
	buf[1] = buf[2];
	buf[2] = buf[3];
	buf[3] = in;
	return out;
}

static void g6ts_pen_pressure_step_node(struct g6ts_pen_fusion_state *f,
					struct g6ts_pen_fusion_node *node,
					bool bypass_drop)
{
	if (node->flags & G6TS_PEN_NODE_HAS_PRS) {
		if (!bypass_drop && !f->pressure_first &&
		    (s16)((s32)(s16)f->target_pressure - (s32)node->data.sample.pressure) >
		    G6TS_PEN_PRESSURE_DROP_LIMIT) {
			f->pressure_need_backfill = true;
			node->flags &= ~G6TS_PEN_NODE_HAS_PRS;
			f->prev_pressure = node->data.sample.pressure;
			f->pressure_first = false;
			return;
		}
		f->prev_pressure = f->target_pressure;
		f->target_pressure = node->data.sample.pressure;
		f->pressure_first = false;
		f->pressure_step = (s16)(((s32)(s16)f->target_pressure -
					  (s32)(s16)f->prev_pressure) >> 2);
		node->data.sample.pressure = f->prev_pressure;
		return;
	}

	if ((f->pressure_step < 0 && f->prev_pressure > f->target_pressure) ||
	    (f->pressure_step > 0 && f->prev_pressure < f->target_pressure))
		f->prev_pressure = (u16)(f->prev_pressure + f->pressure_step);
	node->flags |= G6TS_PEN_NODE_HAS_PRS;
	node->data.sample.pressure = f->prev_pressure;
}

static void g6ts_pen_fusion_pressure(struct g6ts_pen_fusion_state *f,
				     struct g6ts_pen_fusion_node *node)
{
	unsigned int i;

	if (f->prev_kind == G6TS_PEN_HOVER) {
		if (!(node->flags & G6TS_PEN_NODE_HAS_PRS)) {
			f->pressure_need_init = true;
			return;
		}
		f->pressure_need_init = false;
		f->pressure_step = 0;
		f->pressure_first = true;
		f->target_pressure = node->data.sample.pressure;
		f->prev_pressure = node->data.sample.pressure;
		return;
	}

	if (f->pressure_need_init) {
		u16 target, start;

		if (!(node->flags & G6TS_PEN_NODE_HAS_PRS))
			return;
		target = node->data.sample.pressure;
		start = (u16)(((s32)target * 9) / 10);
		f->target_pressure = target;
		f->prev_pressure = start;
		if (f->queue_count) {
			f->pressure_step = (s16)(((s32)target - (s32)start) /
						 (s32)f->queue_count);
			for (i = 0; i < f->queue_count; i++) {
				if (f->queue[i].flags & G6TS_PEN_NODE_HAS_PRS)
					break;
				f->queue[i].flags |= G6TS_PEN_NODE_HAS_PRS;
				f->queue[i].data.sample.pressure = f->prev_pressure;
				f->prev_pressure = (u16)(f->prev_pressure + f->pressure_step);
			}
		}
		f->pressure_step = 0;
		f->pressure_need_init = false;
		f->prev_pressure = f->target_pressure;
		return;
	}

	if (f->pressure_need_backfill) {
		bool started = false;

		if (!(node->flags & G6TS_PEN_NODE_HAS_PRS))
			return;
		f->pressure_need_backfill = false;
		for (i = 0; i < f->queue_count; i++) {
			struct g6ts_pen_fusion_node *q = &f->queue[i];

			if (!started) {
				if (q->data.sample.kind == G6TS_PEN_HOVER ||
				    (q->flags & G6TS_PEN_NODE_HAS_PRS))
					continue;
				q->flags |= G6TS_PEN_NODE_HAS_PRS;
				q->data.sample.pressure = f->prev_pressure;
				started = true;
			}
			g6ts_pen_pressure_step_node(f, q, true);
		}
	}

	g6ts_pen_pressure_step_node(f, node, false);
}

static s32 g6ts_pen_interp_axis(u8 t0, s32 p0, u8 t1, s32 p1, u8 t2, s32 p2,
				u8 ti, u8 anchor_count)
{
	s64 dt1, dt2, dti, diff, u;

	if (p1 == p2)
		return p2;

	if (anchor_count >= 2) {
		dt1 = (u8)(t1 - t0);
		dt2 = (u8)(t2 - t0);
		dti = (u8)(ti - t0);
		diff = dt1 - dt2;
		u = dti - dt2;
		if (dt1 && dt2 && diff) {
			s64 m12 = dt1 * dt2;
			s64 prod = dt2 * diff * dt1;
			s64 den2 = -2 * prod * diff;
			s64 a1 = (s64)(p0 - p1) * dt2;
			s64 a2 = (s64)(p2 - p0) * dt1;
			s64 t_mid = (2LL * p0 + p1 - 3LL * p2) * m12;
			s64 num1 = t_mid + dt1 * a2 - dt2 * a1;
			s64 num2 = a1 + a2;
			s64 num_tot = (s64)p2 * den2 + u * (-num1 * diff) +
				      u * u * u * num2;

			return (s32)div64_s64(num_tot, den2);
		}
	}

	dt2 = (u8)(t2 - t1);
	dti = (u8)(ti - t1);
	if (!dt2)
		return p2;
	return p1 + (s32)div64_s64((s64)(p2 - p1) * dti, dt2);
}

static void g6ts_pen_fusion_pop_front(struct g6ts_pen_fusion_state *f,
				      struct g6ts_pen_fusion_node *out)
{
	if (out)
		*out = f->queue[0];
	f->queue_count--;
	if (f->queue_count)
		memmove(&f->queue[0], &f->queue[1],
			f->queue_count * sizeof(f->queue[0]));
}

static void g6ts_pen_fusion_push(struct g6ts_pen_fusion_state *f,
				 const struct g6ts_pen_fusion_node *node)
{
	if (f->queue_count >= G6TS_PEN_FUSION_QUEUE_MAX)
		g6ts_pen_fusion_pop_front(f, NULL);
	f->queue[f->queue_count++] = *node;
}

static unsigned int g6ts_pen_suspend_resolve(struct g6ts_pen_suspend_queue *sq,
					     const struct g6ts_pen_filter_node *in,
					     unsigned int in_count,
					     struct g6ts_pen_sample *resolved,
					     unsigned int cap)
{
	unsigned int i, emit = 0;
	int first_susp = -1;

	for (i = 0; i < in_count; i++) {
		if (sq->count >= G6TS_PEN_SUSPEND_QUEUE_MAX) {
			memmove(&sq->items[0], &sq->items[1],
				(sq->count - 1) * sizeof(sq->items[0]));
			sq->count--;
		}
		sq->items[sq->count++] = in[i].sample;
	}
	if (!sq->count)
		return 0;

	for (i = 0; i < sq->count; i++) {
		if (!sq->items[i].kind && sq->items[i].contact_state == 2)
			sq->items[i].contact_state = 1;
		if (sq->items[i].contact_state == 2) {
			if (first_susp < 0)
				first_susp = (int)i;
		} else if (first_susp >= 0) {
			unsigned int j;

			for (j = (unsigned int)first_susp; j < i; j++)
				sq->items[j].contact_state = sq->items[i].contact_state;
			first_susp = -1;
		}
	}

	if (sq->items[0].contact_state == 2)
		return 0;

	emit = first_susp < 0 ? sq->count : (unsigned int)first_susp;
	for (i = 0; i < emit && i < cap; i++)
		resolved[i] = sq->items[i];

	if (emit < sq->count) {
		memmove(&sq->items[0], &sq->items[emit],
			(sq->count - emit) * sizeof(sq->items[0]));
		sq->count -= emit;
	} else {
		sq->count = 0;
	}
	return emit < cap ? emit : cap;
}

static unsigned int g6ts_pen_fusion_step(struct g6ts_pen_fusion_state *f,
					 struct g6ts_pen_fusion_node *node,
					 struct g6ts_pen_filter_node *emitted,
					 unsigned int cap)
{
	unsigned int i, count = 0;
	u32 kind = node->data.sample.kind;

	if (kind == G6TS_PEN_WAIT) {
		g6ts_pen_fusion_reset_session(f);
		f->prev_kind = G6TS_PEN_WAIT;
		if (count < cap)
			emitted[count++] = node->data;
		return count;
	}

	if (kind == G6TS_PEN_HOVER) {
		if (f->prev_kind != G6TS_PEN_HOVER)
			g6ts_pen_fusion_reset_session(f);
		node->data.sample.polar.tilt = G6TS_PEN_TILT_INVALID;
		node->data.sample.polar.azimuth = G6TS_PEN_TILT_INVALID;
	} else {
		if (f->prev_kind == G6TS_PEN_HOVER)
			f->anchor_valid = 0;
		g6ts_pen_fusion_pressure(f, node);
		if (node->data.sample.button == 3) {
			f->tilt_state = 2;
		} else if (f->tilt_state == 2 &&
			   node->data.sample.polar.tilt != G6TS_PEN_TILT_INVALID &&
			   node->data.sample.polar.azimuth != G6TS_PEN_TILT_INVALID) {
			f->tilt_state = 0;
		}
		if (f->tilt_state == 2) {
			node->data.sample.polar.tilt = 0;
			node->data.sample.polar.azimuth = 0;
		} else {
			if (f->tilt_init && node->data.sample.polar.tilt != G6TS_PEN_TILT_INVALID &&
			    node->data.sample.polar.azimuth != G6TS_PEN_TILT_INVALID) {
				f->tilt_init = false;
				for (i = 0; i < 4; i++) {
					f->tilt_buf[i] = node->data.sample.polar.tilt;
					f->az_buf[i] = node->data.sample.polar.azimuth;
				}
			}
			node->data.sample.polar.tilt =
				g6ts_pen_tilt_filter_step(f->tilt_buf, node->data.sample.polar.tilt);
			node->data.sample.polar.azimuth =
				g6ts_pen_tilt_filter_step(f->az_buf, node->data.sample.polar.azimuth);
		}
	}

	if (node->flags & G6TS_PEN_NODE_HAS_TOOL) {
		for (i = 0; i < f->queue_count; i++) {
			if (f->queue[i].flags & G6TS_PEN_NODE_HAS_TOOL)
				break;
			f->queue[i].data.sample.button = node->data.sample.button;
			f->queue[i].data.sample.eraser_switch = node->data.sample.eraser_switch;
			f->queue[i].flags |= G6TS_PEN_NODE_HAS_TOOL;
		}
	}

	if (!(node->flags & G6TS_PEN_NODE_HAS_POS)) {
		if (f->anchor_valid >= 2)
			g6ts_pen_fusion_push(f, node);
	} else {
		for (i = 0; i < f->queue_count; i++) {
			struct g6ts_pen_fusion_node *q = &f->queue[i];

			if (q->flags & G6TS_PEN_NODE_HAS_POS)
				continue;
			if (f->anchor_stored) {
				q->data.sample.x = g6ts_pen_interp_axis(
					f->anchor_frame[1], f->anchor_x[1],
					f->anchor_frame[0], f->anchor_x[0],
					node->data.frame, node->data.sample.x,
					q->data.frame, f->anchor_stored);
				q->data.sample.y = g6ts_pen_interp_axis(
					f->anchor_frame[1], f->anchor_y[1],
					f->anchor_frame[0], f->anchor_y[0],
					node->data.frame, node->data.sample.y,
					q->data.frame, f->anchor_stored);
				q->data.snr_bits = g6ts_pen_interp_snr(
					f->anchor_frame[1], f->anchor_snr[1],
					f->anchor_frame[0], f->anchor_snr[0],
					node->data.frame, node->data.snr_bits,
					q->data.frame, f->anchor_stored);
			} else {
				q->data.sample.x = node->data.sample.x;
				q->data.sample.y = node->data.sample.y;
				q->data.snr_bits = node->data.snr_bits;
			}
			q->data.fit_state[0] = node->data.fit_state[0];
			q->data.fit_state[1] = node->data.fit_state[1];
			q->flags |= G6TS_PEN_NODE_HAS_POS;
		}
		g6ts_pen_fusion_push(f, node);
		if (f->anchor_valid) {
			f->anchor_x[1] = f->anchor_x[0];
			f->anchor_y[1] = f->anchor_y[0];
			f->anchor_snr[1] = f->anchor_snr[0];
			f->anchor_frame[1] = f->anchor_frame[0];
		}
		f->anchor_x[0] = node->data.sample.x;
		f->anchor_y[0] = node->data.sample.y;
		f->anchor_snr[0] = node->data.snr_bits;
		f->anchor_frame[0] = node->data.frame;
		if (f->anchor_valid < 2)
			f->anchor_valid++;
		if (f->anchor_stored < 2)
			f->anchor_stored++;
	}

	while (f->queue_count) {
		struct g6ts_pen_fusion_node *head = &f->queue[0];
		bool ready;

		if (!(head->flags & G6TS_PEN_NODE_HAS_POS))
			break;
		ready = head->data.sample.kind == G6TS_PEN_HOVER ||
			((head->flags & G6TS_PEN_NODE_HAS_TOOL) &&
			 (head->flags & G6TS_PEN_NODE_HAS_PRS));
		if (!ready)
			break;
		if (count < cap)
			emitted[count++] = head->data;
		g6ts_pen_fusion_pop_front(f, NULL);
	}

	while (f->queue_count > G6TS_PEN_FUSION_TRIM_LIMIT)
		g6ts_pen_fusion_pop_front(f, NULL);

	f->prev_kind = kind;
	return count;
}

static void g6ts_pen_normalize_report(const struct g6ts_pen_manager_tuning *tuning,
				      struct g6ts_pen_report *rep)
{
	u32 x_max = tuning->report.x_max;
	u32 y_max = tuning->report.y_max;
	u32 ox = tuning->outer_span[0];
	u32 oy = tuning->outer_span[1];

	if (ox && ox != x_max)
		rep->x = (u32)div64_u64((u64)rep->x * x_max + (ox >> 1), ox);
	if (oy && oy != y_max)
		rep->y = (u32)div64_u64((u64)rep->y * y_max + (oy >> 1), oy);
	if (rep->x > x_max)
		rep->x = x_max;
	if (rep->y > y_max)
		rep->y = y_max;
}

static void g6ts_pen_emit_report_entry(struct g6ts_pen_manager *mgr,
				       const struct g6ts_pen_manager_tuning *tuning,
				       const struct g6ts_pen_sample *sample,
				       struct g6ts_pen_report *out,
				       unsigned int out_cap,
				       unsigned int *written)
{
	struct g6ts_pen_report rep;
	u8 prev_flags = mgr->last_report.flags;
	bool prev_contact = !!(prev_flags & (G6TS_PEN_TIP | G6TS_PEN_ERASER));
	bool prev_invert = !!(prev_flags & (G6TS_PEN_INVERT | G6TS_PEN_ERASER));
	bool cur_contact = sample->contact_state == 1 && sample->kind != 0;
	bool cur_invert = sample->button == 3;
	unsigned int start = *written;

	if (sample->contact_state == 2)
		return;
	if (!prev_flags && !sample->kind)
		return;
	if (sample->contact_state != 1 && sample->kind > G6TS_PEN_HOVER)
		return;

	if (!cur_contact) {
		if (prev_contact && *written < out_cap) {
			rep = mgr->last_report;
			rep.pressure = 0;
			rep.tilt_x = 0;
			rep.tilt_y = 0;
			rep.flags = (prev_flags & ~(G6TS_PEN_TIP | G6TS_PEN_ERASER)) |
				    (prev_invert ? G6TS_PEN_INVERT : 0);
			rep.scan_time = sample->scan_time;
			out[(*written)++] = rep;
		}
		if (cur_invert != prev_invert) {
			if (prev_flags && *written < out_cap) {
				rep = mgr->last_report;
				rep.pressure = 0;
				rep.tilt_x = 0;
				rep.tilt_y = 0;
				rep.flags = 0;
				rep.scan_time = sample->scan_time;
				out[(*written)++] = rep;
			}
		}
	} else if (!prev_contact && cur_invert == prev_invert) {
		if (*written < out_cap) {
			struct g6ts_pen_sample hover = *sample;

			hover.contact_state = 0;
			g6ts_pen_build_report(&mgr->report, &hover, 0,
					      &tuning->report, &out[(*written)++]);
		}
	} else if (cur_invert != prev_invert) {
		if (prev_contact && *written < out_cap) {
			rep = mgr->last_report;
			rep.pressure = 0;
			rep.tilt_x = 0;
			rep.tilt_y = 0;
			rep.flags = prev_flags & ~(G6TS_PEN_TIP | G6TS_PEN_ERASER);
			rep.scan_time = sample->scan_time;
			out[(*written)++] = rep;
		}
		if (prev_flags && *written < out_cap) {
			rep = mgr->last_report;
			rep.pressure = 0;
			rep.tilt_x = 0;
			rep.tilt_y = 0;
			rep.flags = 0;
			rep.scan_time = sample->scan_time;
			out[(*written)++] = rep;
		}
		if (*written < out_cap) {
			struct g6ts_pen_sample hover = *sample;

			hover.contact_state = 0;
			g6ts_pen_build_report(&mgr->report, &hover, 0,
					      &tuning->report, &out[(*written)++]);
		}
	}

	if (*written < out_cap) {
		g6ts_pen_build_report(&mgr->report, sample, 0, &tuning->report, &rep);
		out[(*written)++] = rep;
		mgr->last_report = rep;
	}

	for (; start < *written; start++)
		g6ts_pen_normalize_report(tuning, &out[start]);
}

unsigned int g6ts_pen_manager_step(struct g6ts_pen_manager *mgr,
				   const struct g6ts_pen_manager_tuning *tuning,
				   const struct g6ts_pen_manager_input *in,
				   struct g6ts_pen_report *out,
				   unsigned int out_cap)
{
	enum g6ts_pen_phase old_phase = mgr->tracking.lifecycle.phase;
	enum g6ts_pen_phase phase;
	struct g6ts_pen_lifecycle_sample ls = {};
	struct g6ts_pen_fusion_node node = {};
	const struct g6ts_pen_filter_node *post_nodes;
	bool use_standard, proximity = false, has_pos;
	u8 qualifier = in->qualifier;
	u8 pos_st = in->contact_state;
	s32 x = -1, y = -1;
	s32 bounds[4];
	unsigned int fused_n, post_n, resolved_n, i, written = 0;

	use_standard = in->contact_state == 1 || in->pos_state == 1 ||
		       old_phase == G6TS_PEN_INK ||
		       old_phase == G6TS_PEN_INK_PENDING ||
		       old_phase == G6TS_PEN_INK_SUSPENDED;

	if (in->qualifier < 2 && in->role != G6TS_PEN_ROLE_PRESSURE &&
	    in->role != G6TS_PEN_ROLE_LIFT && in->role != G6TS_PEN_ROLE_IDLE) {
		if (use_standard) {
			if (in->valid && in->axis_state[0] < 5) {
				x = in->x + tuning->border_offset[0];
				y = in->y + tuning->border_offset[1];
				proximity = true;
			}
		} else if (in->coarse_valid && in->axis_state[0] != 6) {
			x = in->coarse_x + tuning->border_offset[0];
			y = in->coarse_y + tuning->border_offset[1];
			proximity = true;
		}
	}

	if (proximity &&
	    (x < -tuning->bounds_margin ||
	     x > (s32)tuning->report.x_max + tuning->bounds_margin ||
	     y < -tuning->bounds_margin ||
	     y > (s32)tuning->report.y_max + tuning->bounds_margin)) {
		proximity = false;
		qualifier = 3;
		pos_st = 2;
	}

	ls.receiver_mode = in->tool;
	ls.proximity_mode = in->invert;
	ls.role = in->role;
	ls.frame_kind = in->frame_kind;
	ls.position_state = pos_st;
	ls.qualifier = qualifier;
	ls.proximity = proximity;

	has_pos = g6ts_pen_lifecycle_track(&mgr->tracking, &tuning->lifecycle,
					   &tuning->motion, &ls, x, y);
	phase = mgr->tracking.lifecycle.phase;
	if (old_phase == G6TS_PEN_WAIT && phase == G6TS_PEN_WAIT)
		return 0;

	node.data.sample.x = x;
	node.data.sample.y = y;
	node.data.sample.kind = phase;
	node.data.sample.button = ls.receiver_mode;
	node.data.sample.eraser_switch = ls.proximity_mode;
	node.data.sample.polar = in->polar;
	node.data.sample.pressure = in->pressure;
	node.data.sample.scan_time = in->scan_time;
	node.data.frame = mgr->tracking.frame;
	node.data.raw_x = x;
	node.data.raw_y = y;
	node.data.fit_state[0] = in->fit_state[0];
	node.data.fit_state[1] = in->fit_state[1];
	node.data.snr_bits = in->snr_bits;
	node.data.pos_state = in->pos_state;
	node.data.hover_band = in->hover_band;
	node.data.low_hover = in->low_hover;
	node.data.noise_mode = in->noise_mode;
	node.data.tilt_off_valid = in->tilt_off_valid;
	node.data.edge_flag = in->edge_flag;

	switch (phase) {
	case G6TS_PEN_WAIT:
	case G6TS_PEN_HOVER:
		node.data.sample.contact_state = 0;
		break;
	case G6TS_PEN_INK_PENDING:
	case G6TS_PEN_INK_TO_HOVER:
		node.data.sample.contact_state = 2;
		break;
	case G6TS_PEN_INK:
	case G6TS_PEN_INK_SUSPENDED:
		node.data.sample.contact_state = ls.position_state;
		break;
	}

	if (has_pos && in->role != G6TS_PEN_ROLE_IDLE)
		node.flags |= G6TS_PEN_NODE_HAS_POS;
	if (in->role == G6TS_PEN_ROLE_PRESSURE &&
	    (qualifier < 2 || in->digital_only) &&
	    in->pressure >= 1 && in->pressure <= 4096)
		node.flags |= G6TS_PEN_NODE_HAS_PRS;
	if (ls.receiver_mode)
		node.flags |= G6TS_PEN_NODE_HAS_TOOL;
	if (in->polar.tilt != G6TS_PEN_TILT_INVALID)
		node.flags |= G6TS_PEN_NODE_HAS_TILT;
	if (pos_st != 2)
		node.flags |= G6TS_PEN_NODE_HAS_CS;

	fused_n = g6ts_pen_fusion_step(&mgr->fusion, &node, mgr->work_fused,
				       G6TS_PEN_FUSION_QUEUE_MAX);
	if (fused_n) {
		if (tuning->filter.enabled)
			g6ts_pen_filter_process(&mgr->filter, &tuning->filter,
						tuning->border_offset,
						in->tool_mode,
						mgr->work_fused, fused_n);

		if (tuning->predictor.enabled) {
			bounds[0] = 0;
			bounds[1] = (s32)tuning->report.x_max;
			bounds[2] = 0;
			bounds[3] = (s32)tuning->report.y_max;
			post_n = g6ts_pen_predictor_process(
				&mgr->predictor, &tuning->predictor, bounds,
				in->pen_type, mgr->work_fused, fused_n,
				mgr->work_pred, G6TS_PEN_PREDICT_QUEUE_MAX);
			post_nodes = mgr->work_pred;
		} else {
			post_n = fused_n;
			post_nodes = mgr->work_fused;
		}

		if (post_n) {
			resolved_n = g6ts_pen_suspend_resolve(
				&mgr->suspend, post_nodes, post_n,
				mgr->work_resolved, G6TS_PEN_SUSPEND_QUEUE_MAX);
			for (i = 0; i < resolved_n && written < out_cap; i++)
				g6ts_pen_emit_report_entry(mgr, tuning,
							   &mgr->work_resolved[i],
							   out, out_cap, &written);
		}
	}

	if (phase == G6TS_PEN_WAIT && old_phase != G6TS_PEN_WAIT) {
		g6ts_pen_filter_reset(&mgr->filter);
		g6ts_pen_predictor_reset(&mgr->predictor);
	}

	return written;
}
