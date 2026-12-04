# SPDX-License-Identifier: GPL-2.0
import ctypes as ct
import errno
import random
import shutil
import unittest

from tests import test_pen_ccp_c


class PhysicalState(ct.Structure):
    _fields_ = [
        ("legacy_data", ct.c_uint32), ("legacy_slots", ct.c_uint32),
        ("word", ct.c_uint16), ("word_bits", ct.c_uint16),
        ("invert_data", ct.c_uint16), ("invert_slots", ct.c_uint16),
        ("hold_count", ct.c_uint8 * 2), ("hold_confirmed", ct.c_bool),
        ("override", ct.c_uint8),
    ]


class PhysicalSample(ct.Structure):
    _fields_ = [
        ("power", ct.c_uint32 * 4), ("reference", ct.c_int16 * 2),
        ("observed", ct.c_int16 * 2), ("mode", ct.c_uint8),
        ("phase_gate", ct.c_uint8), ("enabled", ct.c_bool),
    ]


class PhysicalTuning(ct.Structure):
    _fields_ = [("minimum_relative_power", ct.c_uint32), ("map", test_pen_ccp_c.ControlTuning)]


class PhysicalResult(ct.Structure):
    _fields_ = [
        ("legacy_data", ct.c_uint32), ("invert", ct.c_uint8), ("primary", ct.c_bool),
        ("secondary", ct.c_bool), ("override", ct.c_uint8),
    ]

    def values(self):
        return tuple(getattr(self, field) for field, _ in self._fields_)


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
