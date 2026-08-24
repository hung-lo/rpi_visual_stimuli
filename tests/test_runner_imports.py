"""Import smoke tests for the complete hardware runner modules."""

from __future__ import annotations

import importlib
import unittest


class RunnerImportTests(unittest.TestCase):
    def test_complete_runners_import_under_supported_python(self):
        importlib.import_module("rpi_visual_stimuli.protocols.retinotopy.runner")
        importlib.import_module("rpi_visual_stimuli.protocols.drifting_gratings.runner")

    def test_both_protocol_parsers_accept_shared_identity_overrides(self):
        retinotopy = importlib.import_module("rpi_visual_stimuli.protocols.retinotopy.runner")
        drifting_gratings = importlib.import_module("rpi_visual_stimuli.protocols.drifting_gratings.runner")
        for module in (retinotopy, drifting_gratings):
            args = module.build_parser().parse_args(["--mouse-id", "V1_001", "--session-notes", "notes", "--no-camera"])
            self.assertEqual(args.mouse_id, "V1_001")
            self.assertEqual(args.session_notes, "notes")
            self.assertTrue(args.no_camera)
