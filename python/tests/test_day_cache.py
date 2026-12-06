#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Alpar Sandor
"""Day timeline cache (fp.day_timeline): a growing day is extended in place and equals a full build.
Run: PYTHONPATH=python python3 -m unittest python/tests/test_day_cache.py
"""
import os
import tempfile
import unittest

import numpy as np

from adshut import fp

DAY = "2026-11-20"


def records(n, t0=1.7e9, seed=0):
    rng = np.random.default_rng(seed)
    r = np.zeros(n, fp.REC)
    r["t"] = t0 + np.cumsum(rng.uniform(0.15, 0.25, n))
    r["t"][n // 2:] += 30                             # a gap: invalid grid points
    r["z"] = rng.integers(0, 255, (n, 9, 16, 3), dtype=np.uint8)
    return r


class DayCache(unittest.TestCase):
    def test_append_equals_full_build(self):
        rec = records(3000)
        with tempfile.TemporaryDirectory() as tmp:
            src, cache = os.path.join(tmp, "src"), os.path.join(tmp, "cache")
            os.makedirs(os.path.join(src, "fp"))
            path = os.path.join(src, "fp", DAY + ".bin")
            rec[:1200].tofile(path)
            first = fp.day_timeline(DAY, [src], cache)
            self.assertEqual(first.feat.dtype, np.float16)
            with open(path, "ab") as f:                # the TV uploads more of the day
                f.write(rec[1200:].tobytes())
            before = os.path.getmtime(os.path.join(cache, DAY + ".feat"))
            grown = fp.day_timeline(DAY, [src], cache)
            full = fp.Timeline(rec)
            self.assertEqual(len(grown), len(full))
            self.assertTrue(np.array_equal(np.asarray(grown.valid), full.valid))
            self.assertTrue(np.array_equal(np.asarray(grown.zones), full.zones))
            self.assertLess(float(np.max(np.abs(np.asarray(grown.feat, np.float32) - full.feat))), 2e-3)
            self.assertTrue(np.allclose(np.asarray(grown.weight), full.weight))
            again = fp.day_timeline(DAY, [src], cache)  # unchanged: served from the cache as is
            self.assertEqual(len(again), len(full))
            self.assertGreaterEqual(os.path.getmtime(os.path.join(cache, DAY + ".feat")), before)


if __name__ == "__main__":
    unittest.main()
