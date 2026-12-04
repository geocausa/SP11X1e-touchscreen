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

On a system running this variant, `pen_stream_stats` on the SPI device
reports complete position, pressure and button windows, lift notifications,
malformed reports, and the most recent scan time for each window type. Lift, suspend, recovery and malformed input clear
the per-pen state while retaining cumulative counts. Pen-only HEAT reports
also reach this path. The parser keeps state from a report only after all
of its sections validate. Pen contact and tool transitions still need to
be driven by the native receiver before the module emits Linux pen events.

See [touch and pen status](../docs/TOUCH_PEN_PARITY.md) for the offline
position, pressure, tilt and report components.
