from __future__ import annotations

import unittest

from rpi_visual_stimuli.core.operator_status import (
    camera_recording_elapsed_sec,
    format_cleanup_status,
)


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

    def test_cleanup_stop_status_includes_elapsed_when_available(self):
        self.assertEqual(
            format_cleanup_status("camera_stop_confirmed"),
            "REC stopped | camera stop confirmed",
        )
        self.assertEqual(
            format_cleanup_status("camera_stop_confirmed", 60.0),
            "REC stopped 00:01:00 | camera stop confirmed",
        )
        self.assertEqual(format_cleanup_status("raw_transfer_started"), "VIDEO | transferring/verifying raw...")
        self.assertEqual(format_cleanup_status("conversion_started"), "VIDEO | converting/verifying MP4...")
        self.assertEqual(format_cleanup_status("camera_data_secured"), "VIDEO | camera data secured")
