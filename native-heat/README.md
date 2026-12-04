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

For button decoding, supply the installed OLED Windows processor when
building.

```sh
make -C native-heat KDIR=/lib/modules/$(uname -r)/build \
    PEN_DLL=/path/to/TouchPenProcessor0C83.dll
```

The build verifies the local DLL hash and writes only the carrier mapping,
gain and button confidence limits to a generated header in the build
directory. A build without `PEN_DLL` counts complete HEAT windows and
leaves button decoding disabled.

On a system running this variant, `pen_stream_stats` on the SPI device
reports complete position, pressure, digital button and physical tool
windows, lift notifications, malformed reports, and the most recent
position, pressure and digital button scan times. The
`physical_windows` count comes from complete type-9 HEAT windows.
A build with a button profile also reports `button_pairs`, `button_messages`
and `button_code`. The saved code is 0 for release, 1 to use the physical
selection, 2 for eraser selection and 3 for barrel selection. These fields
track the native digital decoder. The physical tool decoder and Linux pen
reports are exercised offline. Live pen events still need the receiver
and input handoff.

Lift, suspend, recovery and malformed input clear the decoder state and
retain cumulative counts. Pen-only HEAT reports also reach this path.
The parser commits changes only after all sections in the report validate.

See [touch and pen status](../docs/TOUCH_PEN_PARITY.md) for the offline
position, pressure, tilt and report components.
