# Touch and pen stack audit — 2026-11-24

The [production-v1 candidate](../production-v1/README.md) provides verified
finger multitouch on the tested Surface Pro 11 OLED. Native pen processing has
an [offline prototype and Windows comparison tools](PEN_HASTA_RECEIVER_SPEC.md),
a kernel parser and position processing, and a Linux input adapter for
decoded reports. The live receiver and companion features remain open.

## Capability and evidence map

| Capability | Current Linux candidate | Remaining acceptance |
| --- | --- | --- |
| HID-over-SPI transport, attach, fault recovery | Implemented; isolated zero-cmdline cold boot (`test6`) and runtime touch have no transport/reset faults | Sustained soak, reset fault injection validation |
| Finger multitouch | Up to 10 slots, tracking, edge snap, merged-finger splitting, duplicate suppression | Keyboard cadence, edge/crossing/slow-drag regressions on final image |
| Contact size, touch pressure | Estimated from heatmap shape/signal | Calibration/accuracy comparison; these are not measured pen force |
| Geometry | Feature 0x06 parsed, 46x68 accepted, physical resolution set | Other panels/geometries unsupported; orientation flags are recorded, not a general orientation transform |
| Power management | OFF by default, asynchronous cold recovery; final Patch 8 cold-booted real `s2idle` + post-wake touch passed (`test7`, 147 ms post-exit init, +1,052 Heat frames, 0 resets); optional SLEEP/warm path | Repeated `s2idle` cycles and battery-draw measurements |
| Firmware-decoded fallback pen (`Col07`, report 0x01) | No Linux decoding/input path | Descriptor-verified packet layout and live pen test in fallback mode |
| Pen alongside HEAT multitouch (`Col02`, vendor section 0xFF00) | Experimental `native-heat` variant routes raw `0xFF00` CCP windows through the complete kernel pipeline (type-6/7/8 position, edge, coarse hover, ring & polar tilt; type-9 physical & type-10 digital buttons with phase gate; type-10/11 digital receiver modes 0–3; type-11 pressure & contact state; unhooked `PenManager` lifecycle, fusion, suspend queue, `FilterManager`, `PenPredictor` & report builder) into a live Linux `input_dev` when built with `PEN_DLL` | Live verification with a physical Surface Pen across real strokes, hover, pressure, tilt, buttons and soak |
| Pen hover/pressure/tilt/barrel/eraser | Wired end-to-end from raw Col02 CapImg frames to Linux `evdev` (`Microsoft Surface G6 Pen`) and verified 100% bit-exact against unhooked `TouchPenProcessor0C83.dll` in Unicorn and host C tests | Physical pen stroke accuracy, pressure feel, tilt calibration and long-run soak on hardware |
| Pen-aware palm rejection | Native `g6ts_pen_palm.c` implements Windows' oriented bearing (`0x46578`), azimuth-sector radial rejection (`0x48548`), 10 mm border rejection (`0x478c8`), adaptive shift (`0x46700`) and near-tip guard (`25` ant²) with 500 ms stale-pen timeout, wired into `native-heat` touch suppression and verified 100% in Unicorn | Live hardware verification with resting palm + pen + off-hand finger coexistence |
| Pen ID, battery, Bluetooth adaptation (`Col05`) | Native kernel downlink decoder (`g6ts_pen_controls.c`) decodes 32-bit Pen ID (ITU-T CRC-4), 7-bit battery percentage + charging flag, local ID and app ACK into `pen_stream_stats` sysfs, verified 100% against Windows `0x23E08` | Validate real pen downlink IDs/battery on hardware; BlueZ/HID Col05 auto-bonding remains separate |
| Tactile inking/haptics (`Col0A` and pen BLE) | No implementation | Verified commands, bonded BLE haptics device and application support |
| Dynamic display/posture feedback | Fixed display-on/slate/FastHostId attach values | Display/tablet-state provider, protocol validation and lifecycle tests |
| Touch/pen firmware updates (`Col06` / utilities) | No updater; current touch starts without CFU offers | Separate authenticated/versioned update design; not required for normal touch input |

Windows services and updater traffic are not automatically prerequisites for
Linux input. BLE pairing/haptics involve the Bluetooth stack and applications as
well as the digitizer; not every Windows function belongs in this SPI driver.

## What the new Windows material establishes

The owner's local `SP11-Touch-Driver-RE` documentation describes ten HID
collections, a Feature 0x05 fallback/HEAT mode switch, vendor `0xFF00` CCP records,
MPP 2.6/Hasta digital processing, feedback, BLE adaptation and power management.
It is local research evidence, not hardware acceptance of a Linux driver.

The accompanying C reconstruction was inspected locally. Its pen companion code
contains a fallback `Col07` report converter, CCP record summarizer, pen report
format helpers, BLE address derivation and command builders. It does **not**
implement a DFT-to-position/pressure/tilt receiver or the Hasta digital/state
pipeline. The HEAT plugin does not call such a receiver. Registering an empty pen
input device or interpreting magnitude data as decoded coordinates would not
complete pen support.

The `20/20 PASS` ARM64 report exercises helpers with inputs, including fabricated
pen reports and CCP records. It demonstrates those cases, not a real pen drawing,
pressure calibration, automatic Bluetooth pairing, or haptic output. The owner
has no pen available for live testing as of this audit.

The mode notes say `Col07` firmware-decoded pen is the fallback-mode path and
HEAT uses raw vendor records. Switching to fallback could sacrifice multitouch;
simultaneous firmware pen and HEAT must be demonstrated before relying on it.

## Conflicts that must stay visible

- Feature `0x70` is identified by the new notes as **Col05 host auto-bonding
  capability**, not a touch mode selector. The candidate sends its one-byte
  setup because prior Linux experiments found it prevents watchdog resets.
  Its existing comment claiming this avoids Col05 is therefore too broad.
  That one exchange does not implement BLE bonding or pen support.
- The older repository already contains more precise touch lifecycle/output
  investigations. A new high-level reconstruction or a radius-only palm helper
  is not proof of Windows processing parity. Keep proven facts separate from
  Linux heuristics and untested provider state.
- `test4` proves command/initialization progress; it contains zero touch frames.
  `test5` closes runtime finger operation, `test6` closes isolated zero-cmdline
  cold boot (`sp11-touch-final`), and `test7` closes a single real `s2idle`
  cycle plus post-wake touch on the cold-booted Patch 8 image (147 ms post-exit
  init, +1,052 Heat frames, zero resets). Sustained multi-cycle soak and pen
  support remain open.
- Sleep/OFF are write-only. The helper emulation case called a sleep "Ack"
  does not override the later protocol correction or turn write success into
  a device acknowledgment.

## Native HEAT path

The target is to keep Feature `0x05=1` and handle both data streams on the
same MSHW0485 HID-over-SPI connection. CapImg section `0x0100` carries the
finger heatmap. Section `0xFF00` carries vendor records, including pen antenna
measurements. The Hasta receiver would decode those measurements and publish
Linux pen events alongside the existing touch device. `Col07` can provide a
fallback-mode comparison during testing. The [IPTSD project](https://github.com/linux-surface/iptsd)
targets Intel Precise Touch and uses its own report formats. The SP11 uses its
own panel transport and report parser.

The offline inspector now understands the proposed antenna-magnitude and DFT
power layouts and can replay a local Windows Performance Analyzer SPB export:

```sh
python3 tools/inspect_pen_ccp.py --format spb-csv /private/capture.csv
```

The output inventories report IDs, window types, unfamiliar layouts, and
reports containing both a finger section and a pen-related record. A shared
report establishes packet co-occurrence only. Diagnostic or idle metadata can
be present without an active pen. Replay with labelled pen actions is required
to validate the proposed field meanings and the receiver's output.

The installed `TouchPenProcessor0C83.dll` and the 119-byte panel settings identify
the exact Windows configuration used for the offline checks. Synthetic DFT
windows using the OLED carrier map match its eight-symbol receiver and button
dispatch. Further comparisons cover pressure, antenna position, pen ID and
tilt, and the fields Windows prepares for the operating system. The
[receiver specification](PEN_HASTA_RECEIVER_SPEC.md) records the fixture inputs
and the limits of each check.

[`g6ts_pen_ccp.c`](../src/g6ts_pen_ccp.c) reads position records from the
existing CapImg vendor section. It checks record boundaries and window
identity, handles lift and exposes the signed DFT rows in wire bank order.
The receiver can use the borrowed rows during the same receive pass. The
tracker carries each bank's JNR position evidence and the per-chip ring
eligibility. The current port uses visible evidence and the caller's
lift or transport reset. The separate Windows cycle field is still being
traced.

Host C tests compare the parser against the offline decoder on 256 wire-format
blocks, including both JNR layouts and all supported DFT bank lengths. Another
512 frames compare the tracker through evidence refresh, expiry and lift.

[`g6ts_pen_position.c`](../src/g6ts_pen_position.c) accepts these decoded
position windows. It applies the mode-specific edge correction, checks peak
agreement, selects the initial tip or ring state and produces the provisional
ring estimate in fixed-point antenna units. The host test exercises 768
wire-format frames through the kernel parser and this preparation stage. The
local tuning exporter supplies the gain encodings needed by the integer
implementation. The same source conditions selected rows for the later
centroid fit using caller-supplied centers and edge anchors. The host
test checks 4,096 rows, and a comparison with the installed Windows
processor matched the complex residuals and both power arrays in 16,384
synthetic rows. The kernel also fits the ring before and after conditioning.
In 16,384 axis comparisons with Windows, it selected the same antennas
and matched valid positions within one Q32 unit. The replay exercises
conditioning and fitting after parsing raw windows. The standard tip fit
uses the selected model's exponent and converts its result to panel units
using local OLED geometry. The installed Windows processor and ARM64 C
runtime agreed with the kernel on all valid panel coordinates across
24,576 synthetic axes, including near-flat signals. The parser, position
processing and input adapter build against both ARM64 Surface kernel trees.
The [experimental ingress variant](../native-heat/README.md) routes these
windows from the production driver's Col02 receive path and records their
counts and scan times in `pen_stream_stats`. Tests cover mixed finger and
pen sections, pen-only reports, lift and report validation. The variant
builds as a separate ARM64 module. The native contact and tool state
still need to drive the Linux pen reports.

[`g6ts_pen_tilt.c`](../src/g6ts_pen_tilt.c) refits the ring on both axes,
checks the two panel margins and calculates polar tilt and azimuth in
centidegrees. Tests exercise this path after raw HEAT position decoding.
The installed Windows processor and ARM64 C runtime matched the kernel
on 32,768 offsets, including 8,192 rounding-boundary cases, and 8,192
prepared ring refits. The kernel also projects those angles onto the
Cartesian axes used by Linux.

[`g6ts_pen_report.c`](../src/g6ts_pen_report.c) formats the caller's prepared
receiver fields as a Linux pen report, including contact, barrel,
eraser, pressure, tilt and scan-time state. The Linux input test sends
its hover, contact and release reports through the input adapter.
The installed Windows comparison covered 8,192 sequential reports and
68,768 tilt projections. Report fields agreed except for 203
cardinal-direction Cartesian projections that differed by one
centidegree. Connecting live receiver state to this builder remains open.

[`g6ts_pen_lifecycle.c`](../src/g6ts_pen_lifecycle.c) handles the prepared
proximity gate, six receiver phases, and the loss and suspension counters.
[`g6ts_pen_motion.c`](../src/g6ts_pen_motion.c) checks the initial position
and then predicts motion from elapsed frames and the last accepted
velocity. The gate uses the installed OLED project's radii and speed gain,
read locally by `tools/read_pen_tuning.py`. The kernel uses integer
arithmetic to reproduce the processor's single-precision calculations.
The installed Windows receiver matched 32,768 sequential movement
decisions and stored states, and 16,384 prepared samples that ran through
both movement and lifecycle. The queue stage connects those states to
the report builder. It forces hover and transition states, assembles
the tool fields and issues one release when tracking returns to idle.
An additional 16,384 prepared inputs matched the Windows queue and
report builder across all six phases, including tip, barrel and eraser
flags. Run these comparisons with
`python -m tests.replay_pen_motion /path/to/TouchPenProcessor0C83.dll`
in an environment with Unicorn. Supplying the native qualifiers,
coordinate adjustments from live HEAT and dispatching reports to Linux
input remain open.

[`g6ts_pen_controls.c`](../src/g6ts_pen_controls.c) assembles the button
message from two demodulated HEAT windows. It checks parity and symbol
strengths, reproduces the native button hold during weak reception, and
combines the digital result with the receiver's physical tool state.
The installed processor matched 8,192 paired windows, 16,384 button-hold
updates and 16,384 tool-selection updates. The host test passes these
tool values into the lifecycle and checks the resulting Linux report
flags. Run the installed-processor comparison with
`python -m tests.replay_pen_controls /path/to/TouchPenProcessor0C83.dll`.
The kernel extracts the eight button symbols from complete type-10 CCP
blocks on the aligned mode-3 path. The installed Windows processor matched
1,024 raw type-10 windows and 512 paired button messages. The replay runs
the original CCP parser, frame builder and carrier decoder. It uses a
raw type-6 block to select the mode that the type-10 blocks inherit.
The experimental ingress uses the 32-bit sequence from the start of
`0x5F` to restart pairing when the sequence changes. Its optional local
OLED profile drives button decoding and exposes the decoded counts and
selection in `pen_stream_stats`. The comparison exercises the original
manager and digital dispatcher on 1,006 synthetic raw windows and 494
paired results, including repeated IDs and omitted halves. The manager
takes the role and qualifier from the active detector in `0x62`. The
ingress feeds only type-10 windows whose detector identifies button role
4 into the paired decoder.

[`g6ts_pen_physical.c`](../src/g6ts_pen_physical.c) handles the parallel
physical button and invert path. It uses the phase of the centre sample
against the reference saved from detector 0 and the powers of the first
four DFT rows. It reproduces the three-frame mode-3 hold, legacy word
integrity checks, fragment assembly, and the receiver's tool fields. The
installed DLL matched 30,228 prepared samples, including gain boundaries,
conflicting fragments and reset behavior. A second replay ran the original
parser, frame builder and physical tool receiver on 1,024 raw type-9
windows and 147 detector-0 reference windows. It checked both JNR formats,
wire bank order, centre powers, phase and the resulting tool fields.
Run both comparisons with
`python -m tests.replay_pen_physical /path/to/TouchPenProcessor0C83.dll`.

The experimental driver now decodes type-9 physical tool windows alongside
paired type-10 digital buttons and detector-0 phase references when built with
the local OLED profile, exposing `physical_decoded`, `control_tool`,
`control_invert` and `phase_gate` in `pen_stream_stats`. The host phase gate
comes directly from the digital button control update when eraser selection
(`code == 2`) is active, and latches in the physical receiver on the next
non-lift window until reset. An end-to-end replay exercised both paths together
through the original CCP parser, frame builder, host phase-gate copy, receiver
latch, physical decoder and manager controls across 370 digital button windows
and 192 physical windows, plus all 16,384 sequential control updates.
Connecting position, pressure and tilt into the lifecycle and Linux input
remains open.

[`g6ts_pen_pressure.c`](../src/g6ts_pen_pressure.c) consumes the two banks
of a type-11 pressure window. It reuses each bank's cached index when
usable bins disappear, merges the two estimates and identifies when to
request digital refinement. The kernel decodes six digital symbols on
the aligned, two-bank OLED FSK path and uses their strengths to decide
confidence. It handles hybrid and digital-only pressure and scales the
identity curve for report assembly. The comparison with the installed Windows processor matched 32,640 bank
estimates from 16,384 synthetic CCP windows, 61,440 refinements and 1,053
scaled values. A further 1,024 raw digital pressure windows and 12,288
confidence/refinement/scaling cases matched. The experimental driver now
decodes type-11 role-5 pressure windows directly into `pressure_value` and
`contact_state` (hover, ink or unknown), including rejected-qualifier
reference-power checks and `0x62[11]` digital-only mode, matching the
installed Windows receiver across 1,024 sequential raw type-11 wire windows
(`python -m tests.replay_pen_pressure_wire /path/to/TouchPenProcessor0C83.dll`).
Alternate carrier paths, custom curves and live input dispatch remain open.

[`g6ts_pen_manager.c`](../src/g6ts_pen_manager.c) and
[`g6ts_pen_filter.c`](../src/g6ts_pen_filter.c) connect the live decoded
position, pressure, tilt and control outputs into the complete native Windows
`PenManager` stages: coarse-vs-standard position selection, OLED border offset
(`+100, +103`), out-of-bounds margin (`400`), `g6ts_pen_lifecycle_track`,
interleaved position/pressure/tilt/SNR fusion (3-point cubic Hermite position
and SNR interpolation, integer pressure interpolation with drop backfill, and
4-tap circular tilt/azimuth interpolation), the suspend resolution queue,
synthetic HID pre-touch / tip-up / tool-flip transition reports, pure-integer
IEEE-754 `FilterManager` (velocity-adaptive 4-band EMA, 2×2 decoupled Kalman
filter, 10-frame EMA↔Kalman blend, tilt-offset EMA, stationary jitter lock,
79-entry sliding-window median + wraparound EMA on tilt/azimuth, and pressure
deadband EMA), `PenPredictor` (edge-entry lookahead, boundary ray clipping and
edge-exit extrapolation), report formatting via `g6ts_pen_build_report`, and
outer-span coordinate normalization. Replayed against **unhooked** Windows
`PenManager::Process` (`0x0AD98`) across 25 randomized and adversarial
multi-phase strokes (`978` frames, `896` reports), every output report matched
Windows 100% bit-for-bit (`python -m tests.replay_pen_manager_wire /path/to/TouchPenProcessor0C83.dll`),
`replay_pen_position_wire` matched all `1,024` raw type-6/7/8 windows,
`replay_pen_pressure_wire` matched `1,024` mode-3 + `512` multi-mode (`0..3`)
type-11 windows, `replay_pen_button_wire` matched `1,006` mode-3 + `512`
multi-mode (`0..3`) type-10 windows, `replay_pen_controls` matched paired
button/hold/tool updates plus `320` Pen ID (CRC-4), `54` battery, `8` app-ACK
and `8` Local-ID downlink cases, and `replay_pen_palm` matched `4,144`
bearings, `4,096` radial sector decisions, `2,048` border decisions and `128`
adaptive shift steps against Windows 100%.

[`g6ts_pen_palm.c`](../src/g6ts_pen_palm.c) implements Windows' pen-driven
azimuth-sector radial and 10 mm border palm rejection plus the near-tip
proximity guard (`25` antenna² units) in pure integer/soft-float arithmetic,
wired into `native-heat` touch emission with a 500 ms stale-pen timeout so
touch is unaffected whenever no pen is active and off-hand fingers outside the
trailing-hand wedge coexist with active pen input.

[`g6ts_pen_input.c`](../src/g6ts_pen_input.c) maps decoded samples to a
separate direct-input pen device (`Microsoft Surface G6 Pen`). In the
`native-heat` build with `PEN_DLL`, the driver configures the device with the
OLED project's `27,388 x 18,258` logical bounds and `100` units/mm resolution,
dispatches every report emitted by `g6ts_pen_stream_ingest`, updates the live
pen-palm tracker, and calls `g6ts_pen_input_release` / `g6ts_pen_palm_reset`
on lift, suspend, reset, recovery and malformed reports. Host C tests exercise
both synthetic adapter sequences and full raw Col02 CapImg streams through
`g6ts_pen_stream_ingest` into recorded Linux `evdev` events. Live verification
with a physical Surface Pen remains open.

## Concrete work needed to finish pen

1. Use a real compatible pen to obtain matched raw CCP streams and decoded
   Windows pen output: hover, contact, varying force, X/Y tilt, barrel/eraser,
   out-of-range, multiple panel positions and reset/resume. Preserve firmware,
   descriptor, calibration identity and timestamps. Keep captures private.
2. Recover how each live window supplies the prepared measurements, thresholds,
   reference settings and receiver mode used by the tested algorithms. Replay
   the paired recordings and compare position, tilt, pressure and digital
   messages against Windows before feeding them to Linux input.
3. Implement a bounded kernel receiver and connect it to the Linux input
   adapter with descriptor-derived axis geometry. Test malformed frames,
   lost/reordered windows, duplicate timestamps, pen lift and reset/PM.
4. Add pen-aware palm handling from valid proximity/position data, with stale-pen
   timeout and finger/pen coexistence tests. Do not suppress fingers based only
   on the presence of an arbitrary pen-related CCP record.
5. Treat battery/identity, optional BLE bonding and haptics as separate tested
   integrations. Firmware updating is a separate feature with its own evidence
   and recovery requirements.

`tools/inspect_pen_ccp.py` can inventory bounded vendor streams offline. It emits
record metadata and known general fields, **not pen coordinates**, and is not a
runtime dependency. Its synthetic tests demonstrate parsing boundaries only.
This makes the missing evidence inspectable without pretending to supply a pen
receiver.

An offline clean-room mathematical specification of the MPP 2.6 ("Hasta")
receiver algorithms (CCP `0x5B`/`0x5C`/`0x5F`/`0x62` layouts, `WindowType 6..11`
slot allocation, 3-point/5-point antenna centroids, tip-to-ring tilt/azimuth and
HID Cartesian projection, 10-entry frequency pressure + hybrid 10-bit digital
unwrapping, Extended Hamming(16,11) odd-parity check, ITU-T CRC-4 `x^4+x+1`,
buttons/battery/Pen ID reassembly, and azimuth-sector radial palm rejection) is
documented in [PEN_HASTA_RECEIVER_SPEC.md](PEN_HASTA_RECEIVER_SPEC.md) with an
offline reference prototype in `tools/pen_hasta_prototype.py`. **Both remain
unvalidated against a physical Surface Pen** and are not wired into the Linux
kernel driver; real pen captures and live verification are still required.

## Provenance and publication boundary

The source snapshot and eight patches come from the owner's GPL-2.0 kernel work;
the classifier header already exists byte-for-byte in the public repository.
No decompiled OEM code is copied into this update. Windows DLL/SYS/firmware,
recovered C exports, reconstructed Windows plugin sources and raw Windows traces
remain local. Linux validation stats are included separately. Protocol findings
above are independently summarized; no new vendor implementation is published.

A hashed local-evidence index is included in
[production-v1/windows-evidence-index.json](../production-v1/windows-evidence-index.json).
It records the documents/reconstruction inspected without including their data.
