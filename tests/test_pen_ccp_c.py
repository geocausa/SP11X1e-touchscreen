# SPDX-License-Identifier: GPL-2.0
"""Compare the kernel CCP position parser to the offline wire decoder."""

import ctypes as ct
from dataclasses import asdict
import errno
import os
from pathlib import Path
import random
import shlex
import shutil
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

from tools.inspect_pen_ccp import DFT_BIN, parse_vendor, position_tracking_inputs
from tools.pen_hasta_prototype import PositionTracking


SRC = Path(__file__).resolve().parents[1] / "src"
CC = shlex.split(os.environ.get("HOSTCC") or "cc")
EVIDENCE_NAMES = ("primary_present", "secondary_present", "primary_rejected",
                  "secondary_rejected", "refresh_hold", "keep_secondary")
HEADERS = {
    "types.h": """
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
typedef uint8_t u8;
typedef int8_t s8;
typedef uint16_t u16;
typedef int16_t s16;
typedef uint32_t u32;
""",
    "string.h": "#include <string.h>\n",
    "errno.h": "".join(f"#define {name} {getattr(errno, name)}\n" for name in ("EINVAL", "EMSGSIZE", "EPROTO")),
    "unaligned.h": """
#include <linux/types.h>
static inline u16 get_unaligned_le16(const u8 *p)
{
    return (u16)p[0] | (u16)p[1] << 8;
}
static inline u32 get_unaligned_le32(const u8 *p)
{
    return (u32)get_unaligned_le16(p) | (u32)get_unaligned_le16(p + 2) << 16;
}
""",
}


class Frame(ct.Structure):
    _fields_ = [
        ("banks", ct.c_void_p * 2),
        ("timestamp", ct.c_uint32),
        ("status", ct.c_uint16),
        ("bins", ct.c_uint8),
        ("window", ct.c_uint8),
        ("window_type", ct.c_uint8),
        ("receiver_state", ct.c_uint8),
        ("primary_rows", ct.c_uint8 * 2),
        ("secondary_rows", ct.c_uint8 * 2),
        ("evidence", ct.c_uint8 * 2),
        ("chip", ct.c_uint8),
        ("ring_code", ct.c_uint8),
        ("limits_present", ct.c_bool),
        ("low", ct.c_uint8 * 2),
        ("high", ct.c_uint8 * 2),
    ]


class Row(ct.Structure):
    _fields_ = [
        ("frequency", ct.c_uint32),
        ("power", ct.c_uint32),
        ("real", ct.c_int16 * 9),
        ("imaginary", ct.c_int16 * 9),
        ("antennas", ct.c_int8 * 4),
    ]


class Tracker(ct.Structure):
    _fields_ = [
        ("known_chips", ct.c_uint16),
        ("ring_codes", ct.c_uint8 * 9),
        ("hold", ct.c_uint8 * 2),
    ]


def evidence_bits(banks):
    return tuple(sum(getattr(bank, name) << bit for bit, name in enumerate(EVIDENCE_NAMES)) for bank in banks)


def record(kind, value=b"", flags=0):
    return struct.pack("<BBH", kind, flags, len(value)) + value


def position_records(rng, kind, window_type, bins, window, chip):
    jnr_size, jnr_offset = (96, 54) if kind == 0x58 else (100, 60)
    jnr = bytearray(jnr_size)
    jnr[jnr_offset:jnr_offset + 12] = bytes(rng.choice((0, 1, 255)) for _ in range(12))
    selection = struct.pack("<136x4B5xBBx", 0, bins - 1, bins - 1, 0, window_type, window)
    rows = b"".join(DFT_BIN.pack(rng.getrandbits(32), rng.getrandbits(32),
                                *(rng.randint(-32768, 32767) for _ in range(18)),
                                *(rng.randint(-128, 127) for _ in range(4))) for _ in range(bins * 2))
    dft = struct.pack("<IBBHBB2x", rng.getrandbits(32), bins, window, rng.getrandbits(16), 0, window_type) + rows
    limits = struct.pack("<4x4B4x", 1, 65, 3, 43)
    metadata = struct.pack("<4xBB10x", window, window_type)
    detection = struct.pack("<10xBxBBBx", rng.randrange(256), chip, window, window_type)
    return [record(kind, jnr), record(0x5A, selection), record(0x5C, dft),
            record(0x5D, limits), record(0x5F, metadata), record(0x62, detection)]


@unittest.skipUnless(CC and shutil.which(CC[0]), "an available host C compiler is required")
class KernelPenCcpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory(prefix="sp11-pen-ccp-")
        cls.addClassCleanup(temp.cleanup)
        scratch = Path(temp.name)
        linux = scratch / "linux"
        linux.mkdir()
        for name, contents in HEADERS.items():
            (linux / name).write_text(contents, encoding="ascii")
        library = scratch / "pen_ccp.so"
        subprocess.run([
            *CC, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", "-fPIC", "-shared",
            "-I", str(scratch), str(SRC / "g6ts_pen_ccp.c"), "-o", str(library),
        ], check=True)
        cls.ccp = ct.CDLL(str(library))
        cls.ccp.g6ts_pen_ccp_parse.argtypes = [ct.c_void_p, ct.c_size_t, ct.POINTER(Frame)]
        cls.ccp.g6ts_pen_ccp_parse.restype = ct.c_int
        cls.ccp.g6ts_pen_ccp_read_row.argtypes = [
            ct.POINTER(Frame), ct.c_uint, ct.c_uint, ct.POINTER(Row),
        ]
        cls.ccp.g6ts_pen_ccp_read_row.restype = ct.c_int
        cls.ccp.g6ts_pen_ccp_reset.argtypes = [ct.POINTER(Tracker)]
        cls.ccp.g6ts_pen_ccp_reset.restype = None
        cls.ccp.g6ts_pen_ccp_track.argtypes = [ct.POINTER(Tracker), ct.POINTER(Frame), ct.POINTER(ct.c_uint8)]
        cls.ccp.g6ts_pen_ccp_track.restype = ct.c_int

    def parse(self, data):
        buffer = ct.create_string_buffer(data)
        frame = Frame()
        ct.memset(ct.addressof(frame), 0xA5, ct.sizeof(frame))
        result = self.ccp.g6ts_pen_ccp_parse(buffer, len(data), ct.byref(frame))
        return result, frame, buffer

    def test_position_headers_evidence_and_rows_match_python_in_wire_order(self):
        rng = random.Random(0x0C83)
        for case in range(256):
            kind = (0x58, 0x80)[case % 2]
            records = position_records(rng, kind, 7 + case // 2 % 2, 1 + case % 16, case, case % 9)
            rng.shuffle(records)
            data = record(0, flags=4) + b"".join(records) + b"\xFF\xFF"
            parsed = parse_vendor(data, include_dft_bins=True)
            native_result, frame, buffer = self.parse(data)
            with self.subTest(case=case):
                self.assertEqual(native_result, 1)
                dft = next(item for item in parsed if item.kind == 0x5C)
                window = dft.fields
                info = position_tracking_inputs([asdict(item) for item in parsed], window)
                self.assertIsNotNone(info)
                self.assertEqual((frame.timestamp, frame.status, frame.bins, frame.window, frame.window_type),
                                 tuple(window[name] for name in
                                       ("timestamp", "status", "frequency_bins", "window", "window_type")))
                self.assertEqual((frame.receiver_state, frame.chip, frame.ring_code),
                                 (info.receiver_state, info.chip, info.ring_code))
                self.assertEqual(tuple(frame.evidence), evidence_bits(info.banks))
                selection = next(item.fields["position_rows"] for item in parsed if item.kind == 0x5A)
                self.assertEqual((*frame.primary_rows, *frame.secondary_rows), selection)
                self.assertTrue(frame.limits_present)
                self.assertEqual(tuple(zip(frame.low, frame.high)), ((1, 65), (3, 43)))
                self.assertEqual(frame.banks[0], ct.addressof(buffer) + dft.offset + 4 + 12)
                self.assertEqual(frame.banks[1], frame.banks[0] + frame.bins * DFT_BIN.size)
                for bank in range(2):
                    for index, value in enumerate(window[f"bank{bank}_bins"]):
                        row = Row()
                        self.assertEqual(self.ccp.g6ts_pen_ccp_read_row(ct.byref(frame), bank, index, ct.byref(row)), 0)
                        self.assertEqual((row.frequency, row.power), (value["frequency"], value["power"]))
                        self.assertEqual(tuple(row.real), value["real"])
                        self.assertEqual(tuple(row.imaginary), value["imaginary"])
                        self.assertEqual(tuple(row.antennas), value["antenna_indices"])

    def test_incomplete_and_malformed_blocks_cannot_leave_a_position_view(self):
        records = position_records(random.Random(80), 0x80, 8, 3, 7, 2)
        data = b"".join(records)
        for length in range(len(data)):
            result, frame, _ = self.parse(data[:length])
            self.assertLessEqual(result, 0)
            self.assertEqual(bytes(frame), bytes(ct.sizeof(frame)))
        for block in (
            data + records[0],
            data + records[2],
            b"".join(records[:-1]) + record(0x62, bytes(12) + bytes((9, 7, 8, 0))),
            b"".join(records[:-1]) + record(0x62, bytes(12) + bytes((2, 8, 8, 0))),
            b"".join(record_value for index, record_value in enumerate(records) if index != 0),
        ):
            self.assertEqual(self.parse(block)[0], 0)
        self.assertEqual(self.parse(data + record(0x63, b"\x01"))[0], -errno.EPROTO)
        self.assertEqual(self.parse(record(0x90) * 101)[0], -errno.EPROTO)
        self.assertEqual(self.parse(bytes(8193))[0], -errno.EMSGSIZE)
        without_limits = b"".join(records[:3] + records[4:])
        result, frame, _buffer = self.parse(without_limits)
        self.assertEqual(result, 1)
        self.assertFalse(frame.limits_present)
        row = Row()
        for bank, index in ((2, 0), (0, 3)):
            self.assertEqual(self.ccp.g6ts_pen_ccp_read_row(ct.byref(frame), bank, index, ct.byref(row)),
                             -errno.EINVAL)

    def test_last_lift_record_controls_the_block(self):
        data = b"".join(position_records(random.Random(63), 0x58, 7, 1, 7, 1))
        lift, other = record(0x63, b"\x01\0\0\0"), record(0x63, b"\x02\0\0\0")
        for block, expected in ((lift, 2), (data + lift, 2), (data + other + lift, 2),
                                (data + lift + other, 1), (data + bytes(4) + lift, 1),
                                (data + b"\xFF" + lift, 1)):
            result, frame, _ = self.parse(block)
            self.assertEqual(result, expected)
            if expected == 2:
                self.assertEqual(bytes(frame), bytes(ct.sizeof(frame)))

    def test_kernel_tracks_both_banks_through_loss_and_lift(self):
        rng = random.Random(0x34608)
        tracking = PositionTracking()
        tracker = Tracker()
        ring_codes = {}
        seen_ring = set()
        for case in range(512):
            phase = case % 48
            if phase == 0:
                self.assertEqual(self.parse(record(0x63, b"\x01\0\0\0"))[0], 2)
                self.ccp.g6ts_pen_ccp_reset(ct.byref(tracker))
                tracking.reset()
                ring_codes.clear()
            kind, size, start = (0x58, 96, 54) if case % 2 else (0x80, 100, 60)
            window_type = 7 + case % 2
            chip = window_type - 6 if phase % 8 else 0
            records = position_records(rng, kind, window_type, 2, case % 256, chip)
            jnr = bytearray(size)
            if phase == 0:
                jnr[start] = 1
                jnr[start + 9] = 1
            elif phase > 32:
                jnr[start:start + 12] = bytes(rng.choice((0, 1, 255)) for _ in range(12))
            records[0] = record(kind, jnr)
            data = b"".join(records)
            native_result, frame, _buffer = self.parse(data)
            self.assertEqual(native_result, 1)
            parsed = [asdict(item) for item in parse_vendor(data)]
            window = next(item["fields"] for item in parsed if item["kind"] == 0x5C)
            inputs = position_tracking_inputs(parsed, window)
            effective = tracking.update(inputs.banks, inputs.receiver_state)
            ring = inputs.observe_ring(ring_codes)
            evidence = (ct.c_uint8 * 2)()
            native_ring = self.ccp.g6ts_pen_ccp_track(ct.byref(tracker), ct.byref(frame), evidence)
            with self.subTest(case=case):
                self.assertEqual(tuple(tracker.hold), tracking.hold)
                self.assertEqual(tuple(evidence), evidence_bits(effective))
                self.assertEqual(native_ring, {None: 0, False: 1, True: 2}[ring])
            seen_ring.add(native_ring)
        self.assertEqual(seen_ring, {0, 1, 2})
