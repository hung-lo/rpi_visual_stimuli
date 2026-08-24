from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from rpi_visual_stimuli.core.session import build_session_context, create_session_directories
from rpi_visual_stimuli.core.session_outputs import (
    SESSION_OUTPUT_SCHEMA_VERSION,
    build_session_manifest,
    resolve_session_status,
    session_status_exit_code,
    write_session_manifest,
)


class SessionOutputTests(unittest.TestCase):
    def test_status_table_and_exit_precedence(self):
        self.assertEqual(resolve_session_status(visual_protocol_completed=True, camera_enabled=False), "complete")
        self.assertEqual(
            resolve_session_status(visual_protocol_completed=True, camera_enabled=True, camera_data_secured=True),
            "complete",
        )
        self.assertEqual(
            resolve_session_status(visual_protocol_completed=True, camera_enabled=True, camera_left_running=True),
            "stimulus_complete_camera_left_running",
        )
        self.assertEqual(
            resolve_session_status(visual_protocol_completed=True, camera_enabled=True, video_pending=True),
            "protocol_complete_video_pending",
        )
        self.assertEqual(
            resolve_session_status(
                visual_protocol_completed=True,
                camera_enabled=True,
                camera_cleanup_error="cleanup failed",
            ),
            "protocol_complete_camera_cleanup_failed",
        )
        self.assertEqual(resolve_session_status(visual_protocol_completed=False, camera_enabled=False, interrupted=True), "interrupted")
        self.assertEqual(
            resolve_session_status(visual_protocol_completed=False, camera_enabled=False, primary_exception=RuntimeError("x")),
            "failed",
        )
        self.assertEqual(
            resolve_session_status(visual_protocol_completed=True, camera_enabled=False, other_cleanup_error="x"),
            "cleanup_failed",
        )
        self.assertEqual(session_status_exit_code("complete"), 0)
        self.assertEqual(session_status_exit_code("stimulus_complete_camera_left_running"), 0)
        self.assertEqual(session_status_exit_code("interrupted"), 130)
        self.assertEqual(session_status_exit_code("protocol_complete_camera_cleanup_failed"), 1)

    def test_general_manifest_is_separate_and_atomic(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session = build_session_context("retinotopy", "V1_001", "notes", Path(temp_dir), session_stamp="stamp")
            create_session_directories(session)
            payload = write_session_manifest(
                session,
                protocol="retinotopy",
                status="complete",
                camera_enabled=True,
            )
            self.assertTrue(session.session_manifest_path.exists())
            self.assertNotEqual(session.session_manifest_path, session.stimulus_manifest_path)
            self.assertEqual(payload["session_output_schema_version"], SESSION_OUTPUT_SCHEMA_VERSION)
            self.assertEqual(payload["status"], "complete")
            self.assertEqual(payload["files"]["stimulus_manifest"], session.stimulus_manifest_path.name)
            self.assertEqual(payload["files"]["video_manifest"], "video/video_manifest.json")
            self.assertEqual(json.loads(session.session_manifest_path.read_text())["protocol"], "retinotopy")
