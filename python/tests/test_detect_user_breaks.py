#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Alpar Sandor
"""Safety rules and the user's own mutes (Detector.end_user_breaks).
Run: PYTHONPATH=python python3 -m unittest python/tests/test_detect_user_breaks.py
"""
import unittest

from adshut import detect


class UserBreaks(unittest.TestCase):
    def run_break(self, end_user_breaks):
        d = detect.Detector()
        d.end_user_breaks = end_user_breaks
        d.user_override(True, 0.0)                       # the user mutes by hand
        return d.tick(detect.MAX_BREAK_S + 1)            # long past the break limit

    def test_hand_mute_kept_by_default(self):
        self.assertEqual(self.run_break(False), [])

    def test_hand_mute_ended_when_enabled(self):
        acts = self.run_break(True)
        self.assertEqual([(a["action"], a["reason"]) for a in acts], [("unmute", "break too long")])

    def test_stop_gives_back_only_with_option(self):
        d = detect.Detector()
        d.user_override(True, 0.0)
        self.assertEqual(d.stop(1.0), [])
        d.end_user_breaks = True
        d.user_override(True, 2.0)
        self.assertEqual([a["action"] for a in d.stop(3.0)], ["unmute"])


if __name__ == "__main__":
    unittest.main()
