#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Read the carrier map and verified pen tuning fields from a local OLED Windows DLL."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.check_pen_pressure_oracle import DLL_SHA256
from tools.extract_windows_classifier import find_project_blob

PROJECT = 0x0C83
TUNING_OFFSET = 0x20F0
TUNING_LENGTH = 298
ROLE_TABLES = {0: (0xEC, 1), 1: (0xB4, 2), 2: (0xD0, 2), 4: (0x04, 8), 5: (0x68, 6)}
TUNING_FIELDS = {
    "fsk_power_gain": 248,
    "normalised_score_scale": 253,
    "correlation_power_gain": 254,
    "reference_floor_scale": 292,
    "normalised_reference_divisor_scale": 293,
    "coherent_radius_alternate": 294,
    "coherent_radius_default": 295,
    "single_carrier_floor_scale": 297,
}


def read_pen_tuning(dll: Path) -> bytes:
    image = dll.read_bytes()
    if sha256(image).hexdigest() != DLL_SHA256:
        raise ValueError("expected the reviewed TouchPenProcessor0C83.dll v26.6.139.0")
    offset, size = find_project_blob(image, PROJECT)
    end = TUNING_OFFSET + TUNING_LENGTH
    if end > size:
        raise ValueError("the project block does not contain the pen tuning fields")
    return image[offset + TUNING_OFFSET:offset + end]


def carrier_pairs(tuning: bytes, role: int) -> tuple[tuple[int | None, int | None], ...]:
    if role not in ROLE_TABLES:
        return ()
    offset, count = ROLE_TABLES[role]
    if offset + 12 * count > len(tuning):
        raise ValueError("truncated carrier table")
    pairs = []
    for index in range(count):
        start = offset + 12 * index + 4
        zero, one = tuning[start:start + 2]
        if any(row >= 16 and row != 255 for row in (zero, one)):
            raise ValueError("carrier row is outside the DFT bank")
        pairs.append((None if zero == 255 else zero, None if one == 255 else one))
    return tuple(pairs)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dll", type=Path)
    args = parser.parse_args()
    try:
        tuning = read_pen_tuning(args.dll)
        result = {"project_id": PROJECT, "carrier_pairs_by_role": {
            role: carrier_pairs(tuning, role) for role in ROLE_TABLES
        }, "settings": {name: tuning[offset] for name, offset in TUNING_FIELDS.items()}}
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
