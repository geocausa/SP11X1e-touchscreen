# SPDX-License-Identifier: GPL-2.0
"""Replay raw type-6/7/8 CCP position and tilt windows against the local OLED Windows DLL."""
from __future__ import annotations

import argparse
import ctypes as ct
import math
from pathlib import Path
import random
import struct

from tests.replay_pen_button_wire import general_record
from tests.test_pen_ccp_c import (
    ButtonProfile, EdgeFitTuning, KernelPenCcpTests, PositionTuning, SolveTuning, Stream, TiltTuning,
    capimg, record,
)
from tools.check_pen_pressure_oracle import SCRATCH, STOP, WindowsPenOracle, compare
from tools.check_pen_window_oracle import (
    AFTER_CCP_DISPATCH, FRAME_AREA, FRAME_INPUT, PANEL, REPLAY_STATE, check_registered_handlers,
    read_ccp_block,
)
from tools.extract_windows_classifier import find_project_blob
from tools.inspect_pen_ccp import DFT_BIN
from tools.pen_hasta_prototype import PEN_MODEL_GEOMETRY
from tools.read_pen_tuning import (
    PROJECT, position_panel_geometry, position_prefers_ring, read_pen_tuning,
    read_position_edge_gains, read_position_edge_thresholds, read_position_panel_config,
    read_position_receiver_config, read_position_tail_threshold, standard_edge_fit_tuning,
    standard_position_exponents, standard_tilt_margins,
)


HEAP_BASE = 0x20000000
HEAP_SIZE = 0x400000
THUNK_BASE = 0x21000000
THUNK_SIZE = 0x10000
STATE_BASE = 0x22000000
STATE_SIZE = 0x80000


def parse_pe_iat(dll_bytes: bytes) -> dict[int, tuple[str, str]]:
    """Map IAT slot RVAs to (dll_name, func_name) for Unicorn import hooking."""
    pe_off = struct.unpack_from("<I", dll_bytes, 0x3C)[0]
    opt_off = pe_off + 24
    num_sec = struct.unpack_from("<H", dll_bytes, pe_off + 6)[0]
    opt_size = struct.unpack_from("<H", dll_bytes, pe_off + 20)[0]
    sec_off = opt_off + opt_size
    sections = []
    for i in range(num_sec):
        off = sec_off + i * 40
        vsize, va, rsize, roff = struct.unpack_from("<4I", dll_bytes, off + 8)
        sections.append((va, max(vsize, rsize), roff))

    def rva_to_off(rva: int) -> int:
        for va, span, roff in sections:
            if va <= rva < va + span:
                return roff + (rva - va)
        raise ValueError(f"RVA 0x{rva:x} not in any section")

    def read_cstr(rva: int) -> str:
        off = rva_to_off(rva)
        end = dll_bytes.index(b"\x00", off)
        return dll_bytes[off:end].decode("ascii", errors="replace")

    imp_rva, imp_size = struct.unpack_from("<2I", dll_bytes, opt_off + 120)
    slots: dict[int, tuple[str, str]] = {}
    if not imp_rva or not imp_size:
        return slots
    desc = rva_to_off(imp_rva)
    while True:
        orig_thunk, _ts, _fwd, name_rva, first_thunk = struct.unpack_from("<5I", dll_bytes, desc)
        if not name_rva:
            break
        dll_name = read_cstr(name_rva).lower()
        thunk_rva = orig_thunk or first_thunk
        i = 0
        while True:
            entry = struct.unpack_from("<Q", dll_bytes, rva_to_off(thunk_rva + i * 8))[0]
            if not entry:
                break
            if entry & (1 << 63):
                fname = f"ord_{entry & 0xFFFF}"
            else:
                fname = read_cstr((entry & 0x7FFFFFFF) + 2)
            slots[first_thunk + i * 8] = (dll_name, fname)
            i += 1
        desc += 20
    return slots


class WindowsReceiverPositionOracle(WindowsPenOracle):
    """Full Windows Receiver::Init + Receiver::ProcessFrame harness in Unicorn."""

    def __init__(self, dll: Path):
        from unicorn import UC_HOOK_CODE

        super().__init__(dll)
        self.dll = dll
        cpu = self.cpu

        cpu.mem_map(SCRATCH + 0x10000, 0x2000)
        cpu.mem_map(FRAME_AREA, 0x10000)
        cpu.mem_map(HEAP_BASE, HEAP_SIZE)
        cpu.mem_map(THUNK_BASE, THUNK_SIZE)
        cpu.mem_map(STATE_BASE, STATE_SIZE)
        self._heap_ptr = HEAP_BASE + 0x100

        # Patch all IAT slots with RET stubs and hook CRT/math imports.
        iat = parse_pe_iat(dll.read_bytes())
        self._thunk_names: dict[int, str] = {}
        thunk_addr = THUNK_BASE
        for slot_rva, (_dll_name, fname) in sorted(iat.items()):
            cpu.mem_write(thunk_addr, struct.pack("<I", 0xD65F03C0))  # ret
            cpu.mem_write(self.base + slot_rva, struct.pack("<Q", thunk_addr))
            self._thunk_names[thunk_addr] = fname
            thunk_addr += 4
        self.ret_stub = thunk_addr
        cpu.mem_write(self.ret_stub, struct.pack("<I", 0xD65F03C0))
        cpu.hook_add(UC_HOOK_CODE, self._on_thunk, begin=THUNK_BASE, end=thunk_addr - 4)

        # Register CCP handlers and wire TLS + optional host callbacks.
        check_registered_handlers(self)
        callbacks = FRAME_AREA + 0xF800
        cpu.mem_write(callbacks, struct.pack("<4Q", callbacks + 8,
                                             self.ret_stub, self.ret_stub, self.ret_stub))
        cpu.mem_write(REPLAY_STATE + 0x666E, struct.pack("<Q", callbacks))
        cpu.mem_write(self.base + 0x7F6480, struct.pack("<Q", self.ret_stub))
        thread, slots, tls = (SCRATCH + x for x in (0x1100, 0x1200, 0x1300))
        tls_index, = struct.unpack("<I", cpu.mem_read(self.base + 0x9160B8, 4))
        cpu.mem_write(thread + 88, struct.pack("<Q", slots))
        cpu.mem_write(slots + 8 * tls_index, struct.pack("<Q", tls))
        cpu.reg_write(self.reg.UC_ARM64_REG_X18, thread)

        # Hook internal memset (0x7EB158), feedback stub (0x62998), and CCP dispatch stop.
        for rva, callback in ((0x7EB158, self._memset_hook),
                              (AFTER_CCP_DISPATCH, self._after_dispatch),
                              (0x62998, self._skip_hook)):
            target = self.base + rva
            cpu.hook_add(UC_HOOK_CODE, callback, begin=target, end=target)

        self.host = STATE_BASE + 0x0000
        self.ant_map0 = STATE_BASE + 0x7000
        self.ant_map1 = STATE_BASE + 0x7400
        self.nil_node = STATE_BASE + 0x7800
        self.aux = STATE_BASE + 0x7C00
        self.region = STATE_BASE + 0x8000
        self.receiver_out = STATE_BASE + 0x10000
        self.proj = STATE_BASE + 0x20000
        self.receiver = self.host + 0x1B70

        self._init_receiver()

    def _memset_hook(self, uc, _addr: int, _size: int, _data) -> None:
        reg = self.reg
        dst = uc.reg_read(reg.UC_ARM64_REG_X0)
        val = uc.reg_read(reg.UC_ARM64_REG_X1) & 0xFF
        length = uc.reg_read(reg.UC_ARM64_REG_X2)
        if length:
            uc.mem_write(dst, bytes((val,)) * length)
        uc.reg_write(reg.UC_ARM64_REG_X0, dst)
        uc.reg_write(reg.UC_ARM64_REG_PC, uc.reg_read(reg.UC_ARM64_REG_LR))

    def _skip_hook(self, uc, _addr: int, _size: int, _data) -> None:
        uc.reg_write(self.reg.UC_ARM64_REG_PC, uc.reg_read(self.reg.UC_ARM64_REG_LR))

    def _after_dispatch(self, uc, _addr: int, _size: int, _data) -> None:
        uc.reg_write(self.reg.UC_ARM64_REG_PC, STOP)

    def _alloc(self, size: int) -> int:
        size = max(16, (size + 15) & ~15)
        ptr = self._heap_ptr
        self._heap_ptr += size
        if self._heap_ptr >= HEAP_BASE + HEAP_SIZE:
            raise RuntimeError("Unicorn scratch heap exhausted")
        self.cpu.mem_write(ptr, bytes(size))
        return ptr

    def _read_f64(self, reg_id: int) -> float:
        return struct.unpack("<d", struct.pack("<Q", self.cpu.reg_read(reg_id) & ((1 << 64) - 1)))[0]

    def _write_f64(self, reg_id: int, val: float) -> None:
        self.cpu.reg_write(reg_id, struct.unpack("<Q", struct.pack("<d", float(val)))[0])

    def _read_f32(self, reg_id: int) -> float:
        return struct.unpack("<f", struct.pack("<I", self.cpu.reg_read(reg_id) & 0xFFFFFFFF))[0]

    def _write_f32(self, reg_id: int, val: float) -> None:
        self.cpu.reg_write(reg_id, struct.unpack("<I", struct.pack("<f", float(val)))[0])

    def _on_thunk(self, uc, addr: int, _size: int, _data) -> None:
        reg = self.reg
        name = self._thunk_names.get(addr, "")
        x0 = uc.reg_read(reg.UC_ARM64_REG_X0)
        x1 = uc.reg_read(reg.UC_ARM64_REG_X1)
        x2 = uc.reg_read(reg.UC_ARM64_REG_X2)
        if name in ("malloc", "??2@YAPEAX_K@Z", "??_U@YAPEAX_K@Z"):
            uc.reg_write(reg.UC_ARM64_REG_X0, self._alloc(x0))
        elif name == "calloc":
            uc.reg_write(reg.UC_ARM64_REG_X0, self._alloc(x0 * x1))
        elif name in ("free", "??3@YAXPEAX@Z", "??3@YAXPEAX_K@Z", "??_V@YAXPEAX@Z"):
            pass
        elif name == "memset":
            if x2:
                uc.mem_write(x0, bytes([x1 & 0xFF]) * x2)
            uc.reg_write(reg.UC_ARM64_REG_X0, x0)
        elif name in ("memcpy", "memmove"):
            if x2:
                uc.mem_write(x0, bytes(uc.mem_read(x1, x2)))
            uc.reg_write(reg.UC_ARM64_REG_X0, x0)
        elif name == "_hypotf":
            self._write_f32(reg.UC_ARM64_REG_S0, math.hypot(self._read_f32(reg.UC_ARM64_REG_S0),
                                                            self._read_f32(reg.UC_ARM64_REG_S1)))
        elif name == "powf":
            self._write_f32(reg.UC_ARM64_REG_S0, math.pow(self._read_f32(reg.UC_ARM64_REG_S0),
                                                          self._read_f32(reg.UC_ARM64_REG_S1)))
        elif name == "pow":
            self._write_f64(reg.UC_ARM64_REG_D0, math.pow(self._read_f64(reg.UC_ARM64_REG_D0),
                                                          self._read_f64(reg.UC_ARM64_REG_D1)))
        elif name == "exp":
            self._write_f64(reg.UC_ARM64_REG_D0, math.exp(self._read_f64(reg.UC_ARM64_REG_D0)))
        elif name == "sqrt":
            self._write_f64(reg.UC_ARM64_REG_D0, math.sqrt(self._read_f64(reg.UC_ARM64_REG_D0)))
        elif name == "sqrtf":
            self._write_f32(reg.UC_ARM64_REG_S0, math.sqrt(self._read_f32(reg.UC_ARM64_REG_S0)))
        elif name == "asin":
            self._write_f64(reg.UC_ARM64_REG_D0, math.asin(self._read_f64(reg.UC_ARM64_REG_D0)))
        elif name == "asinf":
            self._write_f32(reg.UC_ARM64_REG_S0, math.asin(self._read_f32(reg.UC_ARM64_REG_S0)))
        elif name == "atan":
            self._write_f64(reg.UC_ARM64_REG_D0, math.atan(self._read_f64(reg.UC_ARM64_REG_D0)))
        elif name == "atan2":
            self._write_f64(reg.UC_ARM64_REG_D0, math.atan2(self._read_f64(reg.UC_ARM64_REG_D0),
                                                            self._read_f64(reg.UC_ARM64_REG_D1)))
        elif name == "atan2f":
            self._write_f32(reg.UC_ARM64_REG_S0, math.atan2(self._read_f32(reg.UC_ARM64_REG_S0),
                                                            self._read_f32(reg.UC_ARM64_REG_S1)))
        elif name == "sin":
            self._write_f64(reg.UC_ARM64_REG_D0, math.sin(self._read_f64(reg.UC_ARM64_REG_D0)))
        elif name == "cos":
            self._write_f64(reg.UC_ARM64_REG_D0, math.cos(self._read_f64(reg.UC_ARM64_REG_D0)))
        elif name == "tan":
            self._write_f64(reg.UC_ARM64_REG_D0, math.tan(self._read_f64(reg.UC_ARM64_REG_D0)))
        elif name in ("InitializeCriticalSectionEx", "InitializeCriticalSection", "TlsAlloc"):
            uc.reg_write(reg.UC_ARM64_REG_X0, 1)
        else:
            uc.reg_write(reg.UC_ARM64_REG_X0, 0)

    def _init_receiver(self) -> None:
        cpu, reg = self.cpu, self.reg
        image = self.dll.read_bytes()
        proj_off, proj_size = find_project_blob(image, PROJECT)
        panel_cfg = image[proj_off:proj_off + proj_size]
        geom = position_panel_geometry(panel_cfg)
        n0, n1 = geom.antenna_counts

        cpu.mem_write(self.proj, panel_cfg)
        cpu.mem_write(self.base + 0x909648, struct.pack("<Q", self.proj))

        # Run global project geometry setup (0x6D158..0x6D190).
        cpu.reg_write(reg.UC_ARM64_REG_X19, self.host)
        cpu.reg_write(reg.UC_ARM64_REG_X21, self.base + 0x909000)
        cpu.emu_start(self.base + 0x6D158, self.base + 0x6D190, count=20000)

        # Initialize Host fields and pen tuning subobject.
        self.call(0x6C6A0, self.host, instruction_limit=50000)
        self.call(0x21578, self.host + 0x32C8, self.proj + 0x490, instruction_limit=50000)

        # Single-panel antenna maps (identity 0..n-1).
        cpu.mem_write(self.ant_map0, bytes(range(n0)))
        cpu.mem_write(self.ant_map1, bytes(range(n1)))
        cpu.mem_write(self.base + 0x9090A8, struct.pack("<HH4xQQ", n0, n1, self.ant_map0, self.ant_map1))
        cpu.mem_write(self.host + 0x3160 + 16, struct.pack("<QQ", self.ant_map0, self.ant_map1))

        # Empty MSVC std::map nil sentinel at aux + 8.
        cpu.mem_write(self.nil_node, struct.pack("<3QBB6x", self.nil_node, self.nil_node, self.nil_node, 1, 1))
        cpu.mem_write(self.aux + 8, struct.pack("<QQ", self.nil_node, 0))

        # Run Receiver::Init (0x6C558..0x6C60C).
        cpu.reg_write(reg.UC_ARM64_REG_SP, cpu.reg_read(reg.UC_ARM64_REG_SP) - 0x200)
        cpu.reg_write(reg.UC_ARM64_REG_X19, self.host)
        cpu.reg_write(reg.UC_ARM64_REG_X20, self.proj)
        cpu.reg_write(reg.UC_ARM64_REG_X22, 0x2CA0)
        cpu.reg_write(reg.UC_ARM64_REG_X23, self.aux)
        cpu.emu_start(self.base + 0x6C558, self.base + 0x6C60C, count=50000)

        # Configure single-panel active region (0..n0-1, 0..n1-1).
        cpu.mem_write(self.region, struct.pack("<4x4B", 0, n0 - 1, 0, n1 - 1))
        cpu.mem_write(self.host + 0x1BE0 + 560, struct.pack("<I4xQ", 1, self.region))

        # Wire CCP replay state for 0x68008 -> 0x67730 -> 0x36E60.
        cpu.mem_write(PANEL, struct.pack("<HH76x", n0, n1))
        cpu.mem_write(REPLAY_STATE + 59, struct.pack("<Q", PANEL))
        cpu.mem_write(REPLAY_STATE + 35, struct.pack("<Q", FRAME_AREA))

    def process_block(self, block: bytes) -> dict:
        read_ccp_block(self, block)
        self.call(0x67730, REPLAY_STATE, instruction_limit=50000)
        ready = self.cpu.reg_read(self.reg.UC_ARM64_REG_W0)
        if ready != 1:
            raise AssertionError(f"Windows 0x67730 did not produce ready frame: w0={ready}")
        self.cpu.mem_write(self.receiver_out, bytes(368))
        self.call(0x36E60, self.receiver, self.receiver_out, FRAME_INPUT, instruction_limit=150000)
        raw = bytes(self.cpu.mem_read(self.receiver_out, 368))
        x, y = struct.unpack_from("<2i", raw, 120)
        coarse_x, coarse_y = struct.unpack_from("<2i", raw, 128)
        adj_x, adj_y = struct.unpack_from("<2i", raw, 136)
        tilt, azimuth = struct.unpack_from("<2H", raw, 160)
        axis0, axis1 = raw[192], raw[193]
        pos_state = struct.unpack_from("<I", raw, 196)[0]
        edge_mode = raw[205]
        adj_valid = raw[221]
        return {
            "x": x, "y": y,
            "coarse": (coarse_x, coarse_y),
            "tilt": tilt, "azimuth": azimuth,
            "axis_state": (axis0, axis1),
            "pos_state": pos_state,
            "edge_mode": edge_mode,
            "adj": (adj_x, adj_y, adj_valid),
        }

    def reset_position_state(self) -> None:
        # Clear cached ring/secondary state in Windows Receiver + PositionSolver on lift.
        self.call(0x20948, self.receiver + 0x1368, instruction_limit=50000)
        solver = struct.unpack_from("<Q", self.cpu.mem_read(self.receiver + 0x1368 + 40, 8))[0]
        self.cpu.mem_write(solver + 604, b"\x7f\x7f")
        self.cpu.mem_write(solver + 2352, struct.pack("<2d", -1.0, -1.0))
        self.cpu.mem_write(self.receiver + 0x1490, bytes(144))


def build_oled_profile(dll: Path) -> ButtonProfile:
    receiver = read_position_receiver_config(dll)
    panel = read_position_panel_config(dll)
    geom = position_panel_geometry(panel)
    scales = geom.scales()
    exponents = standard_position_exponents(receiver, 0)
    margins = standard_tilt_margins(receiver)
    edge_gains = read_position_edge_gains(dll)
    upper_thr, lower_thr = read_position_edge_thresholds(dll)
    edge_coeffs, edge_min_amp = standard_edge_fit_tuning(receiver)

    def f32(val: float) -> int:
        return struct.unpack("<I", struct.pack("<f", val))[0]

    prep = PositionTuning(
        upper_threshold=upper_thr,
        lower_threshold=lower_thr,
        prefer_ring=position_prefers_ring(receiver),
    )
    for mode in range(3):
        for bank in range(2):
            for side in range(2):
                prep.edge_gain[mode][bank][side] = f32(edge_gains[mode][bank][side])

    edge = EdgeFitTuning()
    edge.tail_amplitude_threshold = read_position_tail_threshold(dll)
    for bank in range(2):
        edge.min_amplitude[bank] = edge_min_amp[bank]
        for side in range(2):
            edge.coeffs[bank][side][0] = edge_coeffs[bank][side][0]
            edge.coeffs[bank][side][1] = edge_coeffs[bank][side][1]

    tilt = TiltTuning(
        pitch_mm=(ct.c_uint32 * 2)(f32(scales[0] / 100.0), f32(scales[1] / 100.0)),
        inverse_length=f32(PEN_MODEL_GEOMETRY[0][0]),
        ring_margin=f32(margins[0]),
        tip_margin=f32(margins[1]),
        flip_x=False,
        flip_y=False,
    )

    solve = SolveTuning(prepare=prep, edge=edge, tilt=tilt)
    for mode in range(2):
        for bank in range(2):
            solve.exponents[mode][bank] = f32(exponents[mode][bank])
    for bank in range(2):
        solve.scales[bank] = f32(scales[bank])

    profile = ButtonProfile()
    profile.position = solve
    return profile


def gaussian_row(center_pos: float, first_ant: int, peak_ant: int, peak_amp: float,
                 sigma: float, rng: random.Random) -> bytes:
    """Build a 48-byte DFT_BIN row with clean bell-shaped complex amplitudes."""
    reals = []
    imags = []
    phase = rng.uniform(0.0, 2.0 * math.pi)
    c, s = math.cos(phase), math.sin(phase)
    powers = []
    for idx in range(9):
        ant = first_ant + idx
        d = ant - center_pos
        amp = peak_amp * math.exp(-0.5 * (d / sigma) ** 2)
        amp = max(0.0, min(28000.0, amp))
        re = int(round(amp * c))
        im = int(round(amp * s))
        re = max(-32768, min(32767, re))
        im = max(-32768, min(32767, im))
        reals.append(re)
        imags.append(im)
        powers.append(re * re + im * im)
    center_power = powers[4]
    return DFT_BIN.pack(0, center_power, *reals, *imags, first_ant, first_ant + 8, peak_ant, 0)


def make_position_block(
    rng: random.Random, *, kind: int, window_type: int, scan: int, cycle: int,
    limits: tuple[int, int, int, int],
    tip_pos: tuple[float, float], tip_peak: tuple[int, int], tip_amp: tuple[float, float],
    ring_offset: tuple[float, float] | None, ring_amp: tuple[float, float],
    ring_peak_shift: tuple[int, int] = (0, 0),
    ring_code: int = 0, qualifier: int = 0, detection_active: int = 1,
    chip: int = 2, sigma: float = 0.9,
) -> bytes:
    low0, high0, low1, high1 = limits
    bins = 4
    # Primary uses bin 0, secondary uses bin 1.
    jnr_size, jnr_off = (96, 54) if kind == 0x58 else (100, 60)
    jnr = bytearray(jnr_size)
    # Mark bank 0 & bank 1 primary (and secondary if ring_offset is set) present.
    jnr[jnr_off + 0] = 1
    jnr[jnr_off + 1] = 1
    jnr[jnr_off + 2] = 1 if ring_offset is not None else 0
    jnr[jnr_off + 3] = 1 if ring_offset is not None else 0

    selection = struct.pack("<136x4B5xBBx", 0, 0, 1, 1, window_type, scan & 255)
    rows = []
    for bank in range(2):
        t_pos = tip_pos[bank]
        t_pk = tip_peak[bank]
        t_first = t_pk - 4
        rows.append(gaussian_row(t_pos, t_first, t_pk, tip_amp[bank], sigma, rng))
        if ring_offset is not None:
            r_pos = t_pos + ring_offset[bank]
            r_pk = t_pk + ring_peak_shift[bank]
            r_first = r_pk - 4
            rows.append(gaussian_row(r_pos, r_first, r_pk, ring_amp[bank], sigma * 1.15, rng))
        else:
            rows.append(DFT_BIN.pack(0, 0, *([0] * 18), t_first, t_first + 8, t_pk, 0))
        # Pad remaining bins
        for _ in range(bins - 2):
            rows.append(DFT_BIN.pack(0, 0, *([0] * 18), 0, 8, -1, 0))

    dft = struct.pack("<IBBHBB2x", scan, bins, scan & 255, 0, 0, window_type) + b"".join(rows)
    lim_rec = struct.pack("<4x4B4x", low0, high0, low1, high1)
    meta_rec = struct.pack("<IBB10x", cycle, scan & 255, window_type)
    det_rec = struct.pack("<8xBBBBBBBx", detection_active, qualifier, ring_code, 0, chip, scan & 255, window_type)
    recs = [
        record(kind, jnr),
        record(0x59, bytes(64)),
        record(0x5A, selection),
        record(0x5C, dft),
        record(0x5D, lim_rec),
        record(0x5E, bytes(28)),
        record(0x5F, meta_rec),
        record(0x62, det_rec),
        record(0x81, bytes(16)),
    ]
    if window_type == 6:
        recs.append(record(0x5B, bytes(464)))
    return general_record(scan) + b"".join(recs)


def replay(dll: Path, kernel) -> None:
    oracle = WindowsReceiverPositionOracle(dll)
    profile = build_oled_profile(dll)
    stream = Stream()

    rng = random.Random(0x2C0E0)
    limits = (0, 67, 0, 45)
    categories_seen = set()

    for case in range(1024):
        kind = (0x58, 0x80)[case % 2]
        wtype = (6, 7, 8)[case % 3]
        role = wtype - 6
        chip = 0 if role == 0 else (1 if role == 1 else 2)
        qualifier = 0
        detection_active = 1
        ring_code = 0
        ring_peak_shift = (0, 0)
        ring_offset: tuple[float, float] | None = (rng.uniform(-0.8, 0.8), rng.uniform(-0.8, 0.8))
        tip_amp = (rng.uniform(2500.0, 9000.0), rng.uniform(2500.0, 9000.0))
        ring_amp = (rng.uniform(1200.0, 5000.0), rng.uniform(1200.0, 5000.0))

        mode_sel = case % 16
        if mode_sel == 0:
            # Low edge on bank 0 (including negative centroid).
            tip_peak = (0, rng.randint(5, 40))
            tip_pos = (rng.uniform(-0.4, 0.45), tip_peak[1] + rng.uniform(-0.4, 0.4))
            categories_seen.add("edge_low_x")
        elif mode_sel == 1:
            # High edge on bank 0.
            tip_peak = (67, rng.randint(5, 40))
            tip_pos = (67.0 + rng.uniform(-0.45, 0.4), tip_peak[1] + rng.uniform(-0.4, 0.4))
            categories_seen.add("edge_high_x")
        elif mode_sel == 2:
            # Low edge on bank 1.
            tip_peak = (rng.randint(5, 62), 0)
            tip_pos = (tip_peak[0] + rng.uniform(-0.4, 0.4), rng.uniform(-0.4, 0.45))
            categories_seen.add("edge_low_y")
        elif mode_sel == 3:
            # High edge on bank 1.
            tip_peak = (rng.randint(5, 62), 45)
            tip_pos = (tip_peak[0] + rng.uniform(-0.4, 0.4), 45.0 + rng.uniform(-0.45, 0.4))
            categories_seen.add("edge_high_y")
        elif mode_sel == 4:
            # Corner (both axes on edge).
            p0 = rng.choice((0, 67))
            p1 = rng.choice((0, 45))
            tip_peak = (p0, p1)
            tip_pos = (p0 + rng.uniform(-0.35, 0.35), p1 + rng.uniform(-0.35, 0.35))
            categories_seen.add("corner_edge")
        elif mode_sel == 5:
            # Low-amplitude edge -> exercises edge min_amplitude gate (3600 * 0.7).
            tip_peak = (0, rng.randint(5, 40))
            tip_pos = (0.1, float(tip_peak[1]))
            tip_amp = (rng.uniform(300.0, 2200.0), rng.uniform(300.0, 2200.0))
            categories_seen.add("edge_low_amp")
        elif mode_sel == 6:
            # Near-edge (peak == low + 1 or high - 1).
            p0 = rng.choice((1, 66))
            p1 = rng.choice((1, 44))
            tip_peak = (p0, p1)
            tip_pos = (p0 + rng.uniform(-0.3, 0.3), p1 + rng.uniform(-0.3, 0.3))
            categories_seen.add("near_edge")
        elif mode_sel == 7:
            # High tilt interior (ring offset up to ~1.4 antennas).
            tip_peak = (rng.randint(8, 58), rng.randint(8, 37))
            tip_pos = (tip_peak[0] + rng.uniform(-0.35, 0.35), tip_peak[1] + rng.uniform(-0.35, 0.35))
            ring_offset = (rng.uniform(-1.3, 1.3), rng.uniform(-1.3, 1.3))
            categories_seen.add("high_tilt")
        elif mode_sel == 8:
            # Ring absent (ring_code=2, secondary flat/zero) -> tests ring unavailable.
            tip_peak = (rng.randint(8, 58), rng.randint(8, 37))
            tip_pos = (tip_peak[0] + rng.uniform(-0.35, 0.35), tip_peak[1] + rng.uniform(-0.35, 0.35))
            ring_offset = None
            ring_code = 2
            categories_seen.add("no_ring")
        elif mode_sel == 9:
            # Ring peak shifted by ±1 antenna relative to tip peak.
            tip_peak = (rng.randint(8, 58), rng.randint(8, 37))
            tip_pos = (tip_peak[0] + rng.uniform(-0.35, 0.35), tip_peak[1] + rng.uniform(-0.35, 0.35))
            ring_peak_shift = (rng.choice((-1, 0, 1)), rng.choice((-1, 0, 1)))
            categories_seen.add("ring_shift")
        elif mode_sel == 10:
            # Various ring codes (1, 2, 3).
            tip_peak = (rng.randint(8, 58), rng.randint(8, 37))
            tip_pos = (tip_peak[0] + rng.uniform(-0.35, 0.35), tip_peak[1] + rng.uniform(-0.35, 0.35))
            ring_code = rng.choice((1, 2, 3))
            categories_seen.add(f"ring_code_{ring_code}")
        elif mode_sel == 11:
            # Rejected qualifier (2, 3, 4).
            tip_peak = (rng.randint(8, 58), rng.randint(8, 37))
            tip_pos = (float(tip_peak[0]), float(tip_peak[1]))
            qualifier = rng.choice((2, 3, 4))
            categories_seen.add("rejected_qualifier")
        elif mode_sel == 12:
            # detection_active == 0 (rejected at 0x370d4).
            tip_peak = (rng.randint(8, 58), rng.randint(8, 37))
            tip_pos = (float(tip_peak[0]), float(tip_peak[1]))
            detection_active = 0
            categories_seen.add("detection_inactive")
        else:
            # General interior position + tilt.
            tip_peak = (rng.randint(4, 63), rng.randint(4, 41))
            tip_pos = (tip_peak[0] + rng.uniform(-0.45, 0.45), tip_peak[1] + rng.uniform(-0.45, 0.45))
            categories_seen.add("interior")

        block = make_position_block(
            rng, kind=kind, window_type=wtype, scan=case + 1, cycle=case // 3 + 1,
            limits=limits, tip_pos=tip_pos, tip_peak=tip_peak, tip_amp=tip_amp,
            ring_offset=ring_offset, ring_amp=ring_amp, ring_peak_shift=ring_peak_shift,
            ring_code=ring_code, qualifier=qualifier, detection_active=detection_active,
            chip=chip,
        )

        win = oracle.process_block(block)
        report = capimg(case + 1, [(0xff00, block)])
        rc = kernel.g6ts_pen_stream_ingest(ct.byref(stream), report, len(report), ct.byref(profile))
        expected_rc = 0 if wtype == 6 else 1
        compare("stream position ingest rc", rc, expected_rc, (case, wtype))

        res = stream.position_result
        win_valid = (detection_active == 1 and qualifier not in (2, 3, 4)
                     and win["axis_state"][0] < 5 and win["axis_state"][1] != 5)
        compare("position valid", bool(res.valid), win_valid,
                (case, mode_sel, wtype, qualifier, detection_active, win["pos_state"], win["axis_state"],
                 tuple(res.state), res.edge_mode, win["edge_mode"]))
        if win_valid:
            compare("position x, y", (res.x, res.y), (win["x"], win["y"]),
                    (case, mode_sel, wtype, tip_peak, tip_pos, win["axis_state"], res.edge_mode))
            compare("polar tilt, azimuth", (res.polar.tilt, res.polar.azimuth), (win["tilt"], win["azimuth"]),
                    (case, mode_sel, wtype, tip_peak, ring_offset, ring_code, win["axis_state"], res.ring_valid))
            compare("axis state", tuple(res.state), win["axis_state"],
                    (case, mode_sel, wtype, tip_peak))
            compare("pos state", res.pos_state, win["pos_state"],
                    (case, mode_sel, wtype, tip_peak))
            compare("edge mode", res.edge_mode, win["edge_mode"],
                    (case, mode_sel, wtype, tip_peak))
        else:
            compare("invalid pos state", res.pos_state, win["pos_state"],
                    (case, mode_sel, wtype, tip_peak))
        if detection_active == 1 and qualifier not in (2, 3, 4):
            k_coarse = (res.coarse_x, res.coarse_y) if res.coarse_valid else (-1, -1)
            compare("coarse hover x, y", k_coarse, win["coarse"],
                    (case, mode_sel, wtype, tip_peak, tip_pos))

        if case % 64 == 63:
            lift = record(0x63, b"\x01\0\0\0")
            report = capimg(case + 2, [(0xff00, lift)])
            compare("stream lift ingest",
                    kernel.g6ts_pen_stream_ingest(ct.byref(stream), report, len(report), ct.byref(profile)),
                    1, (case,))
            oracle.reset_position_state()

    print(f"Native HEAT position + edge + ring + tilt wire handoff: 1,024 type-6/7/8 windows matched ({len(categories_seen)} categories)")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dll", type=Path)
    args = parser.parse_args()
    KernelPenCcpTests.setUpClass()
    try:
        replay(args.dll, KernelPenCcpTests.ccp)
    finally:
        KernelPenCcpTests.doClassCleanups()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
