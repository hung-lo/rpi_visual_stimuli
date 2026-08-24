from __future__ import annotations

import unittest

from rpi_visual_stimuli.core.operator_status import camera_recording_elapsed_sec


class OperatorStatusTests(unittest.TestCase):
    def test_camera_elapsed_freezes_at_confirmed_stop(self):
        self.assertEqual(
            camera_recording_elapsed_sec(100, stop_confirmed_monotonic_ns=160),
            0.00000006,
        )

    def test_camera_elapsed_is_not_extended_by_conversion_time(self):
        self.assertEqual(
            camera_recording_elapsed_sec(
                100_000_000_000,
                stop_confirmed_monotonic_ns=160_000_000_000,
                now_monotonic_ns=220_000_000_000,
            ),
            60.0,
        )
