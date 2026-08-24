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
    write_final_session_status,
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

    def test_general_manifest_is_separate_and_only_references_existing_video_artifacts(self):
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
            self.assertIsNone(payload["files"]["video_manifest"])
            self.assertEqual(json.loads(session.session_manifest_path.read_text())["protocol"], "retinotopy")

            video_manifest = session.video_directory / "video_manifest.json"
            video_manifest.write_text("{}\n", encoding="utf-8")
            payload = write_session_manifest(
                session,
                protocol="retinotopy",
                status="complete",
                camera_enabled=True,
            )
            self.assertEqual(payload["files"]["video_manifest"], "video/video_manifest.json")

            payload = build_session_manifest(
                session,
                protocol="retinotopy",
                status="complete",
                camera_enabled=False,
            )
            self.assertIsNone(payload["files"]["video_manifest"])

    def test_left_running_manifest_does_not_advertise_missing_video_manifest(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session = build_session_context("retinotopy", "V1_001", "notes", Path(temp_dir), session_stamp="stamp")
            create_session_directories(session)
            payload = write_session_manifest(
                session,
                protocol="retinotopy",
                status="stimulus_complete_camera_left_running",
                camera_enabled=True,
            )
            self.assertEqual(payload["status"], "stimulus_complete_camera_left_running")
            self.assertIsNone(payload["files"]["video_manifest"])

    def test_final_status_is_written_consistently_for_both_protocols(self):
        statuses = (
            "complete",
            "protocol_complete_video_pending",
            "protocol_complete_camera_cleanup_failed",
            "stimulus_complete_camera_left_running",
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            for protocol in ("retinotopy", "drifting_gratings"):
                for index, status in enumerate(statuses):
                    session = build_session_context(
                        protocol,
                        "V1_001",
                        "notes",
                        Path(temp_dir),
                        session_stamp=f"stamp_{protocol}_{index}",
                    )
                    create_session_directories(session)
                    metadata, manifest = write_final_session_status(
                        session,
                        protocol=protocol,
                        status=status,
                        camera_enabled=True,
                    )
                    stored_metadata = json.loads(session.metadata_path.read_text(encoding="utf-8"))
                    stored_manifest = json.loads(session.session_manifest_path.read_text(encoding="utf-8"))
                    self.assertEqual(metadata["session_status"], status)
                    self.assertEqual(manifest["status"], status)
                    self.assertEqual(stored_metadata["session_status"], stored_manifest["status"])
