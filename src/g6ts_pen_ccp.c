// SPDX-License-Identifier: GPL-2.0
#include <linux/errno.h>
#include <linux/string.h>
#include <linux/unaligned.h>

#include "g6ts_pen_ccp.h"

#define G6TS_CCP_MAX_BYTES	8192
#define G6TS_CCP_MAX_RECORDS	100
#define G6TS_CCP_HEADER_SIZE	4
#define G6TS_DFT_HEADER_SIZE	12
#define G6TS_DFT_ROW_SIZE	48
#define G6TS_DFT_MAX_BINS	16
#define G6TS_PEN_HOLD_FRAMES	20
#define G6TS_PEN_CYCLE_WINDOW	6
#define G6TS_OLED_SHORT_AXIS	46
#define G6TS_OLED_LONG_AXIS	68

enum g6ts_pen_record_type {
	G6TS_CCP_GENERAL	= 0x57,
	G6TS_CCP_JNR		= 0x58,
	G6TS_CCP_AMPLITUDE	= 0x59,
	G6TS_CCP_SELECTION	= 0x5a,
	G6TS_CCP_MAGNITUDES	= 0x5b,
	G6TS_CCP_DFT		= 0x5c,
	G6TS_CCP_LIMITS		= 0x5d,
	G6TS_CCP_NOISE		= 0x5e,
	G6TS_CCP_WINDOW		= 0x5f,
	G6TS_CCP_DETECTION	= 0x62,
	G6TS_CCP_LIFT		= 0x63,
	G6TS_CCP_JNR_V2		= 0x80,
	G6TS_CCP_THRESHOLD	= 0x81,
};

enum g6ts_pen_record_slot {
	G6TS_RECORD_JNR,
	G6TS_RECORD_SELECTION,
	G6TS_RECORD_DFT,
	G6TS_RECORD_LIMITS,
	G6TS_RECORD_WINDOW,
	G6TS_RECORD_DETECTION,
	G6TS_RECORD_AMPLITUDE,
	G6TS_RECORD_NOISE,
	G6TS_RECORD_THRESHOLD,
	G6TS_RECORD_MAGNITUDES,
	G6TS_RECORD_SLOTS,
};

struct g6ts_pen_record {
	const u8 *payload;
	u16 size;
	u8 type;
};

static enum g6ts_pen_record_slot g6ts_pen_record_slot(u8 type)
{
	switch (type) {
	case G6TS_CCP_JNR:
	case G6TS_CCP_JNR_V2:
		return G6TS_RECORD_JNR;
	case G6TS_CCP_SELECTION:
		return G6TS_RECORD_SELECTION;
	case G6TS_CCP_DFT:
		return G6TS_RECORD_DFT;
	case G6TS_CCP_LIMITS:
		return G6TS_RECORD_LIMITS;
	case G6TS_CCP_WINDOW:
		return G6TS_RECORD_WINDOW;
	case G6TS_CCP_DETECTION:
		return G6TS_RECORD_DETECTION;
	case G6TS_CCP_AMPLITUDE:
		return G6TS_RECORD_AMPLITUDE;
	case G6TS_CCP_NOISE:
		return G6TS_RECORD_NOISE;
	case G6TS_CCP_THRESHOLD:
		return G6TS_RECORD_THRESHOLD;
	case G6TS_CCP_MAGNITUDES:
		return G6TS_RECORD_MAGNITUDES;
	default:
		return G6TS_RECORD_SLOTS;
	}
}

static bool g6ts_pen_window_matches(const struct g6ts_pen_record *records)
{
	const struct g6ts_pen_record *jnr = &records[G6TS_RECORD_JNR];
	const struct g6ts_pen_record *dft = &records[G6TS_RECORD_DFT];
	const struct g6ts_pen_record *limits = &records[G6TS_RECORD_LIMITS];
	const u8 *selection = records[G6TS_RECORD_SELECTION].payload;
	const u8 *window = records[G6TS_RECORD_WINDOW].payload;
	const u8 *detection = records[G6TS_RECORD_DETECTION].payload;
	u8 bins, id, type;

	if (jnr->size != (jnr->type == G6TS_CCP_JNR ? 96 : 100) ||
	    dft->size < G6TS_DFT_HEADER_SIZE ||
	    records[G6TS_RECORD_SELECTION].size != 148 ||
	    records[G6TS_RECORD_WINDOW].size != 16 ||
	    records[G6TS_RECORD_DETECTION].size != 16 ||
	    (limits->payload && limits->size != 12))
		return false;

	bins = dft->payload[4];
	id = dft->payload[5];
	type = dft->payload[9];

	return bins && bins <= G6TS_DFT_MAX_BINS &&
	       dft->size == G6TS_DFT_HEADER_SIZE +
			    G6TS_PEN_BANKS * bins * G6TS_DFT_ROW_SIZE &&
	       (type == G6TS_PEN_CYCLE_WINDOW || type == 7 || type == 8 ||
		type == G6TS_PEN_BUTTON_WINDOW ||
		(type == G6TS_PEN_PHYSICAL_WINDOW && bins >= G6TS_PEN_PHYSICAL_BINS) ||
		(type == G6TS_PEN_PRESSURE_WINDOW && bins >= G6TS_PEN_PRESSURE_BINS)) &&
	       selection[145] == type && selection[146] == id &&
	       window[5] == type && window[4] == id &&
	       detection[14] == type && detection[13] == id &&
	       detection[12] < G6TS_PEN_CHIPS;
}

static void g6ts_pen_extract_window(const struct g6ts_pen_record *records,
				    struct g6ts_pen_ccp_frame *frame)
{
	const struct g6ts_pen_record *jnr = &records[G6TS_RECORD_JNR];
	const u8 *flags = jnr->payload + (jnr->type == G6TS_CCP_JNR ? 54 : 60);
	const u8 *data = records[G6TS_RECORD_DFT].payload;
	const u8 *selection = records[G6TS_RECORD_SELECTION].payload;
	const u8 *detection = records[G6TS_RECORD_DETECTION].payload;
	const u8 *limits = records[G6TS_RECORD_LIMITS].payload;
	bool jnr_v2 = jnr->type == G6TS_CCP_JNR_V2;
	unsigned int bank, i;

	frame->timestamp = get_unaligned_le32(data);
	frame->bins = data[4];
	frame->window = data[5];
	frame->status = get_unaligned_le16(data + 6);
	frame->window_type = data[9];
	frame->receiver_state = frame->window_type - 6;
	frame->cycle = get_unaligned_le32(records[G6TS_RECORD_WINDOW].payload);
	frame->chip = detection[12];
	frame->qualifier = detection[9];
	frame->ring_code = detection[10];
	frame->digital_only = detection[11];
	frame->detection_active = detection[8];
	frame->limits_present = !!limits;
	frame->digital_receiver_mode = jnr->payload[jnr_v2 ? 98 : 92];

	for (bank = 0; bank < G6TS_PEN_BANKS; bank++) {
		frame->banks[bank] = data + G6TS_DFT_HEADER_SIZE +
				     bank * frame->bins * G6TS_DFT_ROW_SIZE;
		frame->primary_rows[bank] = selection[136 + bank];
		frame->secondary_rows[bank] = selection[138 + bank];
		frame->frequency_mask[bank] = jnr_v2 ?
			get_unaligned_le32(jnr->payload + 52 + 4 * bank) :
			get_unaligned_le16(jnr->payload + 50 + 2 * bank);
		for (i = 0; i < 6; i++)
			frame->evidence[bank] |= !!flags[i * 2 + bank] << i;
		if (limits) {
			frame->low[bank] = limits[4 + 2 * bank];
			frame->high[bank] = limits[5 + 2 * bank];
		}
	}
}

static bool g6ts_pen_references_match(const struct g6ts_pen_record *records)
{
	const struct g6ts_pen_record *threshold = &records[G6TS_RECORD_THRESHOLD];

	return records[G6TS_RECORD_AMPLITUDE].size == 64 &&
	       records[G6TS_RECORD_NOISE].size == 28 &&
	       (!threshold->payload || threshold->size == 16);
}

static bool g6ts_pen_cycle_matches(const struct g6ts_pen_record *records)
{
	unsigned int antennas = G6TS_OLED_SHORT_AXIS + G6TS_OLED_LONG_AXIS;
	unsigned int magnitudes = records[G6TS_RECORD_MAGNITUDES].size;

	return records[G6TS_RECORD_NOISE].size == 28 &&
	       (magnitudes == (antennas + 2) * sizeof(u32) ||
		magnitudes == (antennas / 2 + 2) * sizeof(u32));
}

int g6ts_pen_ccp_parse(const u8 *data, size_t len,
		       struct g6ts_pen_ccp_frame *frame)
{
	struct g6ts_pen_record records[G6TS_RECORD_SLOTS] = {};
	const u8 *general = NULL;
	unsigned int count = 0;
	bool lift = false, duplicate = false, reference_duplicate = false;
	u8 window_type;
	bool digital;

	memset(frame, 0, sizeof(*frame));
	if (len > G6TS_CCP_MAX_BYTES)
		return -EMSGSIZE;

	while (len && *data != 0xff) {
		enum g6ts_pen_record_slot slot;
		const u8 *payload;
		u16 size;
		u8 type;

		if (len < G6TS_CCP_HEADER_SIZE)
			return -EPROTO;
		type = data[0];
		size = get_unaligned_le16(data + 2);
		if (!type && !data[1] && !size)
			break;
		if (++count > G6TS_CCP_MAX_RECORDS ||
		    size > len - G6TS_CCP_HEADER_SIZE)
			return -EPROTO;
		payload = data + G6TS_CCP_HEADER_SIZE;
		if ((type == G6TS_CCP_GENERAL && size != 64) ||
		    (type == G6TS_CCP_DETECTION && size != 16))
			return -EPROTO;
		if (type == G6TS_CCP_GENERAL)
			general = payload;
		if (type == G6TS_CCP_LIFT) {
			if (size != 4)
				return -EPROTO;
			lift = payload[0] == 1;
		}

		slot = g6ts_pen_record_slot(type);
		if (slot != G6TS_RECORD_SLOTS) {
			if (slot < G6TS_RECORD_AMPLITUDE)
				duplicate |= !!records[slot].payload;
			else if (slot <= G6TS_RECORD_THRESHOLD)
				reference_duplicate |= !!records[slot].payload;
			records[slot] = (struct g6ts_pen_record) {
				.payload = payload,
				.size = size,
				.type = type,
			};
		}
		data = payload + size;
		len -= G6TS_CCP_HEADER_SIZE + size;
	}

	if (lift)
		return G6TS_PEN_CCP_LIFT;
	if (duplicate || !g6ts_pen_window_matches(records))
		return G6TS_PEN_CCP_NONE;

	window_type = records[G6TS_RECORD_DFT].payload[9];
	if (window_type == G6TS_PEN_CYCLE_WINDOW && (!general || !g6ts_pen_cycle_matches(records)))
		return G6TS_PEN_CCP_NONE;
	digital = window_type == G6TS_PEN_PRESSURE_WINDOW || window_type == G6TS_PEN_BUTTON_WINDOW;
	if (digital && (reference_duplicate || !g6ts_pen_references_match(records)))
		return G6TS_PEN_CCP_NONE;
	g6ts_pen_extract_window(records, frame);
	if (general) {
		frame->frame_counter = get_unaligned_le32(general);
		frame->frame_counter_present = true;
	}
	if (digital) {
		frame->reference_power = records[G6TS_RECORD_SELECTION].payload;
		frame->reference_amplitude = records[G6TS_RECORD_AMPLITUDE].payload;
		frame->reference_threshold = records[G6TS_RECORD_THRESHOLD].payload;
		return window_type == G6TS_PEN_BUTTON_WINDOW ? G6TS_PEN_CCP_BUTTON :
							       G6TS_PEN_CCP_PRESSURE;
	}
	if (window_type == G6TS_PEN_PHYSICAL_WINDOW)
		return G6TS_PEN_CCP_PHYSICAL;
	return window_type == G6TS_PEN_CYCLE_WINDOW ? G6TS_PEN_CCP_CYCLE_START :
						       G6TS_PEN_CCP_POSITION;
}

int g6ts_pen_ccp_read_row(const struct g6ts_pen_ccp_frame *frame,
			  unsigned int bank, unsigned int bin,
			  struct g6ts_pen_dft_row *row)
{
	const u8 *data;
	unsigned int i;

	if (bank >= G6TS_PEN_BANKS || bin >= frame->bins)
		return -EINVAL;

	data = frame->banks[bank] + bin * G6TS_DFT_ROW_SIZE;
	row->frequency = get_unaligned_le32(data);
	row->power = get_unaligned_le32(data + 4);
	for (i = 0; i < G6TS_PEN_ANTENNAS_PER_ROW; i++) {
		row->real[i] = (s16)get_unaligned_le16(data + 8 + 2 * i);
		row->imaginary[i] = (s16)get_unaligned_le16(data + 26 + 2 * i);
	}
	row->first = data[44];
	row->last = data[45];
	row->peak = data[46];
	row->trailing = data[47];
	return 0;
}

void g6ts_pen_ccp_reset(struct g6ts_pen_ccp_tracker *tracker)
{
	memset(tracker, 0, sizeof(*tracker));
}

enum g6ts_pen_ring_status
g6ts_pen_ccp_track(struct g6ts_pen_ccp_tracker *tracker,
		   const struct g6ts_pen_ccp_frame *frame,
		   u8 evidence[G6TS_PEN_BANKS])
{
	const u8 state = frame->receiver_state;
	unsigned int bank;
	u8 code;

	memcpy(evidence, frame->evidence, G6TS_PEN_BANKS);
	if ((state != 1 && state != 2) || frame->chip >= G6TS_PEN_CHIPS)
		return G6TS_PEN_RING_UNKNOWN;

	tracker->ring_codes[frame->chip] = frame->ring_code;
	tracker->known_chips |= 1U << frame->chip;

	for (bank = 0; bank < G6TS_PEN_BANKS; bank++) {
		u8 flags = evidence[bank];

		if ((flags & G6TS_PEN_REFRESH_HOLD) ||
		    ((flags & G6TS_PEN_PRIMARY_PRESENT) &&
		     !(flags & G6TS_PEN_PRIMARY_REJECTED))) {
			tracker->hold[bank] = G6TS_PEN_HOLD_FRAMES;
		} else if (tracker->hold[bank]) {
			tracker->hold[bank]--;
			flags |= G6TS_PEN_PRIMARY_PRESENT |
				 G6TS_PEN_SECONDARY_PRESENT;
			flags &= ~(G6TS_PEN_PRIMARY_REJECTED |
				   G6TS_PEN_SECONDARY_REJECTED);
		} else if (flags & G6TS_PEN_KEEP_SECONDARY) {
			flags |= G6TS_PEN_SECONDARY_PRESENT;
			flags &= ~G6TS_PEN_SECONDARY_REJECTED;
		}
		evidence[bank] = flags;
	}

	if (!(tracker->known_chips & (1U << state)))
		return G6TS_PEN_RING_UNKNOWN;

	code = tracker->ring_codes[state];
	return code >= 2 && code <= 4 ? G6TS_PEN_RING_UNAVAILABLE :
				       G6TS_PEN_RING_AVAILABLE;
}
