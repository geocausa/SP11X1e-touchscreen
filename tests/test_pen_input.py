"""Exercise the kernel pen adapter against a recording Linux input shim."""

import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest

from tests.test_pen_ccp_c import HEADERS as CCP_HEADERS


SRC = Path(__file__).resolve().parents[1] / "src"
CC = shlex.split(os.environ.get("HOSTCC") or "cc")

HEADERS = {
    **CCP_HEADERS,
    "errno.h": CCP_HEADERS["errno.h"] + "#define ENOMEM 12\n",
    "minmax.h": """
#define min_t(t, a, b) ((t)(a) < (t)(b) ? (t)(a) : (t)(b))
#define clamp_t(t, v, lo, hi) ((t)(v) < (t)(lo) ? (t)(lo) : min_t(t, v, hi))
""",
    "input.h": """
#include <assert.h>
#include <linux/input-event-codes.h>
#include <stdbool.h>

struct input_absinfo { int min, max, resolution; };
struct event { unsigned int type, code; int value; };
struct input_dev {
    unsigned long propbit[1];
    bool key_cap[KEY_CNT], abs_cap[ABS_CNT], fail_alloc;
    struct input_absinfo axes[ABS_CNT], *absinfo;
    struct event events[256];
    unsigned int count;
};

static inline void input_alloc_absinfo(struct input_dev *dev)
{
    if (!dev->fail_alloc)
        dev->absinfo = dev->axes;
}

static inline void __set_bit(unsigned int code, unsigned long *bits)
{
    *bits |= 1UL << code;
}

static inline void input_set_capability(struct input_dev *dev,
                                        unsigned int type, unsigned int code)
{
    assert(type == EV_KEY);
    dev->key_cap[code] = true;
}

static inline void input_set_abs_params(struct input_dev *dev, unsigned int code,
                                        int min, int max, int fuzz, int flat)
{
    assert(dev->absinfo && !fuzz && !flat);
    dev->abs_cap[code] = true;
    dev->absinfo[code] = (struct input_absinfo){ min, max, 0 };
}

static inline void input_abs_set_res(struct input_dev *dev, unsigned int code, int res)
{
    dev->absinfo[code].resolution = res;
}

static inline int input_abs_get_max(struct input_dev *dev, unsigned int code)
{
    return dev->absinfo[code].max;
}

static inline void record(struct input_dev *dev, unsigned int type,
                          unsigned int code, int value)
{
    assert(dev->count < sizeof(dev->events) / sizeof(dev->events[0]));
    if (type == EV_KEY)
        assert(dev->key_cap[code]);
    if (type == EV_ABS)
        assert(dev->abs_cap[code]);
    dev->events[dev->count++] = (struct event){ type, code, value };
}

static inline void input_report_key(struct input_dev *dev, unsigned int code, int value)
{
    record(dev, EV_KEY, code, !!value);
}

static inline void input_report_abs(struct input_dev *dev, unsigned int code, int value)
{
    record(dev, EV_ABS, code, value);
}

static inline void input_sync(struct input_dev *dev)
{
    record(dev, EV_SYN, SYN_REPORT, 0);
}
""",
}

FIXTURE = """
#include <linux/errno.h>
#include <linux/input.h>
#include "g6ts_pen_input.h"
#include "g6ts_pen_report.h"

static void expect_event(const struct input_dev *dev, unsigned int index,
                         unsigned int type, unsigned int code, int value)
{
    assert(index < dev->count);
    assert(dev->events[index].type == type);
    assert(dev->events[index].code == code);
    assert(dev->events[index].value == value);
}

static void expect_sample(const struct input_dev *dev, unsigned int start,
                          unsigned int tool, int tip, int barrel,
                          int x, int y, int pressure, int tilt_x, int tilt_y)
{
    assert(dev->count == start + 9);
    expect_event(dev, start,     EV_KEY, BTN_TOUCH, tip);
    expect_event(dev, start + 1, EV_KEY, tool, 1);
    expect_event(dev, start + 2, EV_KEY, BTN_STYLUS, barrel);
    expect_event(dev, start + 3, EV_ABS, ABS_X, x);
    expect_event(dev, start + 4, EV_ABS, ABS_Y, y);
    expect_event(dev, start + 5, EV_ABS, ABS_PRESSURE, pressure);
    expect_event(dev, start + 6, EV_ABS, ABS_TILT_X, tilt_x);
    expect_event(dev, start + 7, EV_ABS, ABS_TILT_Y, tilt_y);
    expect_event(dev, start + 8, EV_SYN, SYN_REPORT, 0);
}

static void expect_release(const struct input_dev *dev, unsigned int tool)
{
    expect_event(dev, 0, EV_KEY, BTN_TOUCH, 0);
    expect_event(dev, 1, EV_KEY, BTN_STYLUS, 0);
    expect_event(dev, 2, EV_ABS, ABS_PRESSURE, 0);
    expect_event(dev, 3, EV_ABS, ABS_TILT_X, 0);
    expect_event(dev, 4, EV_ABS, ABS_TILT_Y, 0);
    expect_event(dev, 5, EV_KEY, tool, 0);
    expect_event(dev, 6, EV_SYN, SYN_REPORT, 0);
}

int main(void)
{
    struct input_dev dev = { 0 };
    struct g6ts_pen_input pen = { 0 };
    struct g6ts_pen_report report = {
        .x = 123, .y = 456, .pressure = 777, .tilt_x = -321, .tilt_y = 432,
        .flags = G6TS_PEN_IN_RANGE,
    };
    const int xmax = 27389, ymax = 18259;
    const struct g6ts_pen_report_geometry geometry = { .x_max = 27388, .y_max = 18258, .orient = true };
    struct g6ts_pen_report_state state = { 0 };
    struct g6ts_pen_sample sample = {
        .x = 170, .y = 280, .kind = 1, .button = 2, .polar = { 3000, 0 },
        .pressure = 780, .scan_time = 40,
    };

    assert(g6ts_pen_input_configure(&pen, &dev, 0, ymax, 90, 91) == -EINVAL);
    assert(g6ts_pen_input_configure(&pen, &dev, xmax, ymax, 90, -1) == -EINVAL);
    dev.fail_alloc = true;
    assert(g6ts_pen_input_configure(&pen, &dev, xmax, ymax, 90, 91) == -ENOMEM);
    dev.fail_alloc = false;
    assert(g6ts_pen_input_configure(&pen, &dev, xmax, ymax, 90, 91) == 0);
    assert(dev.propbit[0] == (1UL << INPUT_PROP_DIRECT));
    assert(dev.axes[ABS_X].min == 0 && dev.axes[ABS_X].max == xmax);
    assert(dev.axes[ABS_Y].min == 0 && dev.axes[ABS_Y].max == ymax);
    assert(dev.axes[ABS_X].resolution == 90 && dev.axes[ABS_Y].resolution == 91);
    assert(dev.axes[ABS_PRESSURE].min == 0 && dev.axes[ABS_PRESSURE].max == 4095);
    assert(dev.axes[ABS_TILT_X].min == -9000 && dev.axes[ABS_TILT_X].max == 9000);
    assert(dev.axes[ABS_TILT_Y].min == -9000 && dev.axes[ABS_TILT_Y].max == 9000);
    assert(dev.axes[ABS_TILT_X].resolution == 5730);
    assert(dev.axes[ABS_TILT_Y].resolution == 5730);

    g6ts_pen_input_report(&pen, &report);
    expect_sample(&dev, 0, BTN_TOOL_PEN, 0, 0, 123, 456, 0, -321, 432);

    dev.count = 0;
    report.flags |= G6TS_PEN_TIP | G6TS_PEN_BARREL;
    report.x = UINT32_MAX;
    report.y = UINT32_MAX;
    report.pressure = UINT16_MAX;
    report.tilt_x = INT16_MIN;
    report.tilt_y = INT16_MAX;
    g6ts_pen_input_report(&pen, &report);
    expect_sample(&dev, 0, BTN_TOOL_PEN, 1, 1, xmax, ymax, 4095, -9000, 9000);

    dev.count = 0;
    report.flags = G6TS_PEN_IN_RANGE | G6TS_PEN_INVERT;
    g6ts_pen_input_report(&pen, &report);
    expect_release(&dev, BTN_TOOL_PEN);
    expect_sample(&dev, 7, BTN_TOOL_RUBBER, 0, 0, xmax, ymax, 0, -9000, 9000);

    dev.count = 0;
    report.flags = G6TS_PEN_IN_RANGE | G6TS_PEN_ERASER;
    g6ts_pen_input_report(&pen, &report);
    expect_sample(&dev, 0, BTN_TOOL_RUBBER, 1, 0, xmax, ymax, 4095, -9000, 9000);

    dev.count = 0;
    report.flags = G6TS_PEN_ERASER | G6TS_PEN_BARREL;
    g6ts_pen_input_report(&pen, &report);
    expect_release(&dev, BTN_TOOL_RUBBER);
    assert(dev.count == 7 && !pen.active_tool);
    g6ts_pen_input_report(&pen, &report);
    g6ts_pen_input_release(&pen);
    assert(dev.count == 7);

    dev.count = 0;
    report.flags = G6TS_PEN_IN_RANGE | G6TS_PEN_TIP;
    g6ts_pen_input_report(&pen, &report);
    dev.count = 0;
    g6ts_pen_input_release(&pen);
    expect_release(&dev, BTN_TOOL_PEN);
    assert(dev.count == 7 && !pen.active_tool);

    dev.count = 0;
    g6ts_pen_build_report(&state, &sample, 0, &geometry, &report);
    g6ts_pen_input_report(&pen, &report);
    expect_sample(&dev, 0, BTN_TOOL_PEN, 0, 1, 170, 280, 0, 0, 0);

    dev.count = 0;
    sample.contact_state = 1;
    g6ts_pen_build_report(&state, &sample, 0, &geometry, &report);
    g6ts_pen_input_report(&pen, &report);
    expect_sample(&dev, 0, BTN_TOOL_PEN, 1, 1, 170, 280, 780, 0, 3000);
    assert(report.scan_time == 41);

    dev.count = 0;
    sample.kind = 0;
    g6ts_pen_build_report(&state, &sample, 0, &geometry, &report);
    g6ts_pen_input_report(&pen, &report);
    expect_release(&dev, BTN_TOOL_PEN);
    assert(dev.count == 7 && !pen.active_tool && state.last_scan == 0);
    return 0;
}
"""


END_TO_END_FIXTURE = """
#include <linux/errno.h>
#include <linux/input.h>
#include <string.h>
#include "g6ts_pen_input.h"
#include "g6ts_pen_stream.h"

static void put_le16(u8 *dst, u16 v)
{
    dst[0] = (u8)(v & 0xff);
    dst[1] = (u8)(v >> 8);
}

static void put_le32(u8 *dst, u32 v)
{
    put_le16(dst, (u16)(v & 0xffff));
    put_le16(dst + 2, (u16)(v >> 16));
}

static size_t append_rec(u8 *dst, u8 type, const void *body, size_t body_len)
{
    dst[0] = type;
    dst[1] = 0;
    put_le16(dst + 2, (u16)body_len);
    if (body_len)
        memcpy(dst + 4, body, body_len);
    return 4 + body_len;
}

static size_t wrap_capimg(u8 *dst, u16 scan, const u8 *meta, size_t meta_len)
{
    u32 sec_len = (u32)(7 + meta_len);
    u32 cont_len = 7 + sec_len;

    put_le16(dst, scan);
    put_le32(dst + 2, cont_len);
    put_le16(dst + 6, 0);
    dst[8] = 0;
    put_le32(dst + 9, sec_len);
    put_le16(dst + 13, 0xff00);
    dst[15] = 0;
    memcpy(dst + 16, meta, meta_len);
    return 2 + cont_len;
}

static void write_dft_row(u8 *dst, s8 first, s8 peak, s16 center_amp)
{
    static const s16 shape[9] = { 10, 40, 120, 280, 400, 280, 120, 40, 10 };
    unsigned int i;

    memset(dst, 0, 48);
    put_le32(dst + 4, (u32)((s32)center_amp * center_amp));
    for (i = 0; i < 9; i++) {
        s16 v = (s16)(((s32)shape[i] * center_amp) / 400);

        put_le16(dst + 8 + i * 2, (u16)v);
    }
    dst[44] = (u8)first;
    dst[45] = (u8)(first + 8);
    dst[46] = (u8)peak;
}

static size_t build_pos_block(u8 *dst, u8 wtype, u8 scan, u8 peak0, u8 peak1,
                              s8 ring_shift0, s8 ring_shift1)
{
    u8 jnr[100] = { 0 };
    u8 sel[148] = { 0 };
    u8 dft[12 + 4 * 48] = { 0 };
    u8 lim[12] = { 0 };
    u8 meta[16] = { 0 };
    u8 det[16] = { 0 };
    size_t pos = 0;

    jnr[60] = 1;
    jnr[61] = 1;
    jnr[62] = (wtype != 6);
    jnr[63] = (wtype != 6);
    sel[136] = 0;
    sel[137] = 0;
    sel[138] = 1;
    sel[139] = 1;
    sel[145] = wtype;
    sel[146] = scan;

    put_le32(dft, scan);
    dft[4] = 2;
    dft[5] = scan;
    dft[9] = wtype;
    write_dft_row(dft + 12 + 0 * 48, (s8)(peak0 - 4), (s8)peak0, 400);
    write_dft_row(dft + 12 + 1 * 48, (s8)(peak0 - 4 + ring_shift0),
                  (s8)(peak0 + ring_shift0), wtype == 6 ? 0 : 220);
    write_dft_row(dft + 12 + 2 * 48, (s8)(peak1 - 4), (s8)peak1, 380);
    write_dft_row(dft + 12 + 3 * 48, (s8)(peak1 - 4 + ring_shift1),
                  (s8)(peak1 + ring_shift1), wtype == 6 ? 0 : 210);

    lim[4] = 0;
    lim[5] = 67;
    lim[6] = 0;
    lim[7] = 45;

    put_le32(meta, 1);
    meta[4] = scan;
    meta[5] = wtype;

    det[8] = 1;
    det[12] = (u8)(wtype - 6);
    det[13] = scan;
    det[14] = wtype;

    pos += append_rec(dst + pos, 0x80, jnr, sizeof(jnr));
    pos += append_rec(dst + pos, 0x5a, sel, sizeof(sel));
    pos += append_rec(dst + pos, 0x5c, dft, sizeof(dft));
    pos += append_rec(dst + pos, 0x5d, lim, sizeof(lim));
    pos += append_rec(dst + pos, 0x5f, meta, sizeof(meta));
    pos += append_rec(dst + pos, 0x62, det, sizeof(det));
    if (wtype == 6) {
        static const u8 gen[64] = { 0 };
        static const u8 noise[28] = { 0 };
        static const u8 mags[(46 + 68 + 2) * 4] = { 0 };

        pos += append_rec(dst + pos, 0x57, gen, sizeof(gen));
        pos += append_rec(dst + pos, 0x5e, noise, sizeof(noise));
        pos += append_rec(dst + pos, 0x5b, mags, sizeof(mags));
    }
    return pos;
}

static size_t build_prs_block(u8 *dst, u8 scan, u8 coarse_bin, u32 cycle)
{
    u8 jnr[100] = { 0 };
    u8 amp[64] = { 0 };
    u8 sel[148] = { 0 };
    u8 dft[12 + 32 * 48] = { 0 };
    u8 noise[28] = { 0 };
    u8 meta[16] = { 0 };
    u8 det[16] = { 0 };
    u8 thr[16] = { 0 };
    unsigned int b, r;
    size_t pos = 0;

    put_le32(jnr + 52, 0xffff);
    put_le32(jnr + 56, 0xffff);
    jnr[98] = 3;
    for (b = 0; b < 32; b++)
        put_le16(amp + b * 2, 30);
    for (b = 0; b < 8; b++)
        put_le16(thr + b * 2, 1);
    sel[145] = 11;
    sel[146] = scan;
    put_le32(dft, scan);
    dft[4] = 16;
    dft[5] = scan;
    dft[9] = 11;
    for (b = 0; b < 2; b++) {
        for (r = 0; r < 16; r++) {
            u8 *row = dft + 12 + (b * 16 + r) * 48;
            s16 v = 0;

            unsigned int a;

            if (r == coarse_bin)
                v = 400;
            else if (r == 8 || r == 10 || r == 12 || r == 13 || r == 14 || r == 15)
                v = 160;
            else if (r == 7 || r == 9 || r == 11)
                v = 110;

            put_le32(row + 4, (u32)((s32)v * v));
            for (a = 0; a < 9; a++)
                put_le16(row + 8 + a * 2, (u16)v);
            put_le32(sel + (b * 16 + r) * 4, (u32)((s32)v * v));
            row[44] = 10;
            row[45] = 18;
            row[46] = 14;
        }
    }
    put_le32(meta, cycle);
    meta[4] = scan;
    meta[5] = 11;
    det[8] = 1;
    det[12] = 5;
    det[13] = scan;
    det[14] = 11;

    pos += append_rec(dst + pos, 0x80, jnr, sizeof(jnr));
    pos += append_rec(dst + pos, 0x59, amp, sizeof(amp));
    pos += append_rec(dst + pos, 0x5a, sel, sizeof(sel));
    pos += append_rec(dst + pos, 0x5c, dft, sizeof(dft));
    pos += append_rec(dst + pos, 0x5e, noise, sizeof(noise));
    pos += append_rec(dst + pos, 0x5f, meta, sizeof(meta));
    pos += append_rec(dst + pos, 0x62, det, sizeof(det));
    pos += append_rec(dst + pos, 0x81, thr, sizeof(thr));
    return pos;
}

static void dispatch_stream(struct g6ts_pen_stream *stream, struct g6ts_pen_input *pen,
                            const u8 *pkt, size_t len,
                            const struct g6ts_pen_button_profile *profile)
{
    int ret = g6ts_pen_stream_ingest(stream, pkt, len, profile);
    u8 i;

    if (ret < 0) {
        g6ts_pen_input_release(pen);
        return;
    }
    for (i = 0; i < stream->report_count; i++)
        g6ts_pen_input_report(pen, &stream->reports[i]);
}

int main(void)
{
    struct input_dev dev = { 0 };
    struct g6ts_pen_input pen = { 0 };
    struct g6ts_pen_stream stream = { 0 };
    struct g6ts_pen_button_profile profile = {
        .pressure = {
            .fsk = {
                .carriers = {
                    { 7, 8 }, { 9, 10 }, { 11, 12 },
                    { 0xff, 13 }, { 0xff, 14 }, { 0xff, 15 },
                },
                .gain = 2,
                .single_carrier_scale = 2,
            },
            .threshold_bits = 0x42c80000U, /* 100.0f */
        },
        .position = {
            .prepare = {
                .upper_threshold = 40000U,
                .lower_threshold = 4000U,
                .edge_gain = {
                    { { 0x3d8f5c29U, 0x3d8f5c29U }, { 0x3d8f5c29U, 0x3d8f5c29U } },
                    { { 0x3d8f5c29U, 0x3d8f5c29U }, { 0x3d8f5c29U, 0x3d8f5c29U } },
                    { { 0x3d8f5c29U, 0x3d8f5c29U }, { 0x3d8f5c29U, 0x3d8f5c29U } },
                },
            },
            .tilt = {
                .pitch_mm = { 0x4081db99U, 0x40806081U },
                .inverse_length = 0x3e6ee3c3U,
                .ring_margin = 0x3f400000U,
                .tip_margin = 0x3fa00000U,
            },
            .exponents = {
                { 0x3f19999aU, 0x3f400000U },
                { 0x3f000000U, 0x3f400000U },
            },
            .scales = { 0x43cae726U, 0x43c896c1U },
        },
        .manager = {
            .lifecycle = { 5, 5, 5, 5, 5 },
            .motion = { 800, 1200, 2 },
            .report = { .x_max = 27388, .y_max = 18258, .orient = true },
            .border_offset = { 100, 103 },
            .bounds_margin = 400,
            .outer_span = { 27389, 18259 },
            .resolution = { 100, 100 },
        },
    };
    static u8 meta[4096];
    static u8 pkt[4200];
    size_t mlen, plen;
    unsigned int i;
    bool saw_hover = false, saw_touch = false, saw_pressure = false, saw_release = false;

    assert(g6ts_pen_input_configure(&pen, &dev,
                                    profile.manager.report.x_max,
                                    profile.manager.report.y_max,
                                    profile.manager.resolution[0],
                                    profile.manager.resolution[1]) == 0);
    g6ts_pen_stream_reset(&stream);
    stream.controls.tool = 1;

    /* Approach + hover -> BTN_TOOL_PEN=1, BTN_TOUCH=0 */
    mlen = build_pos_block(meta, 6, 10, 25, 18, 0, 0);
    plen = wrap_capimg(pkt, 10, meta, mlen);
    dispatch_stream(&stream, &pen, pkt, plen, &profile);
    assert(pen.active_tool == BTN_TOOL_PEN);

    mlen = build_pos_block(meta, 7, 20, 25, 18, 1, 0);
    plen = wrap_capimg(pkt, 20, meta, mlen);
    dispatch_stream(&stream, &pen, pkt, plen, &profile);

    /* Interleaved pressure + position ink stroke -> BTN_TOUCH=1 + ABS_PRESSURE > 0 */
    for (i = 0; i < 4; i++) {
        mlen = build_prs_block(meta, (u8)(30 + i * 10), 3, 2 + i);
        plen = wrap_capimg(pkt, (u16)(30 + i * 10), meta, mlen);
        dispatch_stream(&stream, &pen, pkt, plen, &profile);

        mlen = build_pos_block(meta, (i & 1) ? 8 : 7, (u8)(35 + i * 10),
                               (u8)(26 + i), (u8)(19 + i), 1, 0);
        plen = wrap_capimg(pkt, (u16)(35 + i * 10), meta, mlen);
        dispatch_stream(&stream, &pen, pkt, plen, &profile);
    }

    for (i = 0; i < dev.count; i++) {
        if (dev.events[i].type == EV_KEY && dev.events[i].code == BTN_TOOL_PEN &&
            dev.events[i].value == 1)
            saw_hover = true;
        if (dev.events[i].type == EV_KEY && dev.events[i].code == BTN_TOUCH &&
            dev.events[i].value == 1)
            saw_touch = true;
        if (dev.events[i].type == EV_ABS && dev.events[i].code == ABS_PRESSURE &&
            dev.events[i].value > 0)
            saw_pressure = true;
    }
    assert(saw_hover && saw_touch && saw_pressure);

    /* Lift record (0x63) cleanly releases BTN_TOOL_PEN and BTN_TOUCH */
    dev.count = 0;
    {
        u8 lift_body[4] = { 1, 0, 0, 0 };

        mlen = append_rec(meta, 0x63, lift_body, sizeof(lift_body));
        plen = wrap_capimg(pkt, 100, meta, mlen);
        dispatch_stream(&stream, &pen, pkt, plen, &profile);
    }
    assert(pen.active_tool == 0);
    for (i = 0; i < dev.count; i++) {
        if (dev.events[i].type == EV_KEY && dev.events[i].code == BTN_TOOL_PEN &&
            dev.events[i].value == 0)
            saw_release = true;
    }
    assert(saw_release);

    /* Finger-only 0xFF00 metadata (NSR 0x04 + context 0x94 + zero pad) must be ignored cleanly */
    {
        u8 nsr[12] = { 2, 0, 0, 0, 10, 0, 0, 0, 20, 0, 0, 0 };
        u8 ctx[4] = { 1, 0, 7, 0 };

        mlen = 0;
        mlen += append_rec(meta + mlen, 0x04, nsr, sizeof(nsr));
        mlen += append_rec(meta + mlen, 0x94, ctx, sizeof(ctx));
        mlen += append_rec(meta + mlen, 0x00, NULL, 0);
        plen = wrap_capimg(pkt, 105, meta, mlen);
        assert(g6ts_pen_stream_ingest(&stream, pkt, plen, &profile) == 0);
        assert(stream.malformed_reports == 0 && stream.report_count == 0);
    }

    /* Eraser stroke: tilt is suppressed to (0, 0) and wtype-6 loss releases BTN_TOOL_RUBBER */
    g6ts_pen_stream_reset(&stream);
    stream.controls.tool = 3;
    stream.controls.invert = 1;
    dev.count = 0;
    mlen = build_pos_block(meta, 7, 120, 25, 18, 1, 0);
    plen = wrap_capimg(pkt, 120, meta, mlen);
    dispatch_stream(&stream, &pen, pkt, plen, &profile);
    assert(pen.active_tool == BTN_TOOL_RUBBER);

    for (i = 0; i < 4; i++) {
        mlen = build_prs_block(meta, (u8)(130 + i * 10), 3, 20 + i);
        plen = wrap_capimg(pkt, (u16)(130 + i * 10), meta, mlen);
        dispatch_stream(&stream, &pen, pkt, plen, &profile);

        mlen = build_pos_block(meta, 7, (u8)(135 + i * 10),
                               (u8)(25 + i), (u8)(18 + i), 1, 0);
        plen = wrap_capimg(pkt, (u16)(135 + i * 10), meta, mlen);
        dispatch_stream(&stream, &pen, pkt, plen, &profile);
    }
    for (i = 0; i < dev.count; i++) {
        if (dev.events[i].type == EV_ABS &&
            (dev.events[i].code == ABS_TILT_X || dev.events[i].code == ABS_TILT_Y))
            assert(dev.events[i].value == 0);
    }

    /* Four lost wtype-6 frames (qualifier=3) must time out eraser cleanly via frame_kind==6 */
    for (i = 0; i < 5; i++) {
        u8 det[16] = { 0 };
        u8 jnr[100] = { 0 };
        u8 sel[148] = { 0 };
        u8 dft[12 + 4 * 48] = { 0 };
        u8 lim[12] = { 0 };
        u8 win[16] = { 0 };
        u8 gen[64] = { 0 };
        u8 noise[28] = { 0 };
        u8 mags[(46 + 68 + 2) * 4] = { 0 };

        sel[145] = 6;
        sel[146] = (u8)(200 + i);
        dft[4] = 2;
        dft[5] = (u8)(200 + i);
        dft[9] = 6;
        lim[5] = 67;
        lim[7] = 45;
        win[4] = (u8)(200 + i);
        win[5] = 6;
        det[8] = 0;
        det[9] = 3;
        det[12] = 0;
        det[13] = (u8)(200 + i);
        det[14] = 6;
        mlen = 0;
        mlen += append_rec(meta + mlen, 0x57, gen, sizeof(gen));
        mlen += append_rec(meta + mlen, 0x5e, noise, sizeof(noise));
        mlen += append_rec(meta + mlen, 0x5b, mags, sizeof(mags));
        mlen += append_rec(meta + mlen, 0x80, jnr, sizeof(jnr));
        mlen += append_rec(meta + mlen, 0x5a, sel, sizeof(sel));
        mlen += append_rec(meta + mlen, 0x5c, dft, sizeof(dft));
        mlen += append_rec(meta + mlen, 0x5d, lim, sizeof(lim));
        mlen += append_rec(meta + mlen, 0x5f, win, sizeof(win));
        mlen += append_rec(meta + mlen, 0x62, det, sizeof(det));
        plen = wrap_capimg(pkt, (u16)(200 + i * 5), meta, mlen);
        dispatch_stream(&stream, &pen, pkt, plen, &profile);
    }
    assert(pen.active_tool == 0);

    /* Re-enter tip hover then inject malformed packet -> immediate safe release */
    stream.controls.tool = 1;
    stream.controls.invert = 0;
    mlen = build_pos_block(meta, 6, 250, 20, 15, 0, 0);
    plen = wrap_capimg(pkt, 250, meta, mlen);
    dispatch_stream(&stream, &pen, pkt, plen, &profile);
    assert(pen.active_tool == BTN_TOOL_PEN);

    dev.count = 0;
    dispatch_stream(&stream, &pen, pkt, 3, &profile);
    assert(pen.active_tool == 0 && stream.malformed_reports == 1);
    return 0;
}
"""


@unittest.skipUnless(CC and shutil.which(CC[0]), "an available host C compiler is required")
class LinuxPenInputTests(unittest.TestCase):
    def test_configuration_and_event_sequences(self):
        with tempfile.TemporaryDirectory(prefix="sp11-pen-input-") as directory:
            scratch = Path(directory)
            linux = scratch / "linux"
            linux.mkdir()
            for name, contents in HEADERS.items():
                (linux / name).write_text(contents, encoding="ascii")
            fixture = scratch / "fixture.c"
            fixture.write_text(FIXTURE, encoding="ascii")
            executable = scratch / "test_pen_input"
            commands = (
                [
                    *CC, "-std=c11", "-Wall", "-Wextra", "-Werror",
                    "-I", str(scratch), "-I", str(SRC),
                    *(str(SRC / name) for name in ("g6ts_pen_input.c", "g6ts_pen_report.c", "g6ts_pen_tilt.c",
                                                   "g6ts_pen_position.c", "g6ts_pen_ccp.c")),
                    str(fixture), "-o", str(executable),
                ],
                [str(executable)],
            )
            for command in commands:
                result = subprocess.run(command, cwd=scratch, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_end_to_end_capimg_stream_to_evdev(self):
        with tempfile.TemporaryDirectory(prefix="sp11-pen-e2e-") as directory:
            scratch = Path(directory)
            linux = scratch / "linux"
            linux.mkdir()
            for name, contents in HEADERS.items():
                (linux / name).write_text(contents, encoding="ascii")
            fixture = scratch / "e2e.c"
            fixture.write_text(END_TO_END_FIXTURE, encoding="ascii")
            executable = scratch / "test_pen_e2e"
            sources = (
                "g6ts_pen_ccp.c", "g6ts_pen_position.c", "g6ts_pen_tilt.c",
                "g6ts_pen_pressure.c", "g6ts_pen_controls.c", "g6ts_pen_physical.c",
                "g6ts_pen_lifecycle.c", "g6ts_pen_motion.c", "g6ts_pen_report.c",
                "g6ts_pen_filter.c", "g6ts_pen_manager.c", "g6ts_pen_stream.c", "g6ts_pen_input.c",
            )
            commands = (
                [
                    *CC, "-std=c11", "-Wall", "-Wextra", "-Werror",
                    "-I", str(scratch), "-I", str(SRC),
                    *(str(SRC / name) for name in sources),
                    str(fixture), "-o", str(executable),
                ],
                [str(executable)],
            )
            for command in commands:
                result = subprocess.run(command, cwd=scratch, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
