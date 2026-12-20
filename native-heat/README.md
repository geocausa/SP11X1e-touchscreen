# Native HEAT pen ingress build

This experimental variant uses the production finger driver as its base. It
routes the `0xFF00` CCP sections in Col02 HEAT reports to the kernel pen
parser. Finger input continues through the existing `0x0100` heatmap path.

Build against a configured ARM64 kernel tree.

```sh
make -C native-heat KDIR=/lib/modules/$(uname -r)/build
```

The output is `dist/native-heat/<kernel-release>/mshw0485_touch.ko`. The
build stages its own source copy and leaves installation and boot selection
to a separate step. The module identifies itself as `native-heat-ingress`.
The offset-based patch verifies its production source against the archived
checksum before staging.

For native pen decoding and live Linux stylus input, supply the installed OLED
Windows processor when building.

```sh
make -C native-heat KDIR=/lib/modules/$(uname -r)/build \
    PEN_DLL=/path/to/TouchPenProcessor0C83.dll
```

The build verifies the local DLL hash and writes the OLED carrier maps, gains,
button/physical thresholds, edge-fit coefficients, tilt geometry, lifecycle
timing, motion gate, `FilterManager`/`PenPredictor` parameters, palm-rejection
sector geometry, border offset, bounds margin and report geometry to a
generated header in the build directory. When built with `PEN_DLL`, the driver
registers a separate direct-input pen device (`Microsoft Surface G6 Pen`,
`27388 x 18258` at `100` units/mm) alongside the existing touch device and
emits live `BTN_TOOL_PEN`, `BTN_TOOL_RUBBER`, `BTN_TOUCH`, `BTN_STYLUS`,
`ABS_X`, `ABS_Y`, `ABS_PRESSURE`, `ABS_TILT_X` and `ABS_TILT_Y` events. A build
without `PEN_DLL` counts complete HEAT windows in `pen_stream_stats` and does
not register an uncalibrated stylus device.

On a system running this variant, `pen_stream_stats` on the SPI device
reports complete position, pressure, digital button and physical tool
windows, lift notifications, malformed reports, and the most recent
position, pressure and digital button scan times. The
`physical_windows` count comes from complete type-9 HEAT windows.
A build with a profile also reports `button_pairs`, `button_messages`,
`button_code`, `physical_decoded`, `control_tool`, `control_invert`,
`phase_gate`, `pressure_decoded`, `pressure_value`, `contact_state`,
`position_decoded`, `position_x`, `position_y`, `tilt`, `azimuth`,
`reports_emitted`, `report_flags`, pen-aware palm counters
(`palm_pen_active`, `palm_radial_suppressed`, `palm_border_suppressed`,
`palm_near_tip_suppressed`), and decoded downlink metadata (`pen_id`,
`pen_id_valid`, `battery_percent`, `battery_charging`, `battery_valid`,
`local_id`, `local_id_valid`). The saved `button_code` is 0 for release, 1 to
use the physical selection, 2 for eraser selection and 3 for barrel selection;
digital eraser selection sets the host phase gate that latches on the next
non-lift window for the type-9 physical tool decoder. Type-10 button and
type-11 pressure windows decode all four native digital receiver modes (`0`
coherent bank 0, `1` coherent bank 1, `2` coherent/normalised with bank-1
retry, and `3` FSK with quiet-amplitude and clean-tone promotion). Type-11
role-5 pressure windows produce `pressure_value` (0..4096 or 65535 when
invalid) and `contact_state` (0 for hover, 1 for ink and 2 for unknown).
Type-6/7/8 position windows solve interior tip centroids, coarse hover
centroids, edge-antenna fits, tail-amplitude interference checks, ring fitting
and polar tilt (`tilt` and `azimuth` in centidegrees, or 65535 when
unavailable). Decoded windows run through the complete native `PenManager`
pipeline (`g6ts_pen_manager.c` + `g6ts_pen_filter.c`: border offset, bounds
margin, lifecycle/motion gates, position/pressure/tilt fusion, suspend
resolution, synthetic transition reports, adaptive EMA/Kalman/median/jitter-lock
`FilterManager`, edge-entry/clip/exit `PenPredictor` and coordinate
normalization) before dispatch to the Linux pen `input_dev`. Active pen
position, tilt and azimuth also drive `g6ts_pen_palm.c` (azimuth-sector radial
and near-tip palm suppression with a 500 ms stale-pen timeout so finger touch
outside the trailing-hand wedge coexists with pen input and touch is untouched
whenever no pen is active). Physical pen hardware verification on actual
strokes remains open.

Lift, suspend, recovery and malformed input clear the decoder state, release
the active Linux pen tool cleanly and retain cumulative counts. Pen-only HEAT
reports also reach this path. The parser validates all sections in a report
before committing state updates.

See [touch and pen status](../docs/TOUCH_PEN_PARITY.md) for the offline
position, pressure, tilt and report components.
