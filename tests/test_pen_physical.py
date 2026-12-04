# SPDX-License-Identifier: GPL-2.0
import ctypes as ct
import errno
import random
import shutil
import struct
import unittest

from tests import test_pen_ccp_c


PhysicalState = test_pen_ccp_c.PhysicalState
PhysicalTuning = test_pen_ccp_c.PhysicalTuning
PhysicalResult = test_pen_ccp_c.PhysicalResult


class PhysicalSample(ct.Structure):
    _fields_ = [
        ("power", ct.c_uint32 * 4), ("reference", ct.c_int16 * 2),
        ("observed", ct.c_int16 * 2), ("mode", ct.c_uint8),
        ("phase_gate", ct.c_uint8), ("enabled", ct.c_bool),
    ]


def receiver_sample(power, reference=(160, 0), observed=(160, 0), mode=1, phase_gate=0, enabled=True):
    return PhysicalSample((ct.c_uint32 * 4)(*power), (ct.c_int16 * 2)(*reference),
                          (ct.c_int16 * 2)(*observed), mode, phase_gate, enabled)


def packet_samples(data, error=0):
    parity = sum(
        (((data >> (4 * group) & mask).bit_count()) & 1) << (3 * group + bit)
        for group in range(2) for bit, mask in enumerate((0xb, 0xd, 0x7))
    )
    word = ((data << 6) | parity) ^ error
    yield receiver_sample((0, 1000, 0, 0))
    for bit in reversed(range(14)):
        carrier = (0, 0, 0, 1000) if word & (1 << bit) else (0, 0, 1000, 0)
        yield receiver_sample(carrier)


class PhysicalReceiver:
    def __init__(self, kernel, minimum=50, mapping=(4, 8)):
        self.kernel = kernel
        kernel.g6ts_pen_physical_update.argtypes = [
            ct.POINTER(PhysicalState), ct.POINTER(PhysicalTuning),
            ct.POINTER(PhysicalSample), ct.POINTER(PhysicalResult),
        ]
        kernel.g6ts_pen_physical_update.restype = None
        kernel.g6ts_pen_physical_reset.argtypes = [ct.POINTER(PhysicalState)]
        kernel.g6ts_pen_physical_reset.restype = None
        kernel.g6ts_pen_physical_reference.argtypes = [ct.POINTER(test_pen_ccp_c.Frame), ct.POINTER(ct.c_int16)]
        kernel.g6ts_pen_physical_reference.restype = ct.c_int
        kernel.g6ts_pen_physical_prepare.argtypes = [
            ct.POINTER(test_pen_ccp_c.Frame), ct.POINTER(ct.c_int16), ct.c_uint8, ct.POINTER(PhysicalSample),
        ]
        kernel.g6ts_pen_physical_prepare.restype = ct.c_int
        self.tuning = PhysicalTuning(minimum, test_pen_ccp_c.ControlTuning(*mapping))
        self.state = PhysicalState()

    def update(self, sample):
        result = PhysicalResult()
        self.kernel.g6ts_pen_physical_update(ct.byref(self.state), ct.byref(self.tuning),
                                             ct.byref(sample), ct.byref(result))
        return result.values()

    def reset(self):
        self.kernel.g6ts_pen_physical_reset(ct.byref(self.state))


@unittest.skipUnless(
    test_pen_ccp_c.CC and shutil.which(test_pen_ccp_c.CC[0]),
    "an available host C compiler is required",
)
class PhysicalReceiverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        host = test_pen_ccp_c.KernelPenCcpTests
        host.setUpClass()
        cls.addClassCleanup(host.doClassCleanups)
        cls.kernel = host.ccp

    def test_phase_gate_and_three_frame_hold(self):
        receiver = PhysicalReceiver(self.kernel)
        flip = receiver_sample((1000, 0, 0, 0), observed=(-160, 0), mode=3)
        release = receiver_sample((1000, 0, 0, 0), mode=3)
        disabled = receiver_sample((1000, 0, 0, 0), enabled=False)
        self.assertEqual([receiver.update(flip) for _ in range(3)],
                         [(0, 0, False, True, 1)] * 3)
        self.assertEqual(receiver.update(disabled), (0, 0, False, False, 0))
        self.assertEqual([receiver.update(release) for _ in range(3)],
                         [(0, 0, False, True, 1)] * 2 + [(0, 0, True, False, 0)])
        receiver.reset()
        self.assertEqual(receiver.update(flip), (0, 0, False, True, 1))

    def test_legacy_invert_word_and_parity_error(self):
        receiver = PhysicalReceiver(self.kernel)
        for code, error, expected in ((0, 0, 2), (1, 1, 0), (1, 0, 1), (0, 0, 1)):
            results = [receiver.update(sample) for sample in packet_samples(code, error)]
            self.assertEqual([result[1] for result in results], [0] * 14 + [expected])

    def test_fragment_completion_and_conflicting_slot(self):
        receiver = PhysicalReceiver(self.kernel)
        for slot in (*range(5), 4, *range(5, 11)):
            value = 1 if slot != 4 or receiver.state.legacy_slots & (1 << 4) else 2
            for sample in packet_samples(0x80 | (slot << 3) | value):
                self.assertEqual(receiver.update(sample)[0], 0)
        self.assertEqual(receiver.state.legacy_slots, 0x7f0)
        completed = []
        for slot in range(4):
            for sample in packet_samples(0x80 | (slot << 3) | 1):
                legacy = receiver.update(sample)[0]
                if legacy:
                    completed.append(legacy)
        self.assertEqual(completed, [sum(1 << (slot * 3) for slot in range(11))])
        self.assertEqual(receiver.state.legacy_slots, 0)

    def test_raw_type_9_ingress_and_rejection(self):
        rng = random.Random(9)
        stream = test_pen_ccp_c.Stream()
        reference = (ct.c_int16 * 2)(0, 0)
        PhysicalReceiver(self.kernel)
        for bins, chip, expected in ((3, 3, 0), (4, 3, 6), (16, 3, 6), (4, 1, 6)):
            records = test_pen_ccp_c.position_records(rng, 0x58, 9, bins, 10, chip)
            block = b"".join(records)
            frame = test_pen_ccp_c.Frame()
            self.assertEqual(self.kernel.g6ts_pen_ccp_parse(block, len(block), ct.byref(frame)), expected)
            sample = PhysicalSample()
            prepared = self.kernel.g6ts_pen_physical_prepare(ct.byref(frame), reference, 0, ct.byref(sample))
            self.assertEqual(prepared, 0 if expected and chip == 3 else -errno.ENODATA)
            report = test_pen_ccp_c.capimg(7, [(0xff00, block)])
            self.assertEqual(self.kernel.g6ts_pen_stream_ingest(ct.byref(stream), report, len(report), None),
                             bool(expected))
        self.assertEqual((stream.physical_windows, stream.position_windows), (3, 0))

    def test_stream_digital_eraser_latches_physical_phase_gate_and_tool(self):
        profile = test_pen_ccp_c.ButtonProfile(
            test_pen_ccp_c.ButtonFskConfig(gain=10), 100, 100,
            PhysicalTuning(50, test_pen_ccp_c.ControlTuning(4, 8)),
        )
        for symbol in range(8):
            profile.fsk.carriers[symbol][:] = (2 * symbol, 2 * symbol + 1)
        stream = test_pen_ccp_c.Stream()
        orders = ((15, 14, 13, 12, 7, 6, 5, 4), (11, 10, 9, 8, 3, 2, 1, 0))

        def ingest(block, scan):
            report = test_pen_ccp_c.capimg(scan, [(0xff00, block)])
            return self.kernel.g6ts_pen_stream_ingest(ct.byref(stream), report, len(report), ct.byref(profile))

        def marker(scan, cycle, ref_real=160):
            tone = test_pen_ccp_c.FskTone(15, (ref_real,) * 9, (0,) * 9)
            rows = ([tone] * 16, [tone] * 16)
            powers = [tone.power_at(4)] * 32
            packets = test_pen_ccp_c.fsk_pressure_records(
                rows, powers, [30] * 32, [1] * 8, 0x80, scan,
                cycle=cycle, digital_mode=3, window_type=6, chip=0,
            )
            packets.append(test_pen_ccp_c.record(0x5b, bytes(464)))
            return test_pen_ccp_c.record(0x57, struct.pack("<I60x", scan)) + b"".join(packets)

        def button_half(scan, cycle, word, half, qualifier=0):
            bank = [test_pen_ccp_c.FskTone(15, (amp,) * 9, (0,) * 9) for idx in orders[half]
                    for amp in ((100, 180) if word[idx] else (180, 100))]
            powers = [t.power_at(4) for t in bank * 2]
            packets = test_pen_ccp_c.fsk_pressure_records(
                (bank, bank), powers, [30] * 32, [1] * 8, 0x80, scan,
                cycle=cycle, digital_mode=0, window_type=10, chip=4, qualifier=qualifier,
            )
            return test_pen_ccp_c.record(0x57, struct.pack("<I60x", scan)) + b"".join(packets)

        def physical_window(scan, cycle, obs_real, mode=3, qualifier=0):
            zero = test_pen_ccp_c.FskTone(15, (0,) * 9, (0,) * 9)
            active = test_pen_ccp_c.FskTone(15, (obs_real,) * 9, (0,) * 9)
            bank = [active] + [zero] * 15
            rows = (bank, [zero] * 16) if mode != 1 else ([zero] * 16, bank)
            powers = [t.power_at(4) for b in rows for t in b]
            packets = test_pen_ccp_c.fsk_pressure_records(
                rows, powers, [30] * 32, [1] * 8, 0x80, scan,
                cycle=cycle, digital_mode=mode, window_type=9, chip=3, qualifier=qualifier,
            )
            return test_pen_ccp_c.record(0x57, struct.pack("<I60x", scan)) + b"".join(packets)

        self.assertEqual(ingest(marker(1, 10, 160), 1), 0)
        self.assertEqual(tuple(stream.physical_reference), (160, 0))
        self.assertEqual(stream.physical_phase_gate, 0)

        # Digital eraser message (code 2) sets host phase_gate = True, then next window latches receiver gate = 1.
        eraser = test_pen_ccp_c.encode_hamming16_11_odd(6, (1, 0, 0, 0, 0, 0))
        self.assertEqual(ingest(button_half(2, 10, eraser, 0), 2), 1)
        self.assertEqual(ingest(button_half(3, 10, eraser, 1), 3), 1)
        self.assertEqual((stream.controls.tool, stream.controls.phase_gate, stream.physical_phase_gate),
                         (3, True, 0))

        # Next type-9 window latches physical_phase_gate = 1 before decoding.
        self.assertEqual(ingest(physical_window(4, 10, -160, mode=3), 4), 1)
        self.assertEqual((stream.physical_decoded, stream.physical_phase_gate,
                          stream.physical_result.secondary, stream.controls.physical_tool),
                         (1, 1, True, 3))

        # Rejected-qualifier button window triggers MISSING hold without breaking phase_gate until expiry.
        for step in range(4):
            self.assertEqual(ingest(button_half(5 + step, 11 + step, eraser, 0, qualifier=2), 5 + step), 1)
        self.assertEqual((stream.button.state.code, stream.controls.phase_gate), (1, False))

        # Lift resets receiver phase gate, controls, and physical hold while keeping cumulative counts.
        lift = test_pen_ccp_c.record(0x63, b"\x01\0\0\0")
        self.assertEqual(ingest(lift, 20), 1)
        self.assertEqual((stream.physical_phase_gate, stream.controls.tool,
                          stream.controls.phase_gate, stream.physical_decoded),
                         (0, 0, False, 1))
