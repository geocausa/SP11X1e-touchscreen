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
	memset(stream->evidence, 0, sizeof(stream->evidence));
	stream->last_position_scan = 0;
	stream->last_pressure_scan = 0;
	stream->last_button_scan = 0;
	stream->ring = G6TS_PEN_RING_UNKNOWN;
}

static int g6ts_pen_stream_section(struct g6ts_pen_stream *stream, const u8 *data, size_t len,
				   u16 scan)
{
	struct g6ts_pen_ccp_frame frame;
	int result = g6ts_pen_ccp_parse(data, len, &frame);

	switch (result) {
	case G6TS_PEN_CCP_POSITION:
		stream->ring = g6ts_pen_ccp_track(&stream->tracker, &frame, stream->evidence);
		stream->last_position_scan = scan;
		stream->position_windows++;
		break;
	case G6TS_PEN_CCP_PRESSURE:
		stream->last_pressure_scan = scan;
		stream->pressure_windows++;
		break;
	case G6TS_PEN_CCP_BUTTON:
		stream->last_button_scan = scan;
		stream->button_windows++;
		break;
	case G6TS_PEN_CCP_LIFT:
		g6ts_pen_stream_reset(stream);
		stream->lift_windows++;
		break;
	}
	return result;
}

int g6ts_pen_stream_ingest(struct g6ts_pen_stream *stream, const u8 *data, size_t len)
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
			int result = g6ts_pen_stream_section(&staged, payload, payload_len, scan);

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
