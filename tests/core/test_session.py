from __future__ import annotations

import unittest
from pathlib import Path

from rpi_visual_stimuli.core.session import build_session_context, sanitize_id


class SessionTests(unittest.TestCase):
    def test_session_naming(self):
        session = build_session_context(
            "retinotopy",
            "mouse 1",
            "notes",
            Path("/mnt/hd"),
            session_stamp="20260725T010203Z",
        )
        self.assertEqual(session.session_id, "mouse_1_20260725T010203Z_retinotopy")
        self.assertTrue(str(session.event_log_path).endswith("_event_log.csv"))
        self.assertTrue(str(session.stimulus_manifest_path).endswith("_stimulus_manifest.json"))
        self.assertEqual(session.session_manifest_path.name, "session_manifest.json")

    def test_blank_and_punctuation_only_mouse_ids_are_rejected(self):
        for mouse_id in ("", "   ", "!!!", "---"):
            with self.assertRaises(ValueError):
                build_session_context("retinotopy", mouse_id, "", Path("/mnt/hd"))
        self.assertEqual(sanitize_id("mouse 1"), "mouse_1")
