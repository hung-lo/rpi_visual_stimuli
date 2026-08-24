from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import remote_camera_control as controller
from rpi_visual_stimuli.core import camera as camera_core


def _state(root: Path) -> dict[str, object]:
    session = root / "session-1"
    video = session / "video"
    return {
        "schema_version": controller.CAMERA_STATE_SCHEMA_VERSION,
        "controller_repository": controller.CONTROLLER_REPOSITORY,
        "protocol_name": "retinotopy",
        "mouse_id": "mouse-1",
        "session_id": "session-1",
        "camera_host": "pi@camera",
        "remote_video_root": "/remote/videos",
        "remote_session_dir": "/remote/videos/session-1",
        "remote_video_dir": "/remote/videos/session-1/video",
        "remote_base_path": "/remote/videos/session-1/video/session-1",
        "local_output_root": str(root),
        "local_session_dir": str(session),
        "local_video_dir": str(video),
        "state_file_path": str(root / ".rpi_visual_stimuli_camera_session.json"),
        "camera_stop_confirmed": True,
        "remote_raw_cleanup_completed": False,
        "remote_raw_retained": True,
        "converted_mp4_files": [],
    }


class CameraSafetyPatch1Tests(unittest.TestCase):
    def test_state_identity_errors_are_distinct(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state.json"
            with patch.object(controller, "STATE_FILE", path):
                path.write_text("{not-json", encoding="utf-8")
                with self.assertRaises(controller.CameraStateCorruptError):
                    controller.load_state()
                path.write_text(json.dumps({"schema_version": 999}), encoding="utf-8")
                with self.assertRaises(controller.CameraStateSchemaError):
                    controller.load_state()
                path.write_text(
                    json.dumps({
                        "schema_version": controller.CAMERA_STATE_SCHEMA_VERSION,
                        "controller_repository": "vstim_natural",
                    }),
                    encoding="utf-8",
                )
                with self.assertRaises(controller.CameraStateOwnershipError):
                    controller.load_state()

    def test_missing_state_is_the_only_reconstruction_case(self):
        args = SimpleNamespace(
            allow_legacy_state=False,
            mouse_id="mouse-1",
            session_id="session-1",
            camera_host="pi@camera",
            framerate=30,
            remote_camera_repo="/repo",
            remote_camera_start="/repo/start.py",
            remote_camera_stop="/repo/stop.sh",
            remote_video_root="/remote/videos",
            local_output_root="/tmp/output",
            protocol_name="unknown",
        )
        with patch.object(
            controller,
            "load_state",
            side_effect=controller.CameraStateNotFoundError("missing"),
        ):
            state = controller.load_or_reconstruct_state(args)
        self.assertEqual(state["state_source"], "manual_recovery")
        self.assertEqual(state["protocol_name"], "unknown")

    def test_foreign_state_blocks_fetch_before_ssh(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            state_path.write_text(
                json.dumps({
                    "schema_version": controller.CAMERA_STATE_SCHEMA_VERSION,
                    "controller_repository": "vstim_natural",
                }),
                encoding="utf-8",
            )
            args = SimpleNamespace(
                allow_legacy_state=False,
                camera_host=None,
                remote_video_root="/remote/videos",
                local_output_root=temp_dir,
                skip_conversion=False,
                keep_source_files=False,
            )
            with patch.object(controller, "STATE_FILE", state_path), patch.object(
                controller, "run_ssh"
            ) as ssh, patch.object(controller, "run_rsync") as rsync:
                with self.assertRaises(controller.CameraStateOwnershipError):
                    controller.fetch_camera(args)
            ssh.assert_not_called()
            rsync.assert_not_called()

    def test_rsync_is_resumable_and_non_destructive(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(controller, "run_cmd", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
                controller.run_rsync("pi@camera", "/remote/video", Path(temp_dir))
        command = run.call_args.args[0]
        self.assertIn("--partial", command)
        self.assertIn("--append-verify", command)
        self.assertNotIn("--remove-source-files", command)

    def test_remote_manifest_uses_long_timeout_and_exact_rows(self):
        response = SimpleNamespace(
            returncode=0,
            stdout="camera_manifest\t/remote/session/video/a.h264\ta.h264\t3\tabc123\n",
            stderr="",
        )
        with patch.object(controller, "run_ssh", return_value=response) as ssh:
            manifest = controller.fetch_remote_manifest("pi@camera", "/remote/session/video")
        self.assertEqual(manifest[0]["remote_path"], "/remote/session/video/a.h264")
        self.assertEqual(manifest[0]["size_bytes"], 3)
        self.assertEqual(manifest[0]["sha256"], "abc123")
        self.assertEqual(ssh.call_args.kwargs["command_timeout_sec"], controller.CAMERA_MANIFEST_TIMEOUT_SEC)

    def test_local_raw_verification_checks_size_and_hash(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            video = Path(temp_dir)
            raw = video / "a.h264"
            raw.write_bytes(b"abc")
            digest = hashlib.sha256(b"abc").hexdigest()
            manifest = [{
                "remote_path": "/remote/session/video/a.h264",
                "filename": "a.h264",
                "size_bytes": 3,
                "sha256": digest,
            }]
            result = controller.verify_local_raw_files(manifest, video)
            self.assertTrue(result["files_verified"])
            self.assertTrue(result["hash_verified"])
            raw.write_bytes(b"bad")
            result = controller.verify_local_raw_files(manifest, video)
            self.assertTrue(result["files_verified"])
            self.assertFalse(result["hash_verified"])
            raw.write_bytes(b"too-long")
            result = controller.verify_local_raw_files(manifest, video)
            self.assertFalse(result["files_verified"])
            self.assertFalse(result["hash_verified"])

    def test_fresh_cleanup_gate_never_deletes_for_corrupt_current_raw(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            state = _state(root)
            video = Path(state["local_video_dir"])
            video.mkdir(parents=True)
            (video / "a.h264").write_bytes(b"changed")
            state["remote_raw_manifest"] = [{
                "remote_path": "/remote/videos/session-1/video/a.h264",
                "filename": "a.h264",
                "size_bytes": 3,
                "sha256": hashlib.sha256(b"original").hexdigest(),
            }]
            state["camera_raw_files_verified"] = True
            state["camera_raw_hash_verified"] = True
            state["camera_mp4_verified"] = True
            with patch.object(controller, "run_ssh") as ssh:
                result = controller.fresh_cleanup_gate(state)
            self.assertFalse(result["secured"])
            self.assertFalse(state["camera_raw_files_verified"])
            self.assertFalse(state["camera_raw_hash_verified"])
            self.assertFalse(state["camera_mp4_verified"])
            ssh.assert_not_called()

    def test_fresh_cleanup_gate_deletes_only_manifest_paths_after_validation(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            state = _state(root)
            video = Path(state["local_video_dir"])
            video.mkdir(parents=True)
            raw = video / "a.h264"
            raw.write_bytes(b"abc")
            mp4 = video / "a.mp4"
            mp4.write_bytes(b"mp4")
            state["remote_raw_manifest"] = [{
                "remote_path": "/remote/videos/session-1/video/a.h264",
                "filename": "a.h264",
                "size_bytes": 3,
                "sha256": hashlib.sha256(b"abc").hexdigest(),
            }]
            state["converted_mp4_files"] = [str(mp4)]
            with patch.object(controller, "validate_mp4_with_ffprobe", return_value={"duration_sec": 1.0}) as probe, patch.object(
                controller,
                "run_ssh",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ) as ssh:
                result = controller.fresh_cleanup_gate(state)
            self.assertTrue(result["secured"])
            self.assertTrue(state["remote_raw_cleanup_completed"])
            probe.assert_called_once()
            deletion = ssh.call_args.args[1]
            self.assertIn("/remote/videos/session-1/video/a.h264", deletion)
            self.assertNotIn("find", deletion)
            self.assertNotIn("*", deletion)

    def test_start_growth_requires_process_output_and_growth(self):
        response = SimpleNamespace(
            returncode=0,
            stdout="camera_output_growth\t/remote/session/video/a.h264\t10\t11\n",
            stderr="",
        )
        with patch.object(controller, "run_ssh", return_value=response) as ssh:
            result = controller.verify_remote_output_growth("pi@camera", "/remote/session/video")
        self.assertTrue(result["exists"])
        self.assertTrue(result["growing"])
        self.assertGreaterEqual(ssh.call_args.kwargs["command_timeout_sec"], controller.SSH_COMMAND_TIMEOUT_SEC)

    def test_stop_requires_process_to_be_gone(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            state = _state(root)
            state["state_source"] = "namespaced"
            state["ownership_proven"] = True
            args = SimpleNamespace(
                allow_legacy_state=False,
                camera_host=None,
                remote_camera_stop="/repo/stop.sh",
                remote_camera_start="/repo/start.py",
                ignore_stop_errors=False,
                dry_run=False,
            )
            responses = iter([
                SimpleNamespace(returncode=0, stdout="", stderr=""),
                SimpleNamespace(returncode=0, stdout="123 python3 /repo/start.py\n", stderr=""),
            ])
            with patch.object(controller, "run_ssh", side_effect=lambda *a, **k: next(responses)), patch.object(
                controller, "append_event"), patch.object(controller, "save_state"), patch.object(
                controller, "write_video_manifest"
            ):
                with self.assertRaises(controller.CameraControlError):
                    controller.stop_camera(args, state)
            self.assertFalse(state["camera_stop_confirmed"])

    def test_preview_eof_stops_preview_and_reports_error(self):
        args = SimpleNamespace(camera_host="pi@camera", dry_run=False)
        with patch.object(
            controller,
            "run_ssh",
            side_effect=[subprocess.CompletedProcess([], 0, "", ""), subprocess.CompletedProcess([], 0, "", "")],
        ) as ssh, patch("builtins.input", side_effect=EOFError), patch.object(controller, "append_event"):
            with self.assertRaises(controller.CameraControlError):
                controller.preview_camera(args)
        self.assertEqual(ssh.call_count, 2)

    def test_ffprobe_requires_valid_video_metadata(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "a.mp4"
            path.write_bytes(b"mp4")
            valid = {
                "streams": [{
                    "codec_name": "h264",
                    "width": 1280,
                    "height": 720,
                    "avg_frame_rate": "30/1",
                    "r_frame_rate": "30/1",
                }],
                "format": {"duration": "1.5"},
            }
            with patch.object(controller.shutil, "which", return_value="/usr/bin/ffprobe"), patch.object(
                controller.subprocess,
                "run",
                return_value=SimpleNamespace(returncode=0, stdout=json.dumps(valid), stderr=""),
            ):
                result = controller.validate_mp4_with_ffprobe(path)
            self.assertEqual(result["width"], 1280)
            invalid = dict(valid)
            invalid["format"] = {"duration": "nan"}
            with patch.object(controller.shutil, "which", return_value="/usr/bin/ffprobe"), patch.object(
                controller.subprocess,
                "run",
                return_value=SimpleNamespace(returncode=0, stdout=json.dumps(invalid), stderr=""),
            ):
                with self.assertRaises(controller.CameraControlError):
                    controller.validate_mp4_with_ffprobe(path)

    def test_ffmpeg_timeout_removes_part_and_keeps_raw(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            video = Path(temp_dir)
            raw = video / "a.h264"
            raw.write_bytes(b"raw")
            with patch.object(controller.shutil, "which", side_effect=lambda name: "/usr/bin/" + name), patch.object(
                controller.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired("ffmpeg", 600),
            ):
                with self.assertRaises(controller.CameraControlError):
                    controller.convert_h264_to_mp4(video)
            self.assertTrue(raw.exists())
            self.assertFalse((video / "a.mp4.part").exists())

    def test_completed_fetch_is_local_only_and_revalidates(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            state = _state(root)
            state["state_source"] = "namespaced"
            state["ownership_proven"] = True
            state["remote_raw_cleanup_completed"] = True
            video = Path(state["local_video_dir"])
            video.mkdir(parents=True)
            raw = video / "a.h264"
            raw.write_bytes(b"abc")
            mp4 = video / "a.mp4"
            mp4.write_bytes(b"mp4")
            state["remote_raw_manifest"] = [{
                "remote_path": "/remote/videos/session-1/video/a.h264",
                "filename": "a.h264",
                "size_bytes": 3,
                "sha256": hashlib.sha256(b"abc").hexdigest(),
            }]
            state["converted_mp4_files"] = [str(mp4)]
            args = SimpleNamespace(
                allow_legacy_state=False,
                camera_host=None,
                dry_run=False,
                skip_conversion=False,
                keep_source_files=False,
            )
            with patch.object(controller, "load_state", return_value=state), patch.object(
                controller, "_fresh_mp4_verification", return_value={"verified": True, "results": {}}
            ), patch.object(controller, "append_event"), patch.object(
                controller, "_persist_state_and_manifest"
            ) as persist, patch.object(controller, "run_ssh") as ssh, patch.object(controller, "run_rsync") as rsync:
                result = controller.fetch_camera(args)
            self.assertEqual(result, 0)
            self.assertEqual(state["camera_fetch_status"], "already_secured")
            persist.assert_called_once()
            ssh.assert_not_called()
            rsync.assert_not_called()

    def test_core_parses_structured_controller_state(self):
        state = {"camera_data_secured": True, "camera_mp4_verified": True}
        result = camera_core._parse_camera_state("noise\nCAMERA_RESULT_JSON " + json.dumps(state))
        self.assertEqual(result, state)


if __name__ == "__main__":
    unittest.main()
