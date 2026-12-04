// SPDX-License-Identifier: GPL-2.0
#include <linux/errno.h>
#include <linux/string.h>
#include <linux/unaligned.h>

#include "g6ts_pen_stream.h"

#define G6TS_STREAM_MAX_BYTES	8192
#define G6TS_STREAM_SCAN_BYTES	2
#define G6TS_CAPIMG_HEADER_SIZE	7
#define G6TS_CAPIMG_METADATA	0xff00

void g6ts_pen_stream_reset(struct g6ts_pen_stream *stream)
{
	g6ts_pen_ccp_reset(&stream->tracker);
	g6ts_pen_physical_reset(&stream->physical);
	memset(stream->evidence, 0, sizeof(stream->evidence));
	memset(stream->physical_reference, 0, sizeof(stream->physical_reference));
	memset(stream->pressure_previous, 0, sizeof(stream->pressure_previous));
	stream->last_position_scan = 0;
	stream->last_pressure_scan = 0;
	stream->last_button_scan = 0;
	stream->ring = G6TS_PEN_RING_UNKNOWN;
	stream->button = (struct g6ts_pen_button_receiver) {
		.state.code = G6TS_PEN_BUTTON_USE_PHYSICAL,
	};
	stream->physical_result = (struct g6ts_pen_physical_result){};
	stream->controls = (struct g6ts_pen_controls){};
	stream->pressure_result = (struct g6ts_pen_pressure_result){};
	stream->position_result = (struct g6ts_pen_position_result){
		.polar = {
			.tilt = G6TS_PEN_TILT_INVALID,
			.azimuth = G6TS_PEN_TILT_INVALID,
		},
	};
	memset(stream->cached_rings, 0, sizeof(stream->cached_rings));
	memset(stream->cached_secondary, 0, sizeof(stream->cached_secondary));
	stream->physical_phase_gate = 0;
}

static void g6ts_pen_stream_button(struct g6ts_pen_stream *stream,
				   const struct g6ts_pen_button_profile *profile,
				   const struct g6ts_pen_ccp_frame *frame)
{
	struct g6ts_pen_button_receiver *receiver = &stream->button;
	struct g6ts_pen_control_sample control = {
		.role = frame->chip,
		.qualifier = frame->qualifier,
		.physical_override = stream->physical_result.override == 1,
	};
	struct g6ts_pen_button_message message;
	struct g6ts_pen_button_half next;
	int ret;

	if (!profile || frame->chip != G6TS_PEN_BUTTON_ROLE)
		return;

	if (frame->qualifier > 1) {
		g6ts_pen_button_update(&receiver->state, G6TS_PEN_BUTTON_MISSING,
				       G6TS_PEN_BUTTON_RELEASE);
		message = (struct g6ts_pen_button_message){
			.code = receiver->state.code,
			.valid = true,
		};
		g6ts_pen_controls_update(&stream->controls, &profile->physical.map,
					 &control, &message);
		return;
	}
	if (!receiver->mode_known)
		return;

	ret = g6ts_pen_decode_button_half(frame, &profile->fsk, receiver->mode, &next);
	if (!receiver->expect_second) {
		receiver->first = next;
		receiver->first_ready = !ret;
		receiver->expect_second = true;
		return;
	}
	receiver->expect_second = false;
	if (!ret && receiver->first_ready) {
		g6ts_pen_decode_button(&receiver->state, &receiver->first, &next,
				       profile->one_power, profile->zero_power, &message);
		stream->button_pairs++;
		stream->button_messages += message.decoded;
		g6ts_pen_controls_update(&stream->controls, &profile->physical.map,
					 &control, &message);
	}
	receiver->first_ready = false;
}

static void g6ts_pen_stream_physical(struct g6ts_pen_stream *stream,
				     const struct g6ts_pen_button_profile *profile,
				     const struct g6ts_pen_ccp_frame *frame)
{
	struct g6ts_pen_physical_sample sample;
	struct g6ts_pen_control_sample control;
	struct g6ts_pen_button_message empty = {};

	if (!profile ||
	    g6ts_pen_physical_prepare(frame, stream->physical_reference,
				      stream->physical_phase_gate, &sample))
		return;

	g6ts_pen_physical_update(&stream->physical, &profile->physical,
				 &sample, &stream->physical_result);
	stream->physical_decoded++;
	control = (struct g6ts_pen_control_sample){
		.invert = stream->physical_result.invert,
		.role = frame->chip,
		.qualifier = frame->qualifier,
		.primary = stream->physical_result.primary,
		.secondary = stream->physical_result.secondary,
		.physical_override = stream->physical_result.override == 1,
		.legacy_tool_valid = stream->physical_result.legacy_data != 0,
	};
	g6ts_pen_controls_update(&stream->controls, &profile->physical.map,
				 &control, &empty);
}

static void g6ts_pen_stream_pressure(struct g6ts_pen_stream *stream,
				     const struct g6ts_pen_button_profile *profile,
				     const struct g6ts_pen_ccp_frame *frame)
{
	if (!profile ||
	    g6ts_pen_process_pressure(frame, &profile->pressure,
				      stream->pressure_previous, &stream->pressure_result))
		return;

	stream->pressure_decoded++;
}

static void g6ts_pen_stream_position(struct g6ts_pen_stream *stream,
				     const struct g6ts_pen_button_profile *profile,
				     const struct g6ts_pen_ccp_frame *frame)
{
	if (!profile ||
	    g6ts_pen_solve_position(frame, &profile->position, stream->ring,
				    stream->evidence, stream->cached_rings,
				    stream->cached_secondary, &stream->position_result))
		return;

	if (stream->position_result.valid)
		stream->position_decoded++;
}

static int g6ts_pen_stream_section(struct g6ts_pen_stream *stream, const u8 *data, size_t len,
				   u16 scan, const struct g6ts_pen_button_profile *profile)
{
	struct g6ts_pen_ccp_frame frame;
	int result = g6ts_pen_ccp_parse(data, len, &frame);

	if (result > G6TS_PEN_CCP_NONE && result != G6TS_PEN_CCP_LIFT) {
		if (stream->controls.phase_gate)
			stream->physical_phase_gate = 1;
		if (frame.cycle != stream->button.cycle) {
			stream->button.cycle = frame.cycle;
			stream->button.expect_second = false;
			stream->button.first_ready = false;
		}
	}

	switch (result) {
	case G6TS_PEN_CCP_CYCLE_START:
		if (!stream->button.mode_known)
			stream->button.state.code = G6TS_PEN_BUTTON_USE_PHYSICAL;
		stream->button.mode = frame.digital_receiver_mode;
		stream->button.mode_known = true;
		g6ts_pen_physical_reference(&frame, stream->physical_reference);
		if (frame.limits_present) {
			stream->ring = g6ts_pen_ccp_track(&stream->tracker, &frame, stream->evidence);
			stream->last_position_scan = scan;
			g6ts_pen_stream_position(stream, profile, &frame);
		}
		return G6TS_PEN_CCP_NONE;
	case G6TS_PEN_CCP_POSITION:
		stream->ring = g6ts_pen_ccp_track(&stream->tracker, &frame, stream->evidence);
		if (!frame.chip)
			g6ts_pen_physical_reference(&frame, stream->physical_reference);
		stream->last_position_scan = scan;
		stream->position_windows++;
		g6ts_pen_stream_position(stream, profile, &frame);
		break;
	case G6TS_PEN_CCP_PRESSURE:
		stream->last_pressure_scan = scan;
		stream->pressure_windows++;
		g6ts_pen_stream_pressure(stream, profile, &frame);
		break;
	case G6TS_PEN_CCP_PHYSICAL:
		stream->physical_windows++;
		g6ts_pen_stream_physical(stream, profile, &frame);
		break;
	case G6TS_PEN_CCP_BUTTON:
		stream->last_button_scan = scan;
		stream->button_windows++;
		g6ts_pen_stream_button(stream, profile, &frame);
		break;
	case G6TS_PEN_CCP_LIFT:
		g6ts_pen_stream_reset(stream);
		stream->lift_windows++;
		break;
	}
	return result;
}

int g6ts_pen_stream_ingest(struct g6ts_pen_stream *stream, const u8 *data, size_t len,
			   const struct g6ts_pen_button_profile *profile)
{
	struct g6ts_pen_stream staged = *stream;
	const u8 *container;
	u32 container_len, offset = G6TS_CAPIMG_HEADER_SIZE;
	int count = 0, ret = -EPROTO;
	u16 scan;

	if (len < G6TS_STREAM_SCAN_BYTES + G6TS_CAPIMG_HEADER_SIZE ||
	    len > G6TS_STREAM_MAX_BYTES) {
		ret = -EMSGSIZE;
		goto malformed;
	}
	container = data + G6TS_STREAM_SCAN_BYTES;
	container_len = get_unaligned_le32(container);
	if (container_len < G6TS_CAPIMG_HEADER_SIZE ||
	    container_len > len - G6TS_STREAM_SCAN_BYTES ||
	    get_unaligned_le16(container + 4) || container[6])
		goto malformed;
	scan = get_unaligned_le16(data);
	while (offset < container_len) {
		const u8 *section = container + offset;
		u32 section_len;

		if (container_len - offset < G6TS_CAPIMG_HEADER_SIZE)
			goto malformed;
		section_len = get_unaligned_le32(section);
		if (section_len < G6TS_CAPIMG_HEADER_SIZE || section_len > container_len - offset)
			goto malformed;
		if (get_unaligned_le16(section + 4) == G6TS_CAPIMG_METADATA) {
			const u8 *payload = section + G6TS_CAPIMG_HEADER_SIZE;
			u32 payload_len = section_len - G6TS_CAPIMG_HEADER_SIZE;
			int result;

			result = g6ts_pen_stream_section(&staged, payload, payload_len,
							 scan, profile);

			if (result < 0) {
				ret = result;
				goto malformed;
			}
			count += result != G6TS_PEN_CCP_NONE;
		}
		offset += section_len;
	}
	*stream = staged;
	return count;

malformed:
	g6ts_pen_stream_reset(stream);
	stream->malformed_reports++;
	return ret;
}
