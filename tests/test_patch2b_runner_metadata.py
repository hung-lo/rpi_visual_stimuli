from __future__ import annotations

from contextlib import ExitStack
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import unittest
from unittest.mock import patch

from rpi_visual_stimuli.core import baseline as baseline_core
from rpi_visual_stimuli.protocols.drifting_gratings import runner as drifting_runner
from rpi_visual_stimuli.protocols.retinotopy import runner as retinotopy_runner
from tests.helpers import load_repo_system_config


class _FakeScreen:
    def load_raw(self, _path):
        return object()


class _FakeScreenContext:
    def __enter__(self):
        return _FakeScreen()

    def __exit__(self, exc_type, exc_value, traceback):
        return False


class _FakeTiming:
    def to_event_fields(self):
        return {}


class _SilentStatusReporter:
    def update(self, *_args, **_kwargs):
        return True

    def finish(self):
        return None


class _FakeRpg:
    def convert_raw(self, *_args, **_kwargs):
        return None


def _baseline_result():
    return baseline_core.BaselineResult(
        requested_baseline_seconds=0.0,
        actual_camera_baseline_seconds=30.0,
        minimum_gray_seconds=1.0,
        actual_gray_seconds=30.0,
        override_used=False,
        end_reason="timer_elapsed",
        baseline_remaining_at_gate_entry=0.0,
        gray_remaining_at_gate_entry=0.0,
        waited_for_minimum_gray_after_override=False,
    )


class Patch2bRunnerMetadataTests(unittest.TestCase):
    def _cache_for(self, protocol: str, root: Path):
        common = {
            "cache_dir": root / "cache",
            "cache_hash": "cache-hash",
            "manifest_path": root / "cache" / "manifest.json",
        }
        if protocol == "retinotopy":
            return SimpleNamespace(
                **common,
                sweep_paths={},
                inter_sweep_gray_path=root / "cache" / "inter_sweep_gray.raw",
            )
        return SimpleNamespace(**common, stimulus_paths={}, gray_paths={})

    def _run_with_mocked_hardware(
        self,
        runner,
        protocol: str,
        *,
        camera_enabled: bool,
        cleanup_error=None,
        primary_error=None,
        use_main=False,
    ):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            base_config = load_repo_system_config()
            system_config = replace(
                base_config,
                output_root=root / "sessions",
                cache_root=root / "cache-root",
            )
            cache = self._cache_for(protocol, root)
            raw = SimpleNamespace(path=root / "placeholder.raw")
            args = SimpleNamespace(
                system_config=str(root / "system_config.json"),
                mouse_id="V1_001",
                session_notes="test",
                camera=camera_enabled,
                no_camera=not camera_enabled,
                preview_only=False,
                build_cache_only=False,
                dry_run=False,
                test=True,
                test_rpg_return=False,
            )
            preflight_result = runner.camera_core.CameraCommandResult(
                command=("camera", "preflight"),
                returncode=0,
                stdout="",
                stderr="",
            )
            cleanup_result = None
            if cleanup_error is not None:
                cleanup_result = runner.camera_core.CameraCleanupResult(
                    stop_result=None,
                    fetch_result=None,
                    convert_result=None,
                    cleanup_error=cleanup_error,
                    camera_data_secured=False,
                )
            monotonic_ns_values = iter(
                [11_000_000_000, 12_000_000_000, 40_000_000_000]
                if camera_enabled
                else [10_000_000_000, 13_000_000_000]
            )

            def monotonic_ns():
                try:
                    return next(monotonic_ns_values)
                except StopIteration:
                    return 50_000_000_000

            with ExitStack() as stack:
                stack.enter_context(patch.object(runner, "load_system_config", return_value=system_config))
                stack.enter_context(
                    patch.object(
                        runner,
                        "_resolve_camera_preflight",
                        return_value=(camera_enabled, preflight_result if camera_enabled else None, None),
                    )
                )
                stack.enter_context(patch.object(runner, "prompt_float", return_value=0.0))
                stack.enter_context(
                    patch.object(
                        runner,
                        "prompt_yes_no",
                        side_effect=[True, True] if cleanup_result is not None else ([True, False] if camera_enabled else [True]),
                    )
                )
                stack.enter_context(patch.object(runner, "import_rpg_or_raise", return_value=_FakeRpg()))
                stack.enter_context(patch.object(runner, "validate_storage_root", return_value={"is_mount_point": True}))
                stack.enter_context(patch.object(runner, "check_disk_space_before_build"))
                stack.enter_context(
                    patch.object(runner, "check_memory_before_loading", return_value=SimpleNamespace(to_dict=lambda: {}))
                )
                stack.enter_context(patch.object(runner, "ensure_cache", return_value=cache))
                stack.enter_context(patch.object(runner, "copy_manifest_to_session"))
                stack.enter_context(patch.object(runner, "collect_runtime_environment", return_value={}))
                stack.enter_context(patch.object(runner, "get_git_commit", return_value=None))
                stack.enter_context(patch.object(runner, "read_source_provenance", return_value={}))
                stack.enter_context(patch.object(runner, "get_baseline_gray_raw", return_value=raw))
                stack.enter_context(patch.object(runner, "get_timed_gray_raw", return_value=raw))
                stack.enter_context(patch.object(runner, "open_screen", return_value=_FakeScreenContext()))
                stack.enter_context(patch.object(runner, "display_raw_with_timing", return_value=_FakeTiming()))
                stack.enter_context(patch.object(runner, "load_raws", return_value={}))
                stack.enter_context(patch.object(runner, "setup_gpio", return_value=None))
                stack.enter_context(patch.object(runner, "append_csv_row"))
                stack.enter_context(patch.object(runner, "write_csv"))
                stack.enter_context(patch.object(runner, "_playback_trials", side_effect=primary_error))
                stack.enter_context(patch.object(runner, "StatusReporter", _SilentStatusReporter))
                stack.enter_context(patch.object(runner.baseline_core, "start_early_start_monitor", return_value=SimpleNamespace(override_event=threading.Event())))
                stack.enter_context(patch.object(runner.baseline_core, "stop_early_start_monitor"))
                stack.enter_context(patch.object(runner.baseline_core, "wait_for_prestimulus_gate", return_value=_baseline_result()))
                stack.enter_context(patch.object(runner.camera_core, "start_camera"))
                if cleanup_result is not None:
                    stack.enter_context(
                        patch.object(runner.camera_core, "stop_and_fetch_camera", return_value=cleanup_result)
                    )
                stack.enter_context(patch.object(runner.time, "monotonic", return_value=10.0))
                stack.enter_context(patch.object(runner.time, "monotonic_ns", side_effect=monotonic_ns))
                run_error = None
                try:
                    if use_main:
                        exit_code = runner.main(
                            [
                                "--test",
                                "--mouse-id",
                                "V1_001",
                                "--session-notes",
                                "test",
                                "--camera" if camera_enabled else "--no-camera",
                                "--system-config",
                                str(root / "system_config.json"),
                            ]
                        )
                    else:
                        exit_code = runner.run(args)
                except BaseException as exc:
                    exit_code = None
                    run_error = exc

            metadata_path = next(system_config.output_root.glob("**/*_metadata.json"))
            manifest_path = next(system_config.output_root.glob("**/session_manifest.json"))
            return (
                exit_code,
                run_error,
                json.loads(metadata_path.read_text(encoding="utf-8")),
                json.loads(manifest_path.read_text(encoding="utf-8")),
            )

    def test_camera_enabled_prestim_covers_the_complete_baseline_gate_for_both_protocols(self):
        for runner, protocol in (
            (retinotopy_runner, "retinotopy"),
            (drifting_runner, "drifting_gratings"),
        ):
            exit_code, run_error, metadata, _manifest = self._run_with_mocked_hardware(
                runner,
                protocol,
                camera_enabled=True,
            )
            timing = metadata["operational_timing"]
            self.assertEqual(exit_code, 0)
            self.assertIsNone(run_error)
            self.assertEqual(timing["prestim_start_monotonic_ns"], 10_000_000_000)
            self.assertEqual(timing["prestim_end_monotonic_ns"], 40_000_000_000)
            self.assertEqual(timing["prestim_elapsed_sec"], 30.0)

    def test_camera_disabled_prestim_remains_the_timed_initial_gray_for_both_protocols(self):
        for runner, protocol in (
            (retinotopy_runner, "retinotopy"),
            (drifting_runner, "drifting_gratings"),
        ):
            exit_code, run_error, metadata, _manifest = self._run_with_mocked_hardware(
                runner,
                protocol,
                camera_enabled=False,
            )
            timing = metadata["operational_timing"]
            self.assertEqual(exit_code, 0)
            self.assertIsNone(run_error)
            self.assertEqual(timing["prestim_start_monotonic_ns"], 10_000_000_000)
            self.assertEqual(timing["prestim_end_monotonic_ns"], 13_000_000_000)
            self.assertEqual(timing["prestim_elapsed_sec"], 3.0)

    def test_retinotopy_camera_cleanup_failure_is_nonzero_with_consistent_final_status(self):
        exit_code, run_error, metadata, manifest = self._run_with_mocked_hardware(
            retinotopy_runner,
            "retinotopy",
            camera_enabled=True,
            cleanup_error="camera conversion failed",
            use_main=True,
        )
        self.assertEqual(exit_code, 1)
        self.assertIsNone(run_error)
        self.assertEqual(metadata["session_status"], "protocol_complete_camera_cleanup_failed")
        self.assertEqual(metadata["session_status"], manifest["status"])

    def test_primary_runtime_error_remains_primary_when_camera_cleanup_also_fails(self):
        primary_error = ValueError("primary playback failure")
        exit_code, run_error, metadata, manifest = self._run_with_mocked_hardware(
            retinotopy_runner,
            "retinotopy",
            camera_enabled=True,
            cleanup_error="camera conversion failed",
            primary_error=primary_error,
        )
        self.assertIsNone(exit_code)
        self.assertIsInstance(run_error, ValueError)
        self.assertEqual(str(run_error), "primary playback failure")
        self.assertEqual(metadata["session_status"], "failed")
        self.assertEqual(metadata["session_status"], manifest["status"])
