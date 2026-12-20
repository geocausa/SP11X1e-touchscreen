# SP11 OLED MPP 2.6 ("Hasta") Pen Receiver & `Col07` Technical Specification

> **Status: Offline Clean-Room Research Specification (Not Yet Validated on Physical Pen Hardware)**
>
> This specification documents the mathematical algorithms, wire layouts,
> calibration constants, error-detection codes, and palm-rejection geometry for
> the Surface Pro 11 OLED (`MSHW0485`, `VID=0x045E`, `PID=0x0C83`) pen stack.
> It is an independently authored clean-room engineering reference intended to
> accelerate Linux pen bring-up once a physical Surface Pen is available.
> **No kernel driver behavior is changed by this document, and no physical pen
> testing has been performed yet.**

The Windows installation for the tested OLED unit registers the ARM64
`TouchPenProcessor0C83.dll` version `26.6.139.0`. Its installed copy and the copy
in the Windows research archive have identical SHA-256 hashes. The saved
Windows `Heat\CurrentParams` registry payload also matches all 119 bytes of
this unit’s captured Feature `0x06`. Both report 46 rows by 68 columns,
273.89 × 182.59 mm, and orientation byte `1`. Those checks establish the unit
and processor used for the offline comparisons below.

---

## 1. Two Pen Operating Modes

| Mode | Controlled By | Touch Path | Pen Path |
| --- | --- | --- | --- |
| **Fallback (`PRE_OS`)** | `Col02 Feature 0x05 = 0` | `Col04` (`RepID 0x40`, 6B single-touch) | **`Col07` (`RepID 0x01`, 16B standard HID Pen)** decoded on-chip by firmware (`X 0..9600`, `Y 0..7200`, `Pressure 0..4096`, `XTilt/YTilt -90..+90 deg`, `ScanTime`, `Tip/InRange/Barrel/Invert/Eraser`) |
| **HEAT (Normal)** | `Col02 Feature 0x05 = 1` | `Col02` CapImg `0x0100` (`46x68` capacitive heatmap) | **`Col02` CapImg `0xFF00` (CCP sub-sections)** streaming raw antenna magnitudes, DFT windows, and metadata for host-side MPP 2.6 ("Hasta") decoding |

**Bring-up recommendation when a physical pen is available:**
1. First test `Col07` (`Feature 0x05 = 0`) to confirm basic stylus coordinates/buttons and verify whether firmware ever emits `Col07` alongside HEAT or strictly in fallback mode.
2. Then capture paired raw `0xFF00` CCP frames on Linux + OS pen reports on Windows to validate the host-side Hasta receiver equations below against real hardware before writing any kernel pen driver.

---

## 2. CapImg `0xFF00` CCP Sub-Section Wire Format

After stripping the 7-byte CapImg section header (`u32 Size, u16 0xFF00, u8 Version`), the vendor payload contains up to 100 concatenated CCP sub-sections:

```text
Offset  Size  Field
+0x00   u8    SectionId    (0xFF = padding/end; SectionId==0 && PayloadSize==0 = end)
+0x01   u8    Flags
+0x02   u16   PayloadSize  (LE byte count following this 4-byte header)
+0x04   ...   Payload      (advance offset by 4 + PayloadSize)
```

### 2.1 Core Pen CCP Sections

| `SectionId` | Role | Exact Payload Size / Layout |
| :---: | --- | --- |
| `0x57` | General pen frame metadata | **64 bytes (`0x40`)**: `+0x04 u32 FrameCounter`, `+0x08 u32 Timestamp`, `+0x0C u16 CycleMode`, `+0x0E u8 LfGain`, `+0x0F u8 HfGain`. |
| `0x58` | Pen JNR metadata | **96-byte payload**. Frequency masks are little-endian `u16` values at payload offsets 50 and 52 in DFT wire-bank order. |
| `0x59` | Noise and reference amplitudes | **64-byte payload** containing 32 little-endian `u16` values. |
| `0x5A` | Window selection and reference powers | **148-byte payload** beginning with 32 little-endian `u32` values. Position row selectors are at offsets 136–139. Window type and ID are at offsets 145 and 146. |
| `0x5B` | Antenna magnitude arrays | **`(shortAnt + longAnt + 2) * 4` bytes** (or half-resolution `((short>>1) + (long>>1) + 2) * 4`). On SP11 OLED (`46x68`): 8-byte prefix (`+0x08 u8` mode/flags) followed by `u32[46]` short-axis (row) magnitudes and `u32[68]` long-axis (column) magnitudes. |
| `0x5C` | Complex DFT window | **`12 + 96 * NumOfFreq` bytes**: `+0x04 u32 Timestamp`, `+0x08 u8 NumOfFreq`, `+0x09 u8 WindowId`, `+0x0A u16 Status`, `+0x0C u8 Meta`, `+0x0D u8 WindowType`, followed at `+0x10` by two axis banks of `48 * NumOfFreq` bytes each (`48` bytes per frequency bin; `u32` squared power at entry `+0x04`). |
| `0x5D` | Antenna ranges | **12-byte payload** with the inclusive low and high antenna numbers for each wire bank at payload offsets 4–7. |
| `0x5F` | Window metadata | **16-byte payload**. Pairing sequence at payload offset 0 (little-endian `u32`), window ID and type at offsets 4 and 5. Two auxiliary bytes follow. |
| `0x62` | Pen detection | **16-byte payload**. Bytes 0–11 carry receiver data. Chip index, window ID, and window type are at offsets 12, 13, and 14. |
| `0x63` | Pen lift notification | **4-byte payload**. Payload offset 0 carries the reason byte. The native lift flag is true only for value `1`. |
| `0x80` | Pen JNR metadata v2 | **100-byte payload**. Frequency masks are little-endian `u32` values at payload offsets 52 and 56 in DFT wire-bank order. |
| `0x81` | Digital reference thresholds | **16-byte payload** containing eight little-endian `u16` values. |

### 2.2 `WindowType` to Role & Slot Allocation

Active pen windows use `WindowType` values `6..11`, mapped into 7 per-frame slots (`0..6`):

| `WindowType` | Role ID | Slot Index | Notes |
| :---: | :---: | :---: | --- |
| `6` | `0` | `0` | Selects the receiver mode and resets the type-10 window ID latch |
| `7` | `1` | `1` | Position window with a separate two-symbol carrier table |
| `8` | `2` | `6` | Auxiliary / ring or secondary window |
| `9` | `3` | `2` | Tip / primary carrier window |
| `10` | `4` | `3` or `4` | Eight-symbol downlink halves with the saved receiver mode. Slot 3 takes the first window ID and slot 4 takes a different ID |
| `11` | `5` | `5` | Secondary / pressure window |


### Native wire replay

The `0x5A`, `0x5C`, `0x5F`, and `0x62` handlers all call the same slot router.
Some frames carry metadata before their DFT payload, so replay routes all four
record types in wire order. For `0x5A`, the 148-byte payload carries the window
type and ID at payload bytes 145 and 146. A type-6 record arms the latch and the
next type-10 record chooses the ID for slot 3. The type-10 slot is unknown if a
capture starts mid-cycle. Replay also forgets the latch on a recorded reset,
an effective pen lift, or a malformed routing record until another type 6 is
seen.

The final lift notification in a CCP block supplies that block's flag.
A true flag makes the Windows frame ready even in a block without DFT.
The block parser clears the flag for unsupported lift lengths. Capture
replay emits the last notification per block under `lift_notifications`,
including blocks with no DFT. A true flag resets replay routing after the
block, so later windows in the capture cannot inherit that pen cycle.
The original parser and frame builder matched all 256 reason values, nine
two-notification blocks and six malformed lengths.
When a lift-only frame reaches the Windows manager's reset branch, the
receiver consumes the flag, clears the position hold counters, and marks
both angles unavailable. The manager returns no fresh pen sample for that
frame. The oracle ran the reset branch with four initial hold states and
substituted the OS feedback calls.

The frame builder accepts a pressure slot once the four routed records have
set its readiness bits. JNR, `0x59` noise data, and `0x5E` antenna data set
the three required frame-level bits. The `0x5F` handler provides the role that
the digital pressure receiver uses. The verifier checks twelve record
handlers against the original Windows dispatch table and compares 256
`0x62` packets. Each pressure fixture then runs through the original CCP
block parser, its registered record handlers, and the frame builder.

The Windows handler copies detection bytes 0–8 and 11 to shared fields in
the routed slot. It stores bytes 9 and 10 in two arrays indexed by the
chip byte. The handler accepts chip indices 0–8. The frame builder forwards
the shared bytes, the selected chip, and that chip's two values. The
oracle checks the slot copies for valid packets in the 256-packet routing
set and the frame copies on 256 position fixtures. Capture replay keeps
the 12 raw bytes under `detections` with their wire locations, including
reports without a DFT window.

The Windows parser resets pressure slot and frame readiness at the start of
each CCP block. Splitting a complete fixture into two parser calls fails to
produce a pressure frame at all seven record boundaries. Replay therefore
keeps records within their CCP section. The type-10 window ID latch is
separate from frame readiness and persists across successive blocks.

The DFT replay preserves both banks in wire order. Each 48-byte bin contains two
32-bit fields, followed by nine signed real and nine signed imaginary samples
and four signed antenna bytes. The row shape also appears in the
[IPTSD DFT protocol description](https://github.com/linux-surface/iptsd/blob/master/src/ipts/protocol/dft.hpp).
The packet envelope and slot state here come from the MSHW0485 driver. Replay
limits each bank to 16 bins and preserves the 16-bit window status as a raw
value. The pressure decoder gets its per-bank frequency masks from the JNR
metadata. Windows’ JNR handlers place the masks in the prepared frame, and
the pressure input builder copies them to its two bank fields. Replay also
keeps the raw digital receiver mode byte from JNR payload offset 92 in
`0x58` and offset 98 in `0x80`. The Windows pressure symbol receiver
uses this field to select its demodulation path. The FSK comparison uses
mode 3.

```sh
python3 tools/inspect_pen_ccp.py --format spb-windows /private/capture.csv
python3 tools/check_pen_window_oracle.py /private/TouchPenProcessor0C83.dll
```

The first command emits one JSON line per HEAT report carrying a DFT window,
JNR metadata, or reference measurements, plus stream reset and parse-error markers.
Each window includes its source CSV
line through the enclosing report, wire slot if known, scan time, optional frame
counter, and raw measurements. The second command verifies the candidate slot
router and wire extraction against the same hash-checked OEM DLL used by the
pressure tests. It matched 518 synthetic routing calls and 187 synthetic DFT
packets, including zero and 16 bins per bank, routed bank contents, and
unrecognized window types. This test establishes the bytes the Windows handler
copies and the slots it selects. Another 256 synthetic JNR and DFT packet
pairs matched from the original wire handlers through the per-bank coarse
pressure estimates, the merged result, and the selected digital refinement bin.
The routing comparison supplies the pressure mode, then intercepts the
digital receiver call to check its input. A second pass runs the
original pressure entry point and matches the final internal pressure on all
256 packet pairs. In 128 cases the original descriptor builder and FSK
receiver decode bits and signed correlations from the same assembled DFT rows
that supply coarse pressure. In those cases the original handlers also read
the amplitudes, powers, and thresholds from `0x59`, `0x5A`, and `0x81` records.
Replay preserves these arrays under `reference` at their source records.
The other 128 cases use prepared correlations to test confidence boundaries.
Replay preserves each JNR record location and the full mask width. A live
recording is still needed to verify the transport layout used by the panel
during hover, drawing, and lift.

For offline pressure FSK decoding, extract the OLED project settings once and
pass the local JSON to the capture tool.

```sh
python3 tools/read_pen_tuning.py /private/TouchPenProcessor0C83.dll > /private/pen-tuning.json
python3 tools/inspect_pen_ccp.py --format spb-windows --pressure-tuning /private/pen-tuning.json /private/capture.csv
```

The Python decoder writes `pressure_fsk` with six bits and their signed
strengths on a complete type-11 window. It currently requires one unambiguous
CCP section, explicit thresholds, and the verified FSK branch with both banks
available. The capture tool uses the JSON during replay. The DLL is needed
once to extract the carrier map for this OLED project.

The original processor and Python agreed on all 64 six-bit patterns with
different carrier strengths and patterns across the two banks. The checks
varied the reference amplitudes and thresholds, and repeated the comparison on
128 synthetic wire frames assembled through the registered record handlers.

---

## 3. Position Receiver: 1D Antenna Centroid Estimators

For window types 7 and 8, Windows reads the four position row selectors from
`0x5A`. The first pair selects the primary row in each wire bank. The second
pair selects the secondary row in each bank. `0x5D` supplies the usable
antenna range for each bank. The capture tool exposes these bounds under
`antenna_regions`. A matching `0x5C` window carries the signed complex
samples and the first, last, and reported peak antenna numbers for each row.
When the complete nine-sample rows are within their ranges, replay exposes
their squared powers and antenna indices under `position_inputs`.

The position preparer also checks each primary row's reported peak against
the strongest sample after edge correction. Equal powers select the first
sample, including all-zero rows. Its combined flag requires both banks to
agree. Replay exposes this as `primary_peaks_match` whenever all four
selected rows can be prepared. The original checker matched on 1,024
synthetic rows, and the combined flag matched on the same 256 wire
fixtures used for position preparation. Separate receiver gates determine
whether a matching peak is enough to produce a sample.

The original Windows parser and position preparation matched both groups in
both banks on 128 synthetic wire frames. For the same frames, the oracle fed
the prepared primary rows into the Windows standard interior tip branch
and compared both centroids and their single-panel coordinate conversion
with `standard_tip_position()`. It used prepared receiver states for modes 0
and 1 across both window types. The oracle ran the Windows mode selection
and pen model selection before the two-axis centroid branch. The exponents
are specific to each model class, mode and bank. All four model classes
use the OLED project block in the hash-checked local Windows DLL.
`tools/read_pen_tuning.py` can read those exponent pairs locally.

The unit conversion rounds each centroid using the bank's single-precision
scale, a fused multiply-add with a 0.5 offset, and truncation to an integer.
The Windows initializer selects the active panel geometry from the OLED
project block. For a single panel, each scale is its usable logical span
divided by its antenna count minus one. The oracle executes the original
geometry selection and initializer, matches both installed scales bit for
bit, and uses them for the interior frame checks. The scale and its
geometry inputs can be read locally with `tools/read_pen_tuning.py`.
Full position replay still needs the later estimator branches and the
receiver's position adjustments before host formatting.

The prepared position flags have a per-bank hold counter. On prepared
windows in states 1 and 2, a valid primary detection or a refresh flag
sets that bank's counter to 20. When those two inputs are absent, a live
counter supplies primary and secondary evidence and decrements. After
expiry, a separate flag can preserve secondary evidence alone. Other
window states leave the counters alone. The Windows comparison covers
4,096 consecutive prepared frames, including hold expiry and interrupted
sequences.

Both JNR layouts supply the position evidence as six adjacent byte pairs in
wire bank order. In `0x58` these start at payload byte 54 and in `0x80` they
start at byte 60. The pairs carry primary and secondary presence, primary
and secondary rejection, hold refresh, and secondary retention. The order
within each pair is bank 0 then bank 1. A nonzero byte sets its flag. The
frame builder selects `0x57` payload byte 10 for the gain on windows 7 and
8. Those window types produce receiver states 1 and 2 respectively. The
native descriptor copies the cycle state from a separate field whose wire
source remains open. A supplied cycle state of 1 arms a latch. The first
subsequent cycle state 2 or 3 clears both counters before applying the
current frame's evidence, even when state 0 appears between them.

The oracle runs both JNR handlers, the native frame builder and descriptor,
and the original cycle and hold routines on 512 consecutive synthetic CCP
frames. The fixtures vary the gain on the wire and supply the separate cycle
field after assembly. Capture replay exposes the effective flags and counters
under `position_tracking` with the visible evidence and without a cycle change.
It clears its history on effective lift, transport reset or a position frame
it cannot assemble.

The installed OLED project bypasses an optional extra edge check in the
position receiver. The oracle ran the original initializer and gate for all
256 values of its frame-mode byte. The peak agreement and boundary power
corrections described above still apply.

Receiver states 1 and 2 select centroid mode 1. They initialize the
position state codes to 2 when a ring signal is available and either
the project prefers the ring or neither bank has valid primary evidence.
Otherwise they set the state codes to 1. Receiver states 0 and 5 select
centroid mode 0 and state code 4. Other receiver states select mode 3 and
state code 5. A missing position signal forces state code 5 on both axes.
The original branch and replay matched all 8,192 combinations of receiver
state byte, signal validity, ring availability, project preference and
the two primary validity flags.

For positions on this OLED project, the Windows receiver reads `0x62`
payload byte 10 and stores it under the record's chip index. Receiver state
1 consults entry 1 and state 2 consults entry 2. Codes 2–4 disable the ring
rows. Other codes keep them eligible. Native position preparation passes
this eligibility and the primary peak agreement into the initial mode
decision. With this OLED project's ring preference, both banks start in
state 2 when the ring is eligible, in state 1 when it is disabled, or in
state 5 when the primary peaks disagree. The same 512 fixtures compare
those three outcomes through the original selection and descriptor routines.

```sh
python3 tools/read_pen_tuning.py /private/TouchPenProcessor0C83.dll > /private/pen-tuning.json
python3 tools/inspect_pen_ccp.py --format spb-windows /private/capture.csv \
  --position-tuning /private/pen-tuning.json
```

The replay chooses the edge correction mode automatically and emits the
initial centroid mode and bank states under `initial_position`. A capture
starting midstream may lack the detection entry for a receiver state. Replay
waits for that entry and discards cached entries at lift, reset, and windows
outside the tracked sequence.

When a position window has valid primary peaks and the ring is eligible, the
receiver first estimates the ring from samples 2–6 of each corrected secondary
row. It takes the single-precision square root of each power, truncates to an
integer amplitude, and subtracts the smallest amplitude in the five-sample
span. The antennas are counted from the **first antenna in the primary row**.
Windows accumulates the weighted sum and divides by the total in single
precision. A zero total in either bank changes both state codes to 6 and
leaves the provisional XY pair unset. This stage precedes the later
conditioned fit.

The original routine matched on 2,048 prepared row pairs and followed the
same decision on 213 synthetic wire frames with valid primary peaks and
eligible ring rows. Replay exposes these two antenna coordinates and the
resulting state under `initial_position.provisional_ring` and
`initial_position.bank_states_after_ring`.

The kernel position preparation mirrors this calculation with integer
arithmetic. It takes the panel's binary32 gain encodings from
`position_edge_gain_bits_by_mode` in local tuning output. It rounds measured
power and edge multiplication separately, and reproduces the provisional
ring's square-root and moment rounding before expressing the coordinates
in signed Q32 antenna units. The host C tests compare 768 complete synthetic
wire frames through bank extraction, edge mode and powers, tip and ring
selection and the provisional estimate. This stage prepares measurements for
the later fit and report assembly.

For rows crossing an antenna boundary, Windows estimates the missing powers
from a reference sample adjacent to the boundary. It uses the mode-specific
gain for the low or high edge of that bank. The lower edge decreases from
the usable boundary, and the upper edge decreases from the reported peak.
The independent replay matched both the corrected and measured arrays on
128 additional synthetic wire frames, across both edges and all four gain
table modes. The measured array is zero outside the usable range.

The Windows edge mode selector squares the real and imaginary center samples
of frequency row zero in each bank and uses the larger of those two powers.
The installed OLED project provides the upper and lower thresholds. A power
above the upper threshold selects mode 0, a power above the lower threshold
selects mode 1, and lower powers select mode 2. Windows divides both thresholds
by four with integer truncation outside prepared slots 1 and 2. The oracle
matches 72 threshold cases and follows the 128 clipped wire frames from the
original parser through mode selection and corrected powers.

With the prepared tracking flags and antenna centers supplied, the position
receiver removes the complex baseline before estimating the tip position.
The linear fit subtracts a line between the two outer samples. Inside the
usable antenna range, a center within one fit radius of a boundary selects
the edge path. That path may subtract the far endpoint over the fit
interval or use a fixed in-panel reference for the nonzero measured
samples. A center displaced past the boundary still uses the linear fit.
Primary rows use a three-antenna radius and secondary rows use four. The
receiver rounds each real and imaginary residual independently before recomputing
power. The oracle matched the conditioned complex rows, both power arrays,
and the resulting standard tip centroids on those same 128 edge wire
frames. It also matched pre-orientation panel units for the nonnegative
centroids. The test supplies both antenna-bank flags and exercises both
edge directions, four model classes, and two standard centroid modes.
An additional oracle check covers 2,048 prepared rows with shifted centers.
The kernel implementation uses integer arithmetic to preserve the
binary64 interpolation and residual rounding at half-sample boundaries.
It produces the residual complex samples and both power arrays for the
later centroid stage.

To enable edge correction in capture replay, extract tuning JSON with
`tools/read_pen_tuning.py` and supply the known Windows edge mode for the
capture. The capture tool still takes an explicit edge mode because it also
accepts windows outside the tested selector path. Edge mode is independent
of the JNR digital receiver mode and the interior centroid mode. Corrected
rows contain `powers` and `measured_powers`.

```sh
python3 tools/inspect_pen_ccp.py --format spb-windows /private/capture.csv \
  --position-edge-tuning /private/pen-tuning.json --position-edge-mode 0
```

The DFT peak helper scans a bounded range of the signed real and imaginary
samples in a `0x5C` row. It picks the first sample with the largest `real² +
imaginary²` and returns its index and power. An all-zero range returns the
starting index and zero power. Selecting the row and the range for each pen
state is a separate step.

The standard ring path selects the first three-sample window with the highest
sum of amplitudes. Its midpoint is the candidate ring center. Windows adds
the local center offset to the reported ring antenna number. At least two
antennas inside the usable range, it fits five samples from the corrected
amplitudes. A prepared edge flag allows a fit using measured amplitudes near
or beyond that margin. For the second pass, Windows searches the
baseline-conditioned powers while retaining the first pass's amplitude rows
for the fit. The oracle matched both ring centers, the edge-fit flag, and
both centroids on 1,024 synthetic cases per pass. Initial estimates also
matched on 256 assembled wire frames and second-pass estimates on the 128
edge frames. The kernel fitter takes that same prepared eligibility flag
and keeps the initial amplitudes when searching the conditioned powers.
The independent integer implementation matched Windows antenna
selection and the edge path over 16,384 axis comparisons. Its
representable coordinates were within one signed Q32 step. Two synthetic
fits with almost zero total weight produced coordinates outside signed
Q32 and return invalid. Selecting which result to emit and applying the
report's tilt validity gates still require receiver integration.

Given a peak antenna index `k_peak` and local squared-power samples `P[i]` along an axis, three baseline-subtracted centroid estimators are used depending on signal regime (tip vs. interior ring vs. wide-beam hover):

1. **3-Point Power-Weighted Centroid (Standard Tip):**
   With configurable exponent `p` (effective power exponent `e = p / 2`, so `p = 2.0` uses linear power `P` and `p = 1.0` uses amplitude `sqrt(P)`):
   - `v_L = P[k_peak - 1]^e`, `v_C = P[k_peak]^e`, `v_R = P[k_peak + 1]^e`
   - `base = min(v_L, v_C, v_R)`
   - `w_L = v_L - base`, `w_C = v_C - base`, `w_R = v_R - base`, `S = w_L + w_C + w_R`
   - If `S == 0`, return invalid (`-1.0`); else:
     `pos = ((k_peak - 1) * w_L + k_peak * w_C + (k_peak + 1) * w_R) / S`

   The kernel evaluates fractional powers with integer arithmetic and uses
   measured, baseline-conditioned samples for this fit. The local tuning
   exporter supplies `standard_position_exponent_bits_by_model` and the
   two `position_panel_geometry.scale_bits` encodings. The Windows
   oracle tools accept `--ucrt` with the installed ARM64
   `Windows/System32/ucrtbase.dll` to execute the original `pow`
   import. Across 16,384 ordinary and 8,192 deliberately near-flat
   synthetic axes, the kernel matched Windows validity and integer panel
   coordinates. The largest near-flat difference before scaling was
   962 Q32 units, or about 0.000000224 antenna intervals.

2. **5-Point Squared-Amplitude Interior Ring Centroid:**
   From a 9-sample local amplitude window `a[0..8]`, compute `s[i] = a[i]^2`, take the 5-sample window around center `c` (`c-2..c+2`), subtract outer-edge baseline `base = min(s[c-2], s[c+2])`:
   - `w_m = s[c + m] - base` for `m in {-2, -1, 0, +1, +2}`
   - `pos = k_peak + (sum_{m=-2..2} m * w_m) / (sum_{m=-2..2} w_m)`

3. **5-Point `sqrt(P)` Minimum-Subtracted Hover/Wide-Beam Centroid:**
   For `m in {-2, -1, 0, +1, +2}` around `k_peak`:
   - `a_m = sqrt(P[k_peak + m])`, `base = min_m(a_m)`, `w_m = a_m - base`
   - `pos = (sum_{m=-2..2} (k_peak + m) * w_m) / (sum_{m=-2..2} w_m)`

---

## 4. Tilt & Azimuth Receiver

Tilt and azimuth are recovered from the horizontal displacement between the **tip** centroid `(x_tip, y_tip)` and the **ring** centroid `(x_ring, y_ring)` (in antenna units):

- `dx = x_ring - x_tip`, `dy = y_ring - y_tip`
- Physical antenna pitches on SP11 OLED (`273.89 mm x 182.59 mm`, `68 x 46` sensors):
  `pitch_x = 273.89 / 67 ~= 4.0879 mm`, `pitch_y = 182.59 / 45 ~= 4.0576 mm`.
- The standard tilt routine rejects either ring center shift greater than two
  antennas. It refits the ring from the corrected powers, switching to three
  samples on the outer two antennas and moving the fit one sample inward
  at the outermost antenna. The ring must have valid centroids on both axes.
  The refitted ring can pass the ring margin on both axes, or the original
  tip can pass its own margin on both axes. Equality at a margin fails.

The original Windows tilt routine, including the ring refit, matched 4,096
prepared two-axis cases. It accepted 1,119 and declined the others. The
comparison uses the two margins from the installed OLED receiver block
and antenna pitches separately verified against the native panel initializer.
In a second check, the standard angle calculation also matched on the 70
interior wire frames for which both ring estimates were valid, using tip
and ring positions calculated from those frames. The oracle selects the
standard tilt route explicitly. Report-level selection and tilt handling
across successive live pen frames remain open.

The kernel uses fixed-point arithmetic for the standard ring refit, margin
checks and polar angles. The local tuning exporter supplies the binary32
pitch, margin and model inverse-length encodings under
`standard_tilt_bits`. The panel and model initializers verify those values.
The kernel matched exact integer angles on 32,768 offsets and matched
the validity and angles of 8,192 prepared ring refits. The comparison ran
the installed ARM64 Windows `asin` and `pow` math routines.

The report oracle also accepts `--ucrt` for the installed ARM64 runtime.
In 20,000 formatter cases, it found one one-centidegree difference at a
cardinal azimuth in the existing Python Cartesian conversion. Polar
angle comparisons require exact matches.

### 4.1 Pen Model Geometry Table (`inv_L = 1 / L_tip_ring`)

| Pen Geometry Class | Model IDs | `inv_L` (`mm^-1`) | Implied Tip-to-Ring Separation `L` (`mm`) | Neighbor Window | Scale |
| :---: | --- | :---: | :---: | :---: | :---: |
| `0` | Default | `0.13919821` | `7.184 mm` | `2` | `1.75` |
| `1` | `0x08`, `0x09`, `0x2D` | `0.13919821` | `7.184 mm` | `2` | `1.75` |
| `2` | `0x10` | `0.15174507` | `6.590 mm` | `2` | `1.75` |
| `3` | `0x13` | `0.10991668` | `9.098 mm` | `3` | `2.60` |

### 4.2 Polar Tilt & Azimuth Equations

1. **Physical horizontal tip-to-ring offset:**
   `dist_mm = max(0.0001, sqrt((dx * pitch_x)^2 + (dy * pitch_y)^2))`
2. **Polar tilt angle (`0..80.0 deg`, stored in centidegrees `0..8000`):**
   - `s = dist_mm * inv_L`
   - If `s > 1.0`: `tilt_deg = 80.0`
   - Else: `tilt_deg = clamp(asin(s) * (180 / pi), 0.0, 80.0)`
   - `tilt_centideg = round(tilt_deg * 100)`
3. **Azimuth angle (`[0, 360) deg`, stored in centidegrees `0..35999`):**
   - Apply panel axis orientation signs (`sign_x = flip_x ? -1 : +1`, `sign_y = flip_y ? +1 : -1`):
     `px = sign_x * dx * pitch_x`, `py = sign_y * dy * pitch_y`
   - `az_deg = atan2(py, px) * (180 / pi)`; if `az_deg < 0`, add `360.0`.
   - `az_centideg = round(az_deg * 100)`

The standard ring path instead truncates polar tilt and uses a fast,
single-precision azimuth approximation. It can report 36,000 centidegrees
on the positive X axis. The offline standard-path helper matched the Windows
routine on 8,192 prepared tip-to-ring offsets across four model classes and
all four axis flip combinations. This check supplies the centroids, so it
leaves the choice between ring paths and the live rejection gates open.

### 4.3 Polar to HID / Linux Cartesian Tilt Projection

Windows clamps polar tilt to 8,999 centidegrees and reverses azimuth by
subtracting it from 36,000. The degree conversions use single precision
before double-precision trigonometry. With `t = tan(tilt_rad)`, its default
X tilt is `atan(sin(azimuth_rad) × t)` and Y tilt is
`atan(cos(azimuth_rad) × t)`. A project flag exchanges these axes. The result is
truncated to signed centidegrees. An input angle of `0xffff` yields zero for
both tilts and bypasses the optional X/Y position orientation transform.

The receiver first constructs a sample for the host formatter. Its flags
carry proximity (`0x01`), tip contact (`0x02`), barrel (`0x04`), eraser
selection (`0x08`) and eraser contact (`0x10`). Prepared button value `2`
sets the barrel flag. Value `3` uses the eraser contact flag in place of the
tip flag, and the prepared eraser switch controls whether the selection flag
is carried during contact. Hover clears pressure. The formatter's release
input keeps the previous coordinates and raw scan time, with flags,
pressure and angles cleared. This describes the prepared sample builder's
output for a release state supplied by its caller. The lift-only manager path
can instead reset without returning a new sample.

The Windows sample builder and formatter matched on 1,440 synthetic cases
covering prepared contact states, button values, report modes and releases.
The verification supplies those receiver fields and does not infer a
contact or a button transition from the presence of a CCP packet.

The host report caps pressure at 4,095. For a scan time at most 149 ticks
behind or equal to the previous value, it reports `(last + 1) & 0xffff`.
A report with zero flags clears the saved scan time for the next report.

The installed OLED project's pen axes have inclusive maxima of 27,388 and
18,258. The antenna estimator scales use spans of 27,189 and 18,053. The
initialized default formatter uses the native X and Y order, with both
position flips clear and the Cartesian tilt axes in their default order.
The local tuning extractor includes these settings under
`position_report_geometry`.

The oracle runs the original panel selector and geometry initializer, then
passes 1,024 prepared centroid pairs through single-panel scaling and the
normal Windows host pen formatter with the installed project active. It
checks coordinates, pressure, tilt, flags, and scan time, including samples
at the antenna boundaries. It supplies the centroids, so the check leaves
the earlier signal-dependent position adjustments to the receiver work.

```sh
python3 tools/check_pen_report_oracle.py /private/TouchPenProcessor0C83.dll
```

The offline formatter matched 20,000 synthetic Windows reports, covering
axis flips and swaps, pressure saturation, invalid tilt, and scan-time reset
and wrap. The comparison supplies local trigonometric imports and project
flags. The kernel formatter also consumes prepared receiver fields and
produces the structure used by the Linux input adapter. It tracks the
raw and adjusted scan times per receiver. Linux event delivery uses the
input adapter's event timestamps.

With the installed ARM64 math runtime, the kernel formatter matched
all fields except Cartesian tilt at exact cardinal azimuths. There
were 192 one-centidegree differences in a sweep of 36,000 cardinal
projections and 11 in 8,192 sequential prepared reports. All 32,768
other tested projections matched exactly. Live reports and physical
tilt remain to be verified.

### 4.4 Pen lifecycle

The installed receiver tracks six phases internally, including separate
ink entry, suspension and return-to-hover phases. The gate before the
transition routine uses prepared proximity, a position qualifier, the
receiver role and the result of a separate movement check. A lift role
returns the phase to waiting. An idle role clears proximity and can advance
the loss counter while a pen phase is active. The pressure role can request
ink from hover under its own qualification rule.

The kernel reproduces these phase and counter transitions from prepared
receiver fields. The local tuning exporter supplies five frame-count
limits under `standard_lifecycle_timing`. The native initializer reaches
those bytes through the OLED project configuration. Tests against the
installed processor matched 53,760 prepared input cases and 16,384
sequential cases using the installed timing without injected resets.
The comparison supplies the same movement-check result to both
implementations. Construction of those prepared fields from live
windows and the final report dispatch still need receiver integration.

---

## 5. Pressure Receiver: Frequency Interpolation + Hybrid 10-bit Refinement

MPP 2.6 encodes coarse pressure as a resonant carrier frequency shift (~`23.3 kHz` at minimum force dropping down to ~`18.36 kHz` at full force) and refines it with 6 digital pressure bits.

### 5.1 Stage 1 — Coarse 8-bit Frequency-to-Pressure Index (`1..256`)

1. Across enabled pressure DFT bins `0..5`, select the peak and its stronger
   enabled neighbor. Ties favor the lower bin. If either power is zero or the
   peak has no enabled neighbor, reuse that bank’s previous index, initially zero.
   These selected bin numbers are `k0` and `k1`.
2. Look up `(k0, k1)` in the 10-entry calibration table:

| Entry | `k0` | `k1` | `base_bin` | `norm_mode` | `c0` | `c1` | `c2` | `c3` (offset) |
| :---: | :---: | :---: | :---: | :---: | ---: | ---: | ---: | ---: |
| 0 | 5 | 4 | 3 | 1 (L1) | 0 | -525 | 629 | 22917 |
| 1 | 4 | 5 | 3 | 2 (L2) | 0 | 197 | 873 | 22203 |
| 2 | 4 | 3 | 3 | 1 (L1) | 12652 | 13845 | 0 | 8645 |
| 3 | 3 | 4 | 3 | 2 (L2) | 268 | 902 | 0 | 21059 |
| 4 | 3 | 2 | 1 | 1 (L1) | 12505 | 10806 | 12282 | 9147 |
| 5 | 2 | 3 | 1 | 2 (L2) | -100 | 319 | 993 | 19934 |
| 6 | 2 | 1 | 0 | 1 (L1) | 5822 | 4030 | 5526 | 14832 |
| 7 | 1 | 2 | 0 | 2 (L2) | -113 | 363 | 1004 | 18823 |
| 8 | 1 | 0 | 0 | 1 (L1) | 8675 | 9891 | 0 | 9399 |
| 9 | 0 | 1 | 0 | 2 (L2) | -68 | 680 | 0 | 18247 |

3. For `j in {0, 1, 2}` where `c_j != 0`, let `P_j = power[base_bin + j]` and `m_j = sqrt(P_j)`:
   - `num = sum(c_j * m_j)`
   - `den = sum(m_j)` if `norm_mode == 1`, or `sqrt(sum(P_j))` if `norm_mode == 2`.
   - `f_est = c3 + num / den` (equivalently `ratio = den / (c3 * den + num)`)
   - **`coarse = clamp(trunc(index + 0.5), 1, 256)`**, where `index` is the
     single-precision fused multiply-add `ratio * 22054884.0 - 945.0`. The
     magnitude, accumulation, and division also use single precision.

The bank merge uses either bank's coarse estimate when it is the only one
available. When both are available, it uses the first wire bank's estimate if
the peaks are at most one bin apart. It requests digital refinement only
when both peaks are in the same bin and the chosen coarse index is nonzero.
A difference of two or more bins leaves the coarse result at zero. A bank
using its cached estimate enters the merge with peak bin zero. At the merge
routine's digital-only branch, both bank availability flags are required for
dispatch with bin 6. The original pressure entry disables coarse bank
processing in digital-only mode. It processes the digital pressure bits and
correlations supplied by the preceding decoder.

### 5.2 Stage 2 — Hybrid Digital Pressure Unwrapping

Given 6 decoded digital pressure bits `b[0..5]`, Windows compares
the unsigned magnitude of each correlation against the square root of
the caller's threshold. It rounds both operands to binary32 and requires
the magnitude to be strictly greater.

- **6-bit digital-only mode:** The result is zero when the digital window is missing. For a present window, all six bits must pass confidence to produce `p10 = (b0<<9)|(b1<<8)|(b2<<7)|(b3<<6)|(b4<<5)|(b5<<4)`. A present window with a low-confidence bit produces `0xFFFF`.
- **Hybrid analog+digital mode (standard MPP 2.5/2.6):**
  - If none of the first three correlations passes confidence, keep the coarse
    index and append the low two bits.
  - Otherwise form the four-bit nibble `fine4 = (b0<<3)|(b1<<2)|(b2<<1)|b3`
    and the low two bits `lsb2 = (b4<<1)|b5`. At the first low-confidence bit
    in `0..3`, set that bit to `1` and leave the remaining nibble bits zero.
  - Full-scale saturation check: if `coarse == 256 && fine4 == 15 && b4 == 1 && b5 == 1`, return `1024`.
  - Otherwise clamp `coarse = min(coarse, 255)` and unwrap `fine4` onto the nearest 16-step bucket around `coarse`:
    1. `hi_a = coarse & 0xE0`, `hi_b = hi_a ^ 0x10`
    2. Pick `hi = hi_b` if `|hi_b + fine4 - coarse| < |hi_a + fine4 - coarse|` else `hi_a`.
    3. `cand = hi + fine4`
    4. If `cand - coarse > 7`: if `cand >= 16`, `cand -= 16`, else `cand = coarse`.
    5. Else if `cand - coarse < -7`: `cand += 16`.
    6. **`p10 = (cand << 2) | lsb2`**. This intermediate value can exceed 1023
       and must retain those upper bits until the later scaling/clipping stage.

### 5.3 Stage 3 — User-Defined Pressure Curve (`CurveType`)

- `0`: Identity (`p`)
- `1`: Linear (`a * p + b`)
- `2`: Rational (`max(0, (a * p + b) / trunc(c * p + d))`, returning `1023.0` if denominator truncates to `0`).
The pressure stage preserves `0xffff` as an invalid result. With the identity
curve, the driver multiplies valid input by four and clamps the internal value
to `4096`. With a configured curve, Windows first evaluates one of two factory
polynomials, selected at raw pressure `512`, then applies the configured curve
and scales the result. The optional verifier reads both factory polynomials
from the reviewed local DLL. The prototype does not contain their coefficients.
The later OS report formatter has its own `0..4095` limit.

The kernel pressure path reads both JNR mask layouts and the DFT
powers from complete type-11 windows. The installed parser's readiness
check needs the amplitude and noise records. The per-window threshold
record is optional for coarse pressure. The kernel retains a view of
the reference tables for the digital stage. It reproduces the frequency
calculation's binary32 rounding with integer operations. The caller
retains the bank caches and resets them at lift. The refinement consumes
the six symbols from the kernel FSK decoder and computes confidence from
their strengths. The kernel scaler implements the identity curve and
preserves the invalid sentinel for report assembly.

### Comparing with the installed Windows processor

`tools/check_pen_pressure_oracle.py` runs the frequency, digital refinement,
and final pressure-curve helpers from the exact ARM64 `TouchPenProcessor0C83.dll`
version `26.6.139.0`. It checks the supplied file’s SHA-256 before using the
reviewed entry points. The OEM DLL stays local. `pefile` and `unicorn` are optional
and are used only by this comparison tool.

```sh
python3 tools/check_pen_pressure_oracle.py /private/TouchPenProcessor0C83.dll
```

Synthetic cases exercise both frequency banks, every six-bin mask, the cached
index, all decoded bit patterns and confidence combinations at selected coarse
indices, and six example curve settings. The installed DLL matched 33,536
frequency cases, 61,440 hybrid/digital cases, 6,150 curve cases, and 6,318
internal scaling cases. The harness supplies prepared windows
and a synthetic confidence threshold. Full HEAT-to-pen replay still needs
matching raw reports and Windows events to verify window selection, the panel’s
runtime settings, and final input behavior.

---

## 6. Digital Downlink Pipeline: De-Interleaving, Hamming(16,11), CRC-4

### 6.1 Dual-Window 16-Bit Word Assembly

The selected-carrier FSK branch first computes `real² + imaginary²` for each
sample in both DFT banks. For a symbol with two candidate carriers, it indexes
both rows at the antenna offset relative to a selected row’s origin and computes
`floor(one_power / one_divisor) - floor(zero_power / zero_divisor)`. It emits a
one for a positive strength. Thresholds, missing carriers, and an optional
reference floor affect the result. This branch expects the caller to supply
the selected rows, antenna, and tuning parameters.

```sh
python3 tools/check_pen_fsk_oracle.py /private/TouchPenProcessor0C83.dll
```

The comparison runs the original power-cache and FSK routines against 36,864
synthetic complex samples and 2,048 selected-carrier cases. It also starts with
synthetic DFT rows and runs the original eight-symbol receiver and separate
message dispatcher for all 64 button payloads. The known strengths and bits
match the prototype before window assembly, confidence checking and dispatch.
The button fixture uses the OLED carrier map and gain with synthetic upstream
amplitudes, available antennas, and per-frame thresholds. It exercises the
selected FSK path. Real recordings are needed to establish how often that path
and the alternate paths are used on the panel.

The OLED pressure role carries six symbols. The first three compare paired
carriers and the last three use one carrier each. The same checker matches
the bits and signed strengths on all 64 synthetic pressure words. Its selected
FSK path uses the OLED tuning and prepared masks, both banks available,
and synthetic reference amplitudes and thresholds.

The kernel decoder reads these reference tables from the same CCP section
as the carrier samples. For the verified OLED FSK path it requires
explicit reference thresholds, aligned reference peaks, and both banks
with the configured carriers available. Its signed strengths and bits
matched Windows on 1,024 synthetic windows using both JNR layouts.
The pressure finisher matched another 12,288 confidence, refinement and
scaling cases against the installed processor.

The DLL’s version-4 project block for `0x0C83` contains the pen tuning data
at project offset `0x20f0`. The local extractor reads that block and reports
the carrier row pairs and named tuning fields without storing the DLL or the
table in the repository. The oracle checks the role counts, table selections,
and five tuning values against the original Windows initialization routines.

```sh
python3 tools/read_pen_tuning.py /private/TouchPenProcessor0C83.dll
```

An alternate carrier routine scores either a coherent neighbourhood or just
the selected antenna. In the coherent case it selects a reference row, rejects
masked samples and samples below the reference power cutoff, then sums each
row’s complex values before squaring. In the single-antenna case it normalises
the power difference using the opposing carrier. The comparison matches 2,048
cases for each score. The coherent prototype reports an unsupported result when
the neighbourhood extends past the row. Windows may access adjacent fields at
that boundary. The selected-carrier tests supply the mode, rows, and calibration
values. Reproducing the upstream decisions that produce them remains open.

The FSK reference selector compares the two prepared carrier measurements in
each permitted bank. A carrier must exceed its power floor. The selector ranks
the remaining candidates by `power / (divisor + 1)` in single precision and
keeps the first candidate on a tie. The winner’s peak antenna becomes the
reference. The base divisor for each carrier in that bank is
`floor((2 × amplitude² mod 2³²) / 9)`. The comparison matched 2,048 cases,
including ties, disabled banks and missing carriers. It supplies the prepared
measurements and leaves the optional divisor adjustment inactive.

The Windows manager labels the two demodulated downlink halves 6 and 7.
Both arrive from wire `WindowType 10`. The slot router uses the first
window ID for slot 3 and a different ID for slot 4. The manager assigns
the logical labels in receive order, including when a window ID repeats.
A change in the little-endian 32-bit sequence at payload offset 0 of
`0x5F` restarts at logical half 6. The general frame counter in `0x57`
has a separate role. Each half carries two nibbles in reversed bit order.

- Logical half 6 sets mask bit `0x1`.
  - Input bits `0..3` -> `word[15, 14, 13, 12]`
  - Input bits `4..7` -> `word[7, 6, 5, 4]`
- Logical half 7 sets mask bit `0x2`.
  - Input bits `0..3` -> `word[11, 10, 9, 8]`
  - Input bits `4..7` -> `word[3, 2, 1, 0]`

When both halves arrive (`mask == 0x3`), the receiver applies the same ordering
to the signed strengths. A bit is weak when its absolute strength is below
the integer square root of the power threshold for its decoded value (0 or 1).
The full-word Hamming check applies when at most three bits are weak. Windows
can still dispatch a button message using indices `8..15` alone. This requires
all eight upper bits to meet their thresholds and, if the Hamming check ran,
the upper half to pass its odd-parity check. This fallback cannot recover the
lower payload bits needed for a full pen ID.

The kernel parser accepts complete type-10 blocks and retains the
counter from `0x57` when present. The mode-3 FSK decoder reads the two DFT
banks and their reference tables from the block. Each group of four
symbols selects its own reference bank and antenna. It uses the mode
saved by an earlier receiver window. The installed Windows receiver
matched 1,024 type-10 windows and 512 paired messages from synthetic
CCP blocks. Run the comparison with
`python -m tests.replay_pen_button_wire /path/to/TouchPenProcessor0C83.dll`.

The kernel button decoder takes the bits and signed strengths from the
two demodulated halves. An accepted button word can request release or
update the digital selection. A held digital button survives the first
three missing updates. The fourth uses the receiver's cached physical
selection. The tool selector applies the installed project's two physical
button mappings and the receiver's eraser switch. The intermediate
message codes pass through this selector before becoming barrel or
eraser flags in the Linux report. The comparison runs the Windows
dispatcher, button hold and tool manager against the kernel code using
prepared symbols and receiver fields.

### 6.2 Extended Hamming(16, 11) Odd-Parity Verification

The 16 received bits `word[0..15]` map to Hamming buffer `h[0..15]` as:

- **Parity bits:** `h[15] = word[0]` (`p_overall`), `h[0] = word[1]` (`p1`), `h[1] = word[2]` (`p2`), `h[3] = word[3]` (`p4`), `h[7] = word[8]` (`p8`).
- **Data bits (11 bits):**
  - `word[4..7]` -> `h[2, 4, 5, 6]`
  - `word[9..15]` -> `h[8, 9, 10, 11, 12, 13, 14]`

All five parity checks use **odd parity** (initialized to `1`):
- `s1 = 1 ^ XOR(h[i] for i in {0, 2, 4, 6, 8, 10, 12, 14})`
- `s2 = 1 ^ XOR(h[i] for i in {1, 2, 5, 6, 9, 10, 13, 14})`
- `s4 = 1 ^ XOR(h[i] for i in {3, 4, 5, 6, 11, 12, 13, 14})`
- `s8 = 1 ^ XOR(h[i] for i in {7, 8, 9, 10, 11, 12, 13, 14})`
- `s_all = 1 ^ XOR(h[0..15])`

Windows uses `s1 == s2 == s4 == s8 == 0` for acceptance and records the
overall-parity failure separately. It accepts 4,096 of the 65,536 possible
words. Use `verify_hamming16_11_odd(word, require_overall=False)` for this
behavior. The default also checks overall parity and accepts 2,048 words.

### 6.3 11-Bit Data Field & Message Dispatch

From an accepted codeword:
- **5-bit Message Type (`msg_type`):** `word[11..15]` (`word[11]` = bit 0 .. `word[15]` = bit 4; valid range `0x00..0x17`).
- **6-bit Payload (`payload[0..5]`):** `word[10, 9, 7, 6, 5, 4]` (reversed order).

| `msg_type` | Message | Payload Decoding |
| :---: | --- | --- |
| `0x00`, `0x01` | Generic 36-bit message | 6 consecutive 6-bit chunks + ITU-T CRC-4 |
| `0x02` | Status / Battery / ACK | `sub = (p[0]<<2)\|(p[1]<<1)\|p[2]`; when `sub == 1` (battery): `level = (p[3]<<2)\|(p[4]<<1)\|p[5]` (`0` maps to `5`) |
| `0x04`, `0x05` | Local ID | 3-bit ID `= ((msg_type & 1) << 2) \| (p[0] << 1) \| p[1]` |
| `0x06` | Buttons | `code = (p[0] << 1) \| p[1]`: `0` = none, `1` = eraser/invert (`3`), `2` = barrel (`2`), `3` = invalid/both |
| `0x16`, `0x17` | 32-bit Pen ID | `0x17` marks the start of the 36-bit message. Six `0x16` payloads carry the 4-bit CRC followed by the 32-bit ID. |

The marker carries no ID bits. It can arrive partway through the six payloads,
in which case the receiver rotates the assembled bits to begin at the marker.
A duplicate marker or a gap in the payload cycles discards the collection.
A button message can advance the cycle count while an ID is in progress.

### 6.4 ITU-T CRC-4 Verification (32-Bit Pen ID & Generic Messages)

4-bit LFSR with polynomial **`x^4 + x + 1` (`0x13`)**, initialized to `0`:
- Shift through `bits[4..35]` (32 data bits):
  `fb = bit ^ r3; (r3, r2, r1, r0) = (r2, r1, r0 ^ fb, fb)`
- Valid iff `bits[0..3] == [r3, r2, r1, r0]`.

### Comparing position and digital helpers with Windows

```sh
python3 tools/check_pen_signal_oracle.py /private/TouchPenProcessor0C83.dll
```

On the same SHA-256-pinned Windows DLL used for the pressure check, the offline
prototype matched 5,500 complex-peak and 8,000 centroid checks, all 65,536
Hamming words, 2,048 CRC-4 cases, 64 button payloads, 704 pen ID sequences,
and 2,048 two-window cases through confidence checking and button dispatch.
The centroid harness supplies a local implementation of the `pow` import and
maps an invalid Windows hover result (`NaN`) to the prototype’s `-1` sentinel.
The digital harness supplies already recovered bits and synthetic strengths and
thresholds. In this DLL, the upstream antenna processing entry at RVA `0x26910`
produces a block of eight signed strengths followed by eight bit bytes. The
dispatcher at RVA `0x23E08` consumes that block for each type-6 or type-7 window.
The next step is to reconstruct the upstream choices of antenna, reference
signal, and threshold, then compare raw window replay with Windows events from
the same pen movement.

---

## 7. Pen-Aware Azimuth-Sector Radial Palm Rejection

When a valid pen contact `(pen_x, pen_y)` is active:
1. Convert `azimuth_centideg` to integer degrees `az = floor(azimuth_centideg / 100)` (`0..359`).
2. Construct the angular exclusion wedge `[az_start, az_end]` (mod `360`):
   - If `tilt > 0` and `azimuth != 0xFFFF`: `az_start = (az - span_left) mod 360`, `az_end = (az + span_right) mod 360` (using handedness-specific spans).
   - If vertical (`tilt == 0`): derive fallback wedge from device orientation angle + handedness offset (`+90 deg` for alternate handedness).
3. For each touch blob `(bx, by)`, compute bearing `theta = atan2_deg(by - pen_y, bx - pen_x)` in `[0, 360)`.
4. Suppress the touch blob if `((theta - az_start) mod 360) <= ((az_end - az_start) mod 360)` (inside the trailing-hand wedge) and within the active radial distance / timeout window.

---

## 8. Remaining Validation Required With a Physical Pen

Before merging any pen code into `mshw0485_touch.c`:
1. Capture paired raw `0xFF00` CCP streams + Windows OS pen reports across hover, light/heavy pressure, 4-quadrant tilt/azimuth, barrel/eraser buttons, fast strokes, and lift/suspend/resume.
2. Verify axis sign conventions (`flip_x`, `flip_y`, `swap_xy`), live DFT window selection, and the mapping from internal pressure to OS pressure on actual hardware.
3. Test `Col07` fallback behavior (`Feature 0x05 = 0`) vs. HEAT mode (`Feature 0x05 = 1`) with a physical stylus.
