# SPDX-License-Identifier: GPL-2.0
"""Exercise the experimental staging target without touching a device or a real DLL."""

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(
    os.name == "posix" and all(shutil.which(x) for x in ("make", "patch", "sha256sum", "awk")),
    "native HEAT staging requires POSIX build tools",
)
class NativeHeatStagingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.stage = Path(folder.name) / "isolated-build"

    def run_stage(self, dll=""):
        return subprocess.run(
            ["make", "-C", str(ROOT / "native-heat"), "stage",
             f"BUILD_DIR={self.stage}", f"PYTHON={sys.executable}",
             f"KDIR={self.stage.parent / 'no-kernel'}", f"PEN_DLL={dll}"],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60,
        )

    def test_stock_sources_stay_unchanged_and_no_default_profile_is_installed(self):
        production = ROOT / "production-v1" / "mshw0485_touch.c"
        before = hashlib.sha256(production.read_bytes()).digest()
        result = self.run_stage()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(hashlib.sha256(production.read_bytes()).digest(), before)
        profile = self.stage / "g6ts_pen_button_profile.h"
        self.assertEqual(profile.read_text().strip(), "#define G6TS_PEN_BUTTON_PROFILE NULL")
        staged = (self.stage / "mshw0485_touch_core.c").read_text()
        self.assertIn("g6ts_pen_stream_ingest(", staged)
        self.assertIn("input_register_device(ts->input)", staged)
        self.assertFalse(any(self.stage.glob("*.ko")))

    def test_unrecognized_processor_cannot_publish_a_profile(self):
        stub = self.stage.parent / "not-a-processor.dll"
        stub.write_bytes(b"synthetic wrong processor")
        result = self.run_stage(stub)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.stage / "g6ts_pen_button_profile.h").exists())
        self.assertFalse((self.stage / "mshw0485_touch_core.c").exists())

