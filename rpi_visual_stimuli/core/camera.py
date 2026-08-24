from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import subprocess
import sys
import time
from typing import Optional, Union

from .config import CameraConfig


PROJECT_ROOT = Path(__file__).resolve().parents[2]
CAMERA_CONTROL_SCRIPT = PROJECT_ROOT / "remote_camera_control.py"


@dataclass(frozen=True)
class CameraCommandResult:
    command: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    state: Optional[dict[str, object]] = None

    @property
    def succeeded(self) -> bool:
        return self.returncode == 0


@dataclass(frozen=True)
class CameraCleanupResult:
    stop_result: Optional[CameraCommandResult]
    fetch_result: Optional[CameraCommandResult]
    convert_result: Optional[CameraCommandResult]
    settle_seconds: float = 0.0
    left_running: bool = False
    cleanup_error: Optional[str] = None
    latest_state: Optional[dict[str, object]] = None
    camera_stop_confirmed: Optional[bool] = None
    camera_fetch_status: Optional[str] = None
    camera_transfer_command_completed: Optional[bool] = None
    camera_fetch_completed: Optional[bool] = None
    camera_raw_files_verified: Optional[bool] = None
    camera_raw_hash_verified: Optional[bool] = None
    camera_raw_file_count: Optional[int] = None
    camera_conversion_completed: Optional[bool] = None
    camera_conversion_deferred: Optional[bool] = None
    camera_mp4_verified: Optional[bool] = None
    remote_raw_cleanup_attempted: Optional[bool] = None
    remote_raw_cleanup_completed: Optional[bool] = None
    remote_raw_retention_requested: Optional[bool] = None
    remote_raw_cleanup_status: Optional[str] = None
    remote_raw_cleanup_error: Optional[str] = None
    remote_raw_retained: Optional[bool] = None
    camera_data_secured: bool = False
    camera_stop_confirmed_monotonic_ns: Optional[int] = None


def manual_stop_fetch_command(repo_root: Optional[Union[str, Path]] = None) -> str:
    root = Path(repo_root) if repo_root is not None else PROJECT_ROOT
    return f"cd {root}\npython3 remote_camera_control.py stop-fetch"


def _base_arguments(camera_config: CameraConfig, local_output_root: Union[str, Path]) -> tuple[str, ...]:
    return (
        "--host",
        camera_config.host,
        "--remote-video-root",
        camera_config.remote_video_root,
        "--local-output-root",
        str(local_output_root),
    )


def _preflight_arguments(camera_config: CameraConfig, local_output_root: Union[str, Path]) -> tuple[str, ...]:
    return (
        *_base_arguments(camera_config, local_output_root),
        "--remote-repo",
        camera_config.remote_repo,
        "--remote-start",
        camera_config.remote_start,
        "--remote-stop",
        camera_config.remote_stop,
    )


def _start_arguments(
    camera_config: CameraConfig,
    local_output_root: Union[str, Path],
    protocol_name: Optional[str] = None,
) -> tuple[str, ...]:
    arguments = (
        *_preflight_arguments(camera_config, local_output_root),
        "--framerate",
        str(camera_config.framerate),
    )
    if protocol_name:
        arguments += ("--protocol-name", protocol_name)
    return arguments


def _stop_arguments(camera_config: CameraConfig, local_output_root: Union[str, Path]) -> tuple[str, ...]:
    return (
        *_base_arguments(camera_config, local_output_root),
        "--remote-stop",
        camera_config.remote_stop,
    )


def _fetch_arguments(camera_config: CameraConfig, local_output_root: Union[str, Path]) -> tuple[str, ...]:
    return _base_arguments(camera_config, local_output_root)


def _convert_arguments(
    camera_config: CameraConfig,
    local_output_root: Union[str, Path],
    keep_source_files: bool = False,
) -> tuple[str, ...]:
    arguments = (
        "--local-output-root",
        str(local_output_root),
        "--framerate",
        str(camera_config.framerate),
    )
    if keep_source_files:
        arguments += ("--keep-source-files",)
    return arguments


def _status_arguments(camera_config: CameraConfig) -> tuple[str, ...]:
    return (
        "--host",
        camera_config.host,
        "--remote-start",
        camera_config.remote_start,
    )


def _run_camera_command(*arguments: str, check: bool = True, dry_run: bool = False) -> CameraCommandResult:
    command = (sys.executable, str(CAMERA_CONTROL_SCRIPT), *arguments)
    if dry_run:
        return CameraCommandResult(command=command, returncode=0, stdout="", stderr="")
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    wrapped = CameraCommandResult(
        command=command,
        returncode=result.returncode,
        stdout=result.stdout,
        stderr=result.stderr,
        state=_parse_camera_state(result.stdout),
    )
    if check and result.returncode != 0:
        raise RuntimeError(
            f"camera command failed with exit code {result.returncode}: {' '.join(command)}\n"
            f"{result.stderr or result.stdout}"
        )
    return wrapped


def _parse_camera_state(stdout: str) -> Optional[dict[str, object]]:
    marker = "CAMERA_RESULT_JSON "
    for line in reversed(stdout.splitlines()):
        if line.startswith(marker):
            try:
                payload = json.loads(line[len(marker):])
            except (TypeError, ValueError):
                return None
            return payload if isinstance(payload, dict) else None
    return None


def preflight_camera(
    camera_config: CameraConfig,
    local_output_root: Union[str, Path],
    *,
    dry_run: bool = False,
) -> CameraCommandResult:
    return _run_camera_command(
        "preflight",
        *_preflight_arguments(camera_config, local_output_root),
        check=False,
        dry_run=dry_run,
    )


def start_camera(
    mouse_id: str,
    session_id: str,
    camera_config: CameraConfig,
    local_output_root: Union[str, Path],
    *,
    dry_run: bool = False,
    protocol_name: Optional[str] = None,
) -> CameraCommandResult:
    return _run_camera_command(
        "start",
        "--mouse-id",
        mouse_id,
        "--session-id",
        session_id,
        *_start_arguments(camera_config, local_output_root, protocol_name),
        dry_run=dry_run,
    )


def stop_camera(
    camera_config: CameraConfig,
    local_output_root: Union[str, Path],
    *,
    dry_run: bool = False,
    ignore_errors: bool = False,
) -> CameraCommandResult:
    arguments = [
        "stop",
        *_stop_arguments(camera_config, local_output_root),
    ]
    if ignore_errors:
        arguments.append("--ignore-stop-errors")
    return _run_camera_command(*arguments, check=not ignore_errors, dry_run=dry_run)


def stop_camera_recovery(
    camera_config: CameraConfig,
    local_output_root: Union[str, Path],
    *,
    dry_run: bool = False,
) -> CameraCommandResult:
    return _run_camera_command(
        "stop-recovery",
        "--remote-start", camera_config.remote_start,
        "--remote-stop", camera_config.remote_stop,
        *_base_arguments(camera_config, local_output_root),
        check=True,
        dry_run=dry_run,
    )


def fetch_camera(
    camera_config: CameraConfig,
    local_output_root: Union[str, Path],
    *,
    dry_run: bool = False,
    keep_source_files: bool = False,
    skip_conversion: bool = True,
    check: bool = True,
) -> CameraCommandResult:
    arguments = [
        "fetch",
        *_fetch_arguments(camera_config, local_output_root),
    ]
    if keep_source_files:
        arguments.append("--keep-source-files")
    if skip_conversion:
        arguments.append("--skip-conversion")
    return _run_camera_command(*arguments, check=check, dry_run=dry_run)


def convert_camera(
    camera_config: CameraConfig,
    local_output_root: Union[str, Path],
    *,
    dry_run: bool = False,
    check: bool = True,
    keep_source_files: bool = False,
) -> CameraCommandResult:
    return _run_camera_command(
        "convert",
        *_convert_arguments(camera_config, local_output_root, keep_source_files),
        check=check,
        dry_run=dry_run,
    )


def camera_status(
    camera_config: CameraConfig,
    *,
    dry_run: bool = False,
) -> CameraCommandResult:
    return _run_camera_command(
        "status",
        *_status_arguments(camera_config),
        check=False,
        dry_run=dry_run,
    )


def _cleanup_state(*results: Optional[CameraCommandResult]) -> Optional[dict[str, object]]:
    for result in reversed(results):
        if result is not None and result.state:
            return result.state
    return None


def _cleanup_integrity_fields(*results: Optional[CameraCommandResult]) -> dict[str, object]:
    state = _cleanup_state(*results)
    if not state:
        return {"latest_state": None}
    keys = (
        "camera_stop_confirmed",
        "camera_fetch_status",
        "camera_transfer_command_completed",
        "camera_fetch_completed",
        "camera_raw_files_verified",
        "camera_raw_hash_verified",
        "camera_raw_file_count",
        "camera_conversion_completed",
        "camera_conversion_deferred",
        "camera_mp4_verified",
        "remote_raw_cleanup_attempted",
        "remote_raw_cleanup_completed",
        "remote_raw_retention_requested",
        "remote_raw_cleanup_status",
        "remote_raw_cleanup_error",
        "remote_raw_retained",
        "camera_data_secured",
    )
    fields = {"latest_state": state}
    fields.update({key: state.get(key) for key in keys})
    return fields


def _archive_error(convert_result: Optional[CameraCommandResult], *results: Optional[CameraCommandResult]) -> Optional[str]:
    if convert_result is None or not convert_result.succeeded:
        return None
    state = _cleanup_state(*results)
    if state and state.get("camera_data_secured") is not True:
        return str(state.get("remote_raw_cleanup_error") or "camera data integrity is not fully secured")
    return None


def stop_and_fetch_camera(
    camera_config: CameraConfig,
    local_output_root: Union[str, Path],
    *,
    settle_seconds: float = 2.0,
    dry_run: bool = False,
    keep_source_files: bool = False,
    status_callback=None,
) -> CameraCleanupResult:
    stop_result = None
    fetch_result = None
    convert_result = None
    stop_result = stop_camera(
        camera_config,
        local_output_root,
        dry_run=dry_run,
        ignore_errors=True,
    )
    if not stop_result.succeeded:
        return CameraCleanupResult(
            stop_result=stop_result,
            fetch_result=None,
            convert_result=None,
            settle_seconds=0.0,
            cleanup_error=stop_result.stderr or stop_result.stdout or "camera stop failed",
            **_cleanup_integrity_fields(stop_result),
        )
    stop_confirmed_monotonic_ns = time.monotonic_ns() if not dry_run else None
    if status_callback is not None:
        status_callback("camera_stop_confirmed")
    if not dry_run and settle_seconds > 0:
        time.sleep(settle_seconds)
    try:
        if status_callback is not None:
            status_callback("raw_transfer_started")
        fetch_result = fetch_camera(
            camera_config,
            local_output_root,
            dry_run=dry_run,
            keep_source_files=keep_source_files,
            skip_conversion=True,
            check=False,
        )
        if not fetch_result.succeeded:
            return CameraCleanupResult(
                stop_result=stop_result,
                fetch_result=fetch_result,
                convert_result=None,
                settle_seconds=float(settle_seconds),
                cleanup_error=fetch_result.stderr or fetch_result.stdout or "camera fetch failed",
                camera_stop_confirmed_monotonic_ns=stop_confirmed_monotonic_ns,
                **_cleanup_integrity_fields(stop_result, fetch_result),
            )
        if status_callback is not None:
            status_callback("conversion_started")
        convert_result = convert_camera(
            camera_config,
            local_output_root,
            dry_run=dry_run,
            check=False,
            keep_source_files=keep_source_files,
        )
        return CameraCleanupResult(
            stop_result=stop_result,
            fetch_result=fetch_result,
            convert_result=convert_result,
            settle_seconds=float(settle_seconds),
            cleanup_error=(
                convert_result.stderr or convert_result.stdout or "camera conversion failed"
                if not convert_result.succeeded
                else _archive_error(convert_result, stop_result, fetch_result, convert_result)
            ),
            camera_stop_confirmed_monotonic_ns=stop_confirmed_monotonic_ns,
            **_cleanup_integrity_fields(stop_result, fetch_result, convert_result),
        )
    except Exception as exc:
        return CameraCleanupResult(
            stop_result=stop_result,
            fetch_result=fetch_result,
            convert_result=convert_result,
            settle_seconds=float(settle_seconds),
            cleanup_error=f"{type(exc).__name__}: {exc}",
            camera_stop_confirmed_monotonic_ns=stop_confirmed_monotonic_ns,
            **_cleanup_integrity_fields(stop_result, fetch_result, convert_result),
        )
