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
    struct event events[32];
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


if __name__ == "__main__":
    unittest.main()
