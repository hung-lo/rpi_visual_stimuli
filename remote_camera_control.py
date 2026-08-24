#!/usr/bin/env python3
"""
Standalone second-Pi camera controller for rpi_visual_stimuli.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


DEFAULT_CAMERA_HOST = "pi@192.168.1.152"

REMOTE_CAMERA_REPO = "/home/pi/RPi4_behavior_boxes"
REMOTE_CAMERA_START = "/home/pi/RPi4_behavior_boxes/video_acquisition/start_acquisition.py"
REMOTE_CAMERA_STOP = "/home/pi/RPi4_behavior_boxes/video_acquisition/stop_acquisition.sh"
REMOTE_CAMERA_PREVIEW_LOG = "/home/pi/stim_logs/camera_preview.log"
REMOTE_CAMERA_PREVIEW_PID_FILE = "/tmp/remote_camera_preview.pid"

REMOTE_VIDEO_ROOT = "/home/pi/stim_logs"
LOCAL_VIDEO_ROOT = Path("/mnt/hd")
SESSION_NAME_SUFFIX = "rpi_visual_stimuli"
CAMERA_FRAMERATE = 30
DEFAULT_VERIFY_WAIT_SEC = 1.5
SSH_CONNECT_TIMEOUT_SEC = 5
SSH_COMMAND_TIMEOUT_SEC = 15.0
RSYNC_IO_TIMEOUT_SEC = 60
RSYNC_COMMAND_TIMEOUT_SEC = 3600.0
CAMERA_MANIFEST_TIMEOUT_SEC = 300.0
CAMERA_FFMPEG_TIMEOUT_SEC = 600.0
CAMERA_START_GROWTH_WAIT_SEC = 1.0
CAMERA_STATE_SCHEMA_VERSION = 1
CONTROLLER_REPOSITORY = "rpi_visual_stimuli"
UNKNOWN_PROTOCOL_NAME = "unknown"

PROJECT_ROOT = Path(__file__).resolve().parent
STATE_FILE = LOCAL_VIDEO_ROOT / ".rpi_visual_stimuli_camera_session.json"
LEGACY_STATE_FILE = LOCAL_VIDEO_ROOT / ".last_remote_camera_session.json"


class CameraControlError(RuntimeError):
    exit_code = 1


class PreflightError(CameraControlError):
    exit_code = 2


class ExistingAcquisitionError(CameraControlError):
    exit_code = 3


class CameraStateError(CameraControlError):
    """Base class for errors that make saved camera state unsafe to use."""


class CameraStateNotFoundError(CameraStateError):
    """No repository-owned state exists; explicit recovery may be possible."""


class CameraStateOwnershipError(CameraStateError):
    """The saved state belongs to another controller or session owner."""


class CameraStateSchemaError(CameraStateError):
    """The saved state uses an unsupported schema."""


class CameraStateCorruptError(CameraStateError):
    """The saved state is not valid JSON or does not contain an object."""


def utc_iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def utc_label() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def sanitize_id(text: str) -> str:
    keep: list[str] = []
    for char in str(text).strip():
        if char.isalnum() or char in {"-", "_"}:
            keep.append(char)
        else:
            keep.append("_")
    return "".join(keep)


def make_session_name(mouse_id: str, session_stamp: str) -> str:
    return f"{mouse_id}_{session_stamp}_{SESSION_NAME_SUFFIX}"


def run_cmd(
    cmd: list[str],
    *,
    check: bool = True,
    dry_run: bool = False,
    quiet: bool = False,
    timeout_sec: Optional[float] = None,
) -> subprocess.CompletedProcess[str]:
    if not quiet:
        print("+ " + " ".join(shlex.quote(part) for part in cmd))
    if dry_run:
        return subprocess.CompletedProcess(cmd, 0, "", "")
    try:
        result = subprocess.run(
            cmd,
            check=False,
            text=True,
            capture_output=True,
            timeout=timeout_sec,
        )
    except subprocess.TimeoutExpired as exc:
        raise CameraControlError(
            f"command timed out after {timeout_sec} seconds: {' '.join(cmd)}"
        ) from exc
    if check and result.returncode != 0:
        if result.stdout and not quiet:
            print(result.stdout, end="")
        if result.stderr:
            print(result.stderr, end="", file=sys.stderr)
        raise CameraControlError(
            f"command failed with exit code {result.returncode}: {' '.join(cmd)}"
        )
    if result.stdout and not quiet:
        print(result.stdout, end="")
    if result.stderr and not quiet:
        print(result.stderr, end="", file=sys.stderr)
    return result


def run_ssh(
    camera_host: str,
    remote_cmd: str,
    *,
    check: bool = True,
    dry_run: bool = False,
    batch_mode: bool = True,
    connect_timeout: Optional[int] = SSH_CONNECT_TIMEOUT_SEC,
    command_timeout_sec: Optional[float] = SSH_COMMAND_TIMEOUT_SEC,
    quiet: bool = False,
) -> subprocess.CompletedProcess[str]:
    cmd = ["ssh"]
    if batch_mode:
        cmd.extend(["-o", "BatchMode=yes"])
    if connect_timeout is not None:
        cmd.extend(["-o", f"ConnectTimeout={int(connect_timeout)}"])
    cmd.extend([camera_host, remote_cmd])
    return run_cmd(
        cmd,
        check=check,
        dry_run=dry_run,
        quiet=quiet,
        timeout_sec=command_timeout_sec,
    )


def run_rsync(
    camera_host: str,
    remote_dir: str,
    local_dir: Path,
    *,
    remove_source_files: bool = True,
    dry_run: bool = False,
) -> subprocess.CompletedProcess[str]:
    local_dir.mkdir(parents=True, exist_ok=True)
    # Keep the remote source intact.  Cleanup is authorized separately only
    # after the exact manifest has been verified locally.
    cmd = [
        "rsync",
        "-av",
        "--progress",
        "--partial",
        "--append-verify",
        f"--timeout={RSYNC_IO_TIMEOUT_SEC}",
    ]
    cmd.extend([f"{camera_host}:{remote_dir.rstrip('/')}/", str(local_dir) + "/"])
    cmd[1:1] = ["-e", f"ssh -o BatchMode=yes -o ConnectTimeout={SSH_CONNECT_TIMEOUT_SEC}"]
    return run_cmd(cmd, check=True, dry_run=dry_run, timeout_sec=RSYNC_COMMAND_TIMEOUT_SEC)


def _parse_frame_rate(value: Any) -> Optional[float]:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text in {"N/A", "0/0"}:
        return None
    try:
        if "/" in text:
            numerator, denominator = text.split("/", 1)
            result = float(numerator) / float(denominator)
        else:
            result = float(text)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return result if math.isfinite(result) and result > 0 else None


def validate_mp4_with_ffprobe(path: Path, *, dry_run: bool = False) -> Dict[str, Any]:
    """Return strict media metadata or raise without treating a file as valid."""
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        raise PreflightError("ffprobe not found in PATH; MP4 validation is required")
    if dry_run:
        return {
            "codec_name": "dry-run",
            "width": 1,
            "height": 1,
            "duration_sec": 1.0,
            "avg_frame_rate": "1/1",
            "r_frame_rate": "1/1",
            "size_bytes": path.stat().st_size if path.exists() else 0,
        }
    if not path.exists():
        raise CameraControlError(f"Expected MP4 does not exist: {path}")
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-show_entries",
        "stream=codec_name,width,height,avg_frame_rate,r_frame_rate:format=duration,size",
        "-select_streams",
        "v:0",
        "-of",
        "json",
        str(path),
    ]
    try:
        result = subprocess.run(
            cmd,
            check=False,
            text=True,
            capture_output=True,
            timeout=CAMERA_FFMPEG_TIMEOUT_SEC,
        )
    except subprocess.TimeoutExpired as exc:
        raise CameraControlError(f"ffprobe timed out for {path.name}") from exc
    if result.returncode != 0:
        raise CameraControlError(f"ffprobe failed for {path.name}: {result.stderr.strip()}")
    try:
        payload = json.loads(result.stdout)
    except (TypeError, ValueError) as exc:
        raise CameraControlError(f"ffprobe returned invalid JSON for {path.name}") from exc
    streams = payload.get("streams")
    if not isinstance(streams, list) or not streams:
        raise CameraControlError(f"ffprobe found no video stream in {path.name}")
    stream = streams[0]
    if not isinstance(stream, dict):
        raise CameraControlError(f"ffprobe returned an invalid video stream for {path.name}")
    codec_name = stream.get("codec_name")
    try:
        width = int(stream.get("width"))
        height = int(stream.get("height"))
    except (TypeError, ValueError) as exc:
        raise CameraControlError(f"ffprobe returned invalid dimensions for {path.name}") from exc
    if not codec_name or width <= 0 or height <= 0:
        raise CameraControlError(f"ffprobe returned invalid codec or dimensions for {path.name}")
    format_data = payload.get("format")
    if not isinstance(format_data, dict):
        format_data = {}
    try:
        duration = float(format_data.get("duration"))
    except (TypeError, ValueError):
        duration = float("nan")
    if not math.isfinite(duration) or duration <= 0:
        raise CameraControlError(f"ffprobe returned invalid duration for {path.name}")
    avg_frame_rate = stream.get("avg_frame_rate")
    r_frame_rate = stream.get("r_frame_rate")
    frame_rate = _parse_frame_rate(avg_frame_rate) or _parse_frame_rate(r_frame_rate)
    if frame_rate is None:
        raise CameraControlError(f"ffprobe returned invalid frame rate for {path.name}")
    return {
        "codec_name": str(codec_name),
        "width": width,
        "height": height,
        "duration_sec": duration,
        "avg_frame_rate": avg_frame_rate,
        "r_frame_rate": r_frame_rate,
        "size_bytes": path.stat().st_size,
    }


def _invalid_mp4_backup(path: Path) -> Path:
    candidate = path.with_name(path.name + ".invalid.mp4")
    index = 1
    while candidate.exists():
        candidate = path.with_name(path.name + f".invalid.{index}.mp4")
        index += 1
    return candidate


def _convert_and_validate_files(
    local_video_dir: Path,
    *,
    framerate: int = CAMERA_FRAMERATE,
    dry_run: bool = False,
) -> Dict[str, Any]:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise PreflightError("ffmpeg not found in PATH")
    h264_files = sorted(local_video_dir.glob("*.h264"))
    if not h264_files:
        raise CameraControlError("No .h264 files found for mp4 conversion")
    converted_files = []
    ffprobe_results = {}
    for input_path in h264_files:
        output_path = input_path.with_suffix(".mp4")
        if output_path.exists():
            try:
                probe = validate_mp4_with_ffprobe(output_path, dry_run=dry_run)
            except PreflightError:
                raise
            except CameraControlError:
                backup = _invalid_mp4_backup(output_path)
                output_path.replace(backup)
                print(f"Invalid existing MP4 preserved as: {backup}")
            else:
                print(f"MP4 already valid, reusing: {output_path}")
                converted_files.append(str(output_path))
                ffprobe_results[str(output_path)] = probe
                continue
        part_path = output_path.with_name(output_path.name + ".part")
        if part_path.exists() and not dry_run:
            part_path.unlink()
        cmd = [
            ffmpeg,
            "-y",
            "-framerate",
            str(framerate),
            "-i",
            str(input_path),
            "-c:v",
            "copy",
            "-movflags",
            "+faststart",
            str(part_path),
        ]
        print("+ " + " ".join(shlex.quote(part) for part in cmd))
        if dry_run:
            probe = validate_mp4_with_ffprobe(part_path, dry_run=True)
            converted_files.append(str(output_path))
            ffprobe_results[str(output_path)] = probe
            continue
        try:
            result = subprocess.run(
                cmd,
                check=False,
                text=True,
                capture_output=True,
                timeout=CAMERA_FFMPEG_TIMEOUT_SEC,
            )
        except subprocess.TimeoutExpired as exc:
            if part_path.exists():
                part_path.unlink()
            raise CameraControlError(f"ffmpeg conversion timed out for {input_path.name}") from exc
        if result.returncode != 0:
            if result.stdout:
                print(result.stdout, end="")
            if result.stderr:
                print(result.stderr, end="", file=sys.stderr)
            if part_path.exists():
                part_path.unlink()
            raise CameraControlError(f"ffmpeg conversion failed for {input_path.name}")
        try:
            probe = validate_mp4_with_ffprobe(part_path)
        except Exception:
            if part_path.exists():
                part_path.unlink()
            raise
        os.replace(part_path, output_path)
        # Probe the final path after the atomic rename, not just the part file.
        try:
            probe = validate_mp4_with_ffprobe(output_path)
        except Exception:
            if output_path.exists():
                output_path.unlink()
            raise
        converted_files.append(str(output_path))
        ffprobe_results[str(output_path)] = probe
        print(f"Converted {input_path.name} -> {output_path.name}")
    return {"converted_mp4_files": converted_files, "ffprobe_results": ffprobe_results}


def convert_h264_to_mp4(
    local_video_dir: Path,
    *,
    framerate: int = CAMERA_FRAMERATE,
    dry_run: bool = False,
) -> bool:
    _convert_and_validate_files(local_video_dir, framerate=framerate, dry_run=dry_run)
    return True


def append_event(local_video_dir: Path, event: str, details: Optional[dict[str, object]] = None) -> None:
    local_video_dir.mkdir(parents=True, exist_ok=True)
    path = local_video_dir / "camera_control_events.csv"
    exists = path.exists()
    fieldnames = ["unix_time_utc_sec", "iso_time_utc", "event", "details_json"]
    row = {
        "unix_time_utc_sec": f"{time.time():.6f}",
        "iso_time_utc": utc_iso_now(),
        "event": event,
        "details_json": json.dumps(details or {}, sort_keys=True),
    }
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        if not exists:
            writer.writeheader()
        writer.writerow(row)


def save_state(state: dict[str, object]) -> None:
    state_path = Path(state["state_file_path"])
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(state, indent=2, sort_keys=True) + "\n").encode("utf-8")
    temp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=state_path.parent,
                                         prefix=f".{state_path.name}.", suffix=".tmp", delete=False) as handle:
            temp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, state_path)
        try:
            directory_fd = os.open(str(state_path.parent), os.O_DIRECTORY)
        except (AttributeError, OSError):
            directory_fd = None
        if directory_fd is not None:
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink()
    print(f"Saved state: {state_path}")


def _validate_owned_state(state: Any, state_path: Path) -> Dict[str, object]:
    if not isinstance(state, dict):
        raise CameraStateCorruptError(f"Camera state at {state_path} must contain a JSON object")
    schema = state.get("schema_version")
    if schema != CAMERA_STATE_SCHEMA_VERSION:
        raise CameraStateSchemaError(
            f"Camera state at {state_path} has unsupported schema {schema!r}; "
            f"expected {CAMERA_STATE_SCHEMA_VERSION}. The file was retained."
        )
    if state.get("controller_repository") != CONTROLLER_REPOSITORY:
        raise CameraStateOwnershipError(
            f"Camera state at {state_path} is not owned by {CONTROLLER_REPOSITORY}; "
            "destructive camera recovery is refused."
        )
    required = (
        "protocol_name",
        "mouse_id",
        "session_id",
        "camera_host",
        "remote_video_root",
        "remote_session_dir",
        "remote_video_dir",
        "remote_base_path",
        "local_session_dir",
        "local_video_dir",
        "local_output_root",
    )
    missing = [key for key in required if not state.get(key)]
    if missing:
        raise CameraStateCorruptError(
            f"Camera state at {state_path} is missing required fields: {', '.join(missing)}"
        )
    session_id = str(state["session_id"])
    if Path(session_id).name != session_id or session_id in {"", ".", ".."}:
        raise CameraStateCorruptError(f"Camera state at {state_path} has an unsafe session ID")
    expected_remote_session = f"{str(state['remote_video_root']).rstrip('/')}/{session_id}"
    expected_remote_video = f"{expected_remote_session}/video"
    expected_remote_base = f"{expected_remote_video}/{session_id}"
    expected_local_session = str((Path(str(state["local_output_root"])) / session_id).resolve())
    expected_local_video = str(Path(expected_local_session) / "video")
    if (
        state["remote_session_dir"] != expected_remote_session
        or state["remote_video_dir"] != expected_remote_video
        or state["remote_base_path"] != expected_remote_base
        or str(Path(str(state["local_session_dir"])).resolve()) != expected_local_session
        or str(Path(str(state["local_video_dir"])).resolve()) != expected_local_video
    ):
        raise CameraStateCorruptError(
            f"Camera state at {state_path} contains inconsistent session paths; "
            "destructive recovery is refused."
        )
    state["state_file_path"] = str(state_path)
    state["state_source"] = "namespaced"
    state["ownership_proven"] = True
    return state


def load_state(*, allow_legacy_state: bool = False) -> dict[str, object]:
    if STATE_FILE.exists():
        try:
            state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CameraStateCorruptError(
                f"Camera state at {STATE_FILE} is unreadable or corrupt ({exc}). "
                "The file was retained; use explicit stop-recovery to stop a running acquisition."
            ) from exc
        return _validate_owned_state(state, STATE_FILE)
    if allow_legacy_state and LEGACY_STATE_FILE.exists():
        try:
            state = json.loads(LEGACY_STATE_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CameraStateCorruptError(
                f"Legacy camera state at {LEGACY_STATE_FILE} is unreadable or corrupt; "
                "it was retained and cannot authorize recovery."
            ) from exc
        if not isinstance(state, dict):
            raise CameraStateCorruptError(f"Legacy camera state at {LEGACY_STATE_FILE} is not a JSON object")
        if state.get("mouse_id") and state.get("session_id"):
            session_id = state["session_id"]
            local_session_dir = (LOCAL_VIDEO_ROOT / session_id).resolve()
            state["local_session_dir"] = str(local_session_dir)
            state["local_video_dir"] = str(local_session_dir / "video")
        state.setdefault("state_file_path", str(LEGACY_STATE_FILE))
        state["state_source"] = "legacy"
        state["ownership_proven"] = False
        return state
    raise CameraStateNotFoundError(
        f"No saved camera session state found at {STATE_FILE}. "
        f"Legacy state at {LEGACY_STATE_FILE} is ignored unless --allow-legacy-state is passed."
    )


def require_owned_state(state: Dict[str, object]) -> Dict[str, object]:
    if state.get("state_source") not in {"namespaced", "manual_recovery"} or state.get("ownership_proven") is not True:
        raise CameraStateOwnershipError(
            "The available camera state is legacy or otherwise unowned. "
            "It may be inspected, but it cannot authorize camera transfer or remote cleanup. "
            "Use stop-recovery for an explicitly identified running process."
        )
    return state


def load_or_reconstruct_state(args) -> Dict[str, object]:
    try:
        state = load_state(allow_legacy_state=getattr(args, "allow_legacy_state", False))
    except CameraStateNotFoundError:
        state = build_state_from_args(args)
        state["state_source"] = "manual_recovery"
        state["ownership_proven"] = True
    return state


def resolve_camera_host(args, state: Optional[dict[str, object]] = None) -> str:
    if getattr(args, "camera_host", None):
        return args.camera_host
    if state and state.get("camera_host"):
        return str(state["camera_host"])
    return DEFAULT_CAMERA_HOST


def resolve_local_output_root(args, state: Optional[dict[str, object]] = None) -> Path:
    if getattr(args, "local_output_root", None):
        return Path(args.local_output_root)
    if state and state.get("local_output_root"):
        return Path(str(state["local_output_root"]))
    return LOCAL_VIDEO_ROOT


def resolve_remote_video_root(args, state: Optional[dict[str, object]] = None) -> str:
    if getattr(args, "remote_video_root", None):
        return args.remote_video_root
    if state and state.get("remote_video_root"):
        return str(state["remote_video_root"])
    return REMOTE_VIDEO_ROOT


def resolve_remote_start(args, state: Optional[dict[str, object]] = None) -> str:
    if getattr(args, "remote_camera_start", None):
        return args.remote_camera_start
    if state and state.get("remote_camera_start"):
        return str(state["remote_camera_start"])
    return REMOTE_CAMERA_START


def resolve_remote_stop(args, state: Optional[dict[str, object]] = None) -> str:
    if getattr(args, "remote_camera_stop", None):
        return args.remote_camera_stop
    if state and state.get("remote_camera_stop"):
        return str(state["remote_camera_stop"])
    return REMOTE_CAMERA_STOP


def resolve_remote_repo(args, state: Optional[dict[str, object]] = None) -> str:
    if getattr(args, "remote_camera_repo", None):
        return args.remote_camera_repo
    if state and state.get("remote_camera_repo"):
        return str(state["remote_camera_repo"])
    return REMOTE_CAMERA_REPO


def acquisition_pattern(remote_start_path: str) -> str:
    return f"[{Path(remote_start_path).name[0]}]{Path(remote_start_path).name[1:]}"


def make_session_paths(args) -> dict[str, str]:
    mouse_id = sanitize_id(args.mouse_id)
    if not mouse_id:
        raise CameraControlError("mouse ID cannot be empty")
    session_id = sanitize_id(args.session_id) if args.session_id else make_session_name(mouse_id, utc_label())
    local_output_root = resolve_local_output_root(args)
    remote_video_root = resolve_remote_video_root(args)
    local_session_dir = (local_output_root / session_id).resolve()
    local_video_dir = local_session_dir / "video"
    remote_session_dir = f"{remote_video_root.rstrip('/')}/{session_id}"
    remote_video_dir = f"{remote_session_dir}/video"
    remote_base_path = f"{remote_video_dir}/{session_id}"
    return {
        "mouse_id": mouse_id,
        "session_id": session_id,
        "local_output_root": str(local_output_root),
        "local_session_dir": str(local_session_dir),
        "local_video_dir": str(local_video_dir),
        "remote_video_root": remote_video_root,
        "remote_session_dir": remote_session_dir,
        "remote_video_dir": remote_video_dir,
        "remote_base_path": remote_base_path,
        "state_file_path": str(STATE_FILE),
    }


def build_state_from_args(args) -> dict[str, object]:
    if not getattr(args, "mouse_id", None):
        raise CameraControlError("Pass --mouse-id when no saved state exists.")
    if not getattr(args, "session_id", None):
        raise CameraControlError("Pass --session-id when no saved state exists.")
    return {
        "schema_version": CAMERA_STATE_SCHEMA_VERSION,
        "controller_repository": CONTROLLER_REPOSITORY,
        "protocol_name": getattr(args, "protocol_name", None) or UNKNOWN_PROTOCOL_NAME,
        "created_utc": utc_iso_now(),
        "camera_start_requested_utc": None,
        "camera_start_confirmed_utc": None,
        "camera_stop_confirmed_utc": None,
        "camera_start_process_verified": False,
        "camera_start_output_exists": False,
        "camera_start_output_growing": False,
        "camera_start_verified": False,
        "camera_pid": None,
        "camera_acquisition_identity": None,
        "camera_stop_confirmed": False,
        "remote_raw_retention_requested": False,
        "remote_raw_cleanup_status": None,
        "camera_host": resolve_camera_host(args),
        "framerate": getattr(args, "framerate", CAMERA_FRAMERATE),
        "remote_camera_repo": resolve_remote_repo(args),
        "remote_camera_start": resolve_remote_start(args),
        "remote_camera_stop": resolve_remote_stop(args),
        **make_session_paths(args),
    }


def _command_available(name: str) -> dict[str, object]:
    path = shutil.which(name)
    return {"name": name, "ok": path is not None, "path": path}


def _check_local_writable(path: Path) -> bool:
    path.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path, delete=True):
        pass
    return True


def _check_state_file_parent_writable() -> bool:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=STATE_FILE.parent, delete=True):
        pass
    return True


def _query_remote_acquisition(
    camera_host: str,
    remote_start_path: str,
    *,
    dry_run: bool = False,
    batch_mode: bool = False,
    connect_timeout: Optional[int] = None,
    command_timeout_sec: Optional[float] = SSH_COMMAND_TIMEOUT_SEC,
) -> dict[str, object]:
    pattern = acquisition_pattern(remote_start_path)
    result = run_ssh(
        camera_host,
        f"pgrep -af {shlex.quote(pattern)} || true",
        check=False,
        dry_run=dry_run,
        batch_mode=batch_mode,
        connect_timeout=connect_timeout,
        command_timeout_sec=command_timeout_sec,
        quiet=True,
    )
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    return {"running": bool(lines), "lines": lines}


def _remote_output_growth_command(remote_video_dir: str, growth_wait_sec: float) -> str:
    quoted_dir = shlex.quote(remote_video_dir)
    return (
        "set -eu; "
        f"output=$(find {quoted_dir} -maxdepth 1 -type f -name '*.h264' -print | sort | head -n 1); "
        "test -n \"$output\"; "
        "before=$(wc -c < \"$output\" | tr -d '[:space:]'); "
        f"sleep {float(growth_wait_sec):.3f}; "
        "after=$(wc -c < \"$output\" | tr -d '[:space:]'); "
        "printf 'camera_output_growth\\t%s\\t%s\\t%s\\n' \"$output\" \"$before\" \"$after\""
    )


def verify_remote_output_growth(
    camera_host: str,
    remote_video_dir: str,
    *,
    growth_wait_sec: float = CAMERA_START_GROWTH_WAIT_SEC,
    dry_run: bool = False,
) -> Dict[str, object]:
    result = run_ssh(
        camera_host,
        _remote_output_growth_command(remote_video_dir, growth_wait_sec),
        check=False,
        dry_run=dry_run,
        batch_mode=True,
        connect_timeout=SSH_CONNECT_TIMEOUT_SEC,
        command_timeout_sec=max(SSH_COMMAND_TIMEOUT_SEC, growth_wait_sec + 5.0),
        quiet=True,
    )
    if dry_run:
        return {
            "exists": True,
            "growing": True,
            "remote_path": f"{remote_video_dir.rstrip('/')}/dry-run.h264",
            "size_before": 1,
            "size_after": 2,
        }
    if result.returncode != 0:
        return {"exists": False, "growing": False, "error": result.stderr.strip() or "no H264 output found"}
    fields = result.stdout.strip().split("\t")
    if len(fields) != 4 or fields[0] != "camera_output_growth":
        return {"exists": False, "growing": False, "error": "remote output growth response was invalid"}
    try:
        before = int(fields[2])
        after = int(fields[3])
    except ValueError:
        return {"exists": True, "growing": False, "error": "remote output sizes were invalid"}
    return {
        "exists": True,
        "growing": after > before,
        "remote_path": fields[1],
        "size_before": before,
        "size_after": after,
    }


def _remote_manifest_command(remote_video_dir: str) -> str:
    quoted_dir = shlex.quote(remote_video_dir)
    return (
        "set -eu; "
        f"find {quoted_dir} -maxdepth 1 -type f -name '*.h264' -print | sort | "
        "while IFS= read -r path; do "
        "[ -n \"$path\" ] || continue; "
        "size=$(wc -c < \"$path\" | tr -d '[:space:]'); "
        "sha=$(sha256sum \"$path\" | awk '{print $1}'); "
        "name=$(basename \"$path\"); "
        "printf 'camera_manifest\\t%s\\t%s\\t%s\\t%s\\n' \"$path\" \"$name\" \"$size\" \"$sha\"; "
        "done"
    )


def fetch_remote_manifest(camera_host: str, remote_video_dir: str, *, dry_run: bool = False) -> List[Dict[str, object]]:
    result = run_ssh(
        camera_host,
        _remote_manifest_command(remote_video_dir),
        check=False,
        dry_run=dry_run,
        batch_mode=True,
        connect_timeout=SSH_CONNECT_TIMEOUT_SEC,
        command_timeout_sec=CAMERA_MANIFEST_TIMEOUT_SEC,
        quiet=True,
    )
    if dry_run:
        return []
    if result.returncode != 0:
        raise CameraControlError(
            f"Remote H264 manifest failed for {remote_video_dir}: {result.stderr.strip()}"
        )
    manifest = []
    prefix = remote_video_dir.rstrip("/") + "/"
    for line in result.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) != 5 or fields[0] != "camera_manifest":
            raise CameraControlError("Remote H264 manifest contained an invalid row")
        remote_path, filename, size_text, sha256 = fields[1:]
        if (
            not remote_path.startswith(prefix)
            or ".." in Path(remote_path).parts
            or Path(remote_path).name != filename
        ):
            raise CameraControlError("Remote H264 manifest contained a path outside the session video directory")
        try:
            size_bytes = int(size_text)
        except ValueError as exc:
            raise CameraControlError(f"Remote H264 manifest contained an invalid size for {filename}") from exc
        manifest.append({
            "remote_path": remote_path,
            "filename": filename,
            "size": size_bytes,
            "size_bytes": size_bytes,
            "sha256": sha256,
        })
    if not manifest:
        raise CameraControlError(f"No session-owned .h264 files found in {remote_video_dir}")
    return manifest


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            block = handle.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def verify_local_raw_files(manifest: List[Dict[str, object]], local_video_dir: Path) -> Dict[str, object]:
    results = []
    files_verified = True
    hashes_verified = True
    errors = []
    for entry in manifest:
        filename = str(entry.get("filename") or Path(str(entry.get("remote_path", ""))).name)
        local_path = local_video_dir / filename
        expected_size = entry.get("size_bytes", entry.get("size"))
        expected_hash = entry.get("sha256")
        filename_is_local = Path(filename).name == filename and filename not in {"", ".", ".."}
        actual_size = local_path.stat().st_size if filename_is_local and local_path.exists() else None
        size_ok = filename_is_local and actual_size == expected_size
        hash_value = None
        hash_ok = False
        if size_ok and isinstance(expected_hash, str) and expected_hash:
            hash_value = sha256_file(local_path)
            hash_ok = hash_value.lower() == expected_hash.lower()
        files_verified = files_verified and size_ok
        hashes_verified = hashes_verified and size_ok and hash_ok
        if not size_ok:
            errors.append(f"{filename}: size mismatch or file missing")
        elif not hash_ok:
            errors.append(f"{filename}: SHA256 mismatch or missing remote hash")
        results.append({
            "filename": filename,
            "local_path": str(local_path),
            "expected_size_bytes": expected_size,
            "actual_size_bytes": actual_size,
            "expected_sha256": expected_hash,
            "actual_sha256": hash_value,
            "size_verified": size_ok,
            "hash_verified": hash_ok,
        })
    return {
        "entries": results,
        "files_verified": files_verified,
        "hash_verified": hashes_verified,
        "file_count": len(manifest),
        "errors": errors,
    }


def _atomic_write_json(path: Path, payload: Dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink()


def video_manifest_path(local_video_dir: Path) -> Path:
    return local_video_dir / "video_manifest.json"


def _base_video_manifest(state: Dict[str, object]) -> Dict[str, object]:
    return {
        "session_id": state.get("session_id"),
        "mouse_id": state.get("mouse_id"),
        "protocol_name": state.get("protocol_name", UNKNOWN_PROTOCOL_NAME),
        "camera_host": state.get("camera_host"),
        "remote_raw_manifest": state.get("remote_raw_manifest", []),
        "local_raw_verification": state.get("local_raw_verification", {}),
        "camera_stop_confirmed": bool(state.get("camera_stop_confirmed", False)),
        "camera_transfer_command_completed": bool(state.get("camera_transfer_command_completed", False)),
        "camera_fetch_completed": bool(state.get("camera_fetch_completed", False)),
        "camera_raw_files_verified": bool(state.get("camera_raw_files_verified", False)),
        "camera_raw_hash_verified": bool(state.get("camera_raw_hash_verified", False)),
        "camera_raw_file_count": int(state.get("camera_raw_file_count", 0) or 0),
        "camera_conversion_completed": bool(state.get("camera_conversion_completed", False)),
        "camera_conversion_deferred": bool(state.get("camera_conversion_deferred", False)),
        "camera_mp4_verified": bool(state.get("camera_mp4_verified", False)),
        "converted_mp4_files": state.get("converted_mp4_files", []),
        "ffprobe_results": state.get("ffprobe_results", {}),
        "remote_raw_cleanup_attempted": bool(state.get("remote_raw_cleanup_attempted", False)),
        "remote_raw_cleanup_completed": bool(state.get("remote_raw_cleanup_completed", False)),
        "remote_raw_retention_requested": bool(state.get("remote_raw_retention_requested", False)),
        "remote_raw_cleanup_status": state.get("remote_raw_cleanup_status"),
        "remote_raw_cleanup_error": state.get("remote_raw_cleanup_error"),
        "remote_raw_retained": bool(state.get("remote_raw_retained", True)),
        "camera_fetch_status": state.get("camera_fetch_status"),
        "camera_data_secured": bool(state.get("camera_data_secured", False)),
        "updated_utc": utc_iso_now(),
    }


def write_video_manifest(state: Dict[str, object]) -> None:
    local_video_dir = Path(str(state["local_video_dir"]))
    _atomic_write_json(video_manifest_path(local_video_dir), _base_video_manifest(state))
    state["video_manifest_path"] = str(video_manifest_path(local_video_dir))


def _persist_state_and_manifest(state: Dict[str, object], *, dry_run: bool) -> None:
    if dry_run:
        return
    state["state_source"] = "namespaced"
    state["ownership_proven"] = True
    save_state(state)
    write_video_manifest(state)


def _fresh_mp4_verification(state: Dict[str, object], *, dry_run: bool = False) -> Dict[str, object]:
    local_video_dir = Path(str(state["local_video_dir"]))
    mp4_files = [Path(path) for path in state.get("converted_mp4_files", [])]
    if not mp4_files:
        mp4_files = sorted(local_video_dir.glob("*.mp4"))
    if not mp4_files:
        return {"verified": False, "results": {}, "error": "no MP4 files found"}
    results = {}
    try:
        for path in mp4_files:
            results[str(path)] = validate_mp4_with_ffprobe(path, dry_run=dry_run)
    except CameraControlError as exc:
        return {"verified": False, "results": results, "error": str(exc)}
    return {"verified": True, "results": results, "error": None}


def _delete_remote_manifest_paths(
    camera_host: str,
    manifest: List[Dict[str, object]],
    *,
    remote_video_dir: Optional[str] = None,
    dry_run: bool = False,
) -> subprocess.CompletedProcess[str]:
    paths = [str(entry.get("remote_path", "")) for entry in manifest]
    prefix = None if remote_video_dir is None else remote_video_dir.rstrip("/") + "/"
    if not paths or any(
        not path
        or ".." in Path(path).parts
        or (prefix is not None and not path.startswith(prefix))
        for path in paths
    ):
        raise CameraControlError("Refusing remote cleanup because the manifest paths are invalid")
    remote_cmd = "rm -f -- " + " ".join(shlex.quote(path) for path in paths)
    return run_ssh(
        camera_host,
        remote_cmd,
        check=False,
        dry_run=dry_run,
        batch_mode=True,
        connect_timeout=SSH_CONNECT_TIMEOUT_SEC,
        command_timeout_sec=CAMERA_MANIFEST_TIMEOUT_SEC,
        quiet=True,
    )


def fresh_cleanup_gate(
    state: Dict[str, object],
    *,
    keep_source_files: bool = False,
    dry_run: bool = False,
) -> Dict[str, object]:
    """Authorize cleanup using current disk/hash/media checks, never stale flags."""
    keep_source_files = bool(
        keep_source_files or state.get("remote_raw_retention_requested", False)
    )
    if keep_source_files:
        state["remote_raw_retention_requested"] = True
    state["camera_raw_files_verified"] = False
    state["camera_raw_hash_verified"] = False
    state["camera_mp4_verified"] = False
    state["remote_raw_cleanup_attempted"] = False
    state["remote_raw_cleanup_completed"] = False
    state["remote_raw_cleanup_status"] = "pending"
    state["remote_raw_cleanup_error"] = None
    state["remote_raw_retained"] = True
    manifest = state.get("remote_raw_manifest")
    if not isinstance(manifest, list) or not manifest:
        state["camera_data_secured"] = False
        state["remote_raw_cleanup_status"] = "failed"
        state["remote_raw_cleanup_error"] = "saved remote manifest is missing"
        return {"secured": False, "error": state["remote_raw_cleanup_error"]}
    local_verification = verify_local_raw_files(manifest, Path(str(state["local_video_dir"])))
    state["local_raw_verification"] = local_verification
    state["camera_raw_files_verified"] = bool(local_verification["files_verified"])
    state["camera_raw_hash_verified"] = bool(local_verification["hash_verified"])
    if not state["camera_raw_files_verified"] or not state["camera_raw_hash_verified"]:
        state["camera_data_secured"] = False
        state["remote_raw_cleanup_status"] = "failed"
        state["remote_raw_cleanup_error"] = "; ".join(local_verification["errors"])
        return {"secured": False, "error": state["remote_raw_cleanup_error"]}
    mp4_verification = _fresh_mp4_verification(state, dry_run=dry_run)
    state["ffprobe_results"] = mp4_verification["results"]
    state["camera_mp4_verified"] = bool(mp4_verification["verified"])
    if not state["camera_mp4_verified"]:
        state["camera_data_secured"] = False
        state["remote_raw_cleanup_status"] = "failed"
        state["remote_raw_cleanup_error"] = str(mp4_verification["error"])
        return {"secured": False, "error": state["remote_raw_cleanup_error"]}
    if not state.get("camera_stop_confirmed", False):
        state["remote_raw_cleanup_status"] = "failed"
        state["remote_raw_cleanup_error"] = "camera stop has not been confirmed; remote raw retained"
        state["camera_data_secured"] = False
        return {"secured": False, "error": state["remote_raw_cleanup_error"]}
    if keep_source_files:
        state["remote_raw_retention_requested"] = True
        state["remote_raw_cleanup_status"] = "retained_by_choice"
        state["remote_raw_cleanup_error"] = None
        state["camera_data_secured"] = bool(state.get("camera_stop_confirmed", False))
        return {"secured": state["camera_data_secured"], "error": None}
    state["remote_raw_cleanup_attempted"] = True
    try:
        result = _delete_remote_manifest_paths(
            str(state["camera_host"]),
            manifest,
            remote_video_dir=str(state["remote_video_dir"]),
            dry_run=dry_run,
        )
    except Exception as exc:
        state["remote_raw_cleanup_status"] = "failed"
        state["remote_raw_cleanup_error"] = str(exc)
        state["camera_data_secured"] = False
        return {"secured": False, "error": state["remote_raw_cleanup_error"]}
    if result.returncode != 0:
        state["remote_raw_cleanup_status"] = "failed"
        state["remote_raw_cleanup_error"] = result.stderr.strip() or "remote raw cleanup failed"
        state["camera_data_secured"] = False
        return {"secured": False, "error": state["remote_raw_cleanup_error"]}
    state["remote_raw_cleanup_completed"] = True
    state["remote_raw_cleanup_status"] = "deleted"
    state["remote_raw_retained"] = False
    state["camera_data_secured"] = bool(state.get("camera_stop_confirmed", False))
    return {"secured": state["camera_data_secured"], "error": None}


def _run_preflight_checks(args) -> dict[str, object]:
    # Validate any existing state before making an SSH connection.  A corrupt
    # or foreign state must never fall through to manual reconstruction.
    known_state = None
    try:
        known_state = load_state(allow_legacy_state=getattr(args, "allow_legacy_state", False))
    except CameraStateNotFoundError:
        pass
    camera_host = resolve_camera_host(args)
    remote_repo = resolve_remote_repo(args)
    remote_start = resolve_remote_start(args)
    remote_stop = resolve_remote_stop(args)
    remote_video_root = resolve_remote_video_root(args)
    local_output_root = resolve_local_output_root(args)

    checks = {
        "ssh": _command_available("ssh"),
        "rsync": _command_available("rsync"),
        "ffmpeg": _command_available("ffmpeg"),
        "ffprobe": _command_available("ffprobe"),
    }
    missing = [name for name, value in checks.items() if not value["ok"]]
    if missing:
        raise PreflightError("Missing required local tools: " + ", ".join(sorted(missing)))

    try:
        _check_local_writable(local_output_root)
        _check_state_file_parent_writable()
    except OSError as exc:
        raise PreflightError(f"Local output path or state-file directory is not writable: {exc}") from exc

    connect = run_ssh(
        camera_host,
        "echo camera_connection_ok",
        check=False,
        dry_run=args.dry_run,
        batch_mode=True,
        connect_timeout=SSH_CONNECT_TIMEOUT_SEC,
        command_timeout_sec=SSH_COMMAND_TIMEOUT_SEC,
        quiet=True,
    )
    if not args.dry_run:
        if connect.returncode != 0 or "camera_connection_ok" not in connect.stdout:
            raise PreflightError(
                f"Cannot connect noninteractively to {camera_host} with ssh -o BatchMode=yes -o ConnectTimeout=5"
            )

    remote_checks_cmd = (
        "set -e; "
        f"test -d {shlex.quote(remote_repo)}; "
        f"test -f {shlex.quote(remote_start)}; "
        f"test -f {shlex.quote(remote_stop)}; "
        f"mkdir -p {shlex.quote(remote_video_root)}; "
        f"test -w {shlex.quote(remote_video_root)}; "
        "echo remote_preflight_ok"
    )
    remote_checks = run_ssh(
        camera_host,
        remote_checks_cmd,
        check=False,
        dry_run=args.dry_run,
        batch_mode=True,
        connect_timeout=SSH_CONNECT_TIMEOUT_SEC,
        command_timeout_sec=SSH_COMMAND_TIMEOUT_SEC,
        quiet=True,
    )
    if not args.dry_run:
        if remote_checks.returncode != 0 or "remote_preflight_ok" not in remote_checks.stdout:
            raise PreflightError(
                "Remote camera repository, start/stop scripts, or remote video root check failed."
            )

    acquisition = _query_remote_acquisition(
        camera_host,
        remote_start,
        dry_run=args.dry_run,
        batch_mode=True,
        connect_timeout=SSH_CONNECT_TIMEOUT_SEC,
        command_timeout_sec=SSH_COMMAND_TIMEOUT_SEC,
    )
    return {
        "camera_host": camera_host,
        "remote_repo": remote_repo,
        "remote_start": remote_start,
        "remote_stop": remote_stop,
        "remote_video_root": remote_video_root,
        "local_output_root": str(local_output_root),
        "acquisition_running": acquisition["running"],
        "acquisition_lines": acquisition["lines"],
        "known_state_session_id": None if known_state is None else known_state.get("session_id"),
        "known_state": known_state,
    }


def preflight_camera(args) -> int:
    result = _run_preflight_checks(args)
    print("Camera preflight summary:")
    print(f"  Camera host:        {result['camera_host']}")
    print(f"  Remote repo:        {result['remote_repo']}")
    print(f"  Remote start:       {result['remote_start']}")
    print(f"  Remote stop:        {result['remote_stop']}")
    print(f"  Remote video root:  {result['remote_video_root']}")
    print(f"  Local output root:  {result['local_output_root']}")
    if result["acquisition_running"]:
        lines = "\n".join("    " + line for line in result["acquisition_lines"])
        known_session = result["known_state_session_id"]
        extra = f"\nKnown local session ID: {known_session}" if known_session else ""
        raise ExistingAcquisitionError(
            "An existing camera acquisition is already running on Box 152:\n"
            + lines
            + extra
        )
    print("  Acquisition status: idle")
    print("Camera preflight passed.")
    return 0


def start_camera(args) -> int:
    preflight = _run_preflight_checks(args)
    if preflight["acquisition_running"]:
        lines = "\n".join("    " + line for line in preflight["acquisition_lines"])
        known_session = preflight["known_state_session_id"]
        extra = f"\nKnown local session ID: {known_session}" if known_session else ""
        raise ExistingAcquisitionError(
            "Refusing to start because an acquisition is already running on Box 152.\n"
            + lines
            + extra
        )

    state = build_state_from_args(args)
    state.update({
        "status": "starting",
        "launch_attempted": False,
        "launch_verified": False,
        "rollback_attempted": False,
        "rollback_succeeded": None,
        "rollback_error": None,
        "camera_host": preflight["camera_host"],
        "framerate": args.framerate,
        "remote_camera_repo": preflight["remote_repo"],
        "remote_camera_start": preflight["remote_start"],
        "remote_camera_stop": preflight["remote_stop"],
        "camera_start_requested_utc": utc_iso_now(),
    })
    state["remote_output_path"] = state["remote_base_path"]
    local_video_dir = Path(state["local_video_dir"])
    local_video_dir.mkdir(parents=True, exist_ok=True)
    append_event(local_video_dir, "camera_start_requested", state)
    if not args.dry_run:
        save_state(state)
    remote_log = f"{state['remote_video_dir']}/camera_acquisition.log"
    launch_cmd = (
        f"mkdir -p {shlex.quote(state['remote_video_dir'])} && "
        f"cd {shlex.quote(str(state['remote_camera_repo']))} && "
        f"nohup python3 {shlex.quote(str(state['remote_camera_start']))} "
        f"{shlex.quote(state['remote_base_path'])} {int(args.framerate)} "
        f">> {shlex.quote(remote_log)} 2>&1 &"
    )
    state["launch_attempted"] = True
    if not args.dry_run:
        save_state(state)
    try:
        run_ssh(
            str(state["camera_host"]), launch_cmd, dry_run=args.dry_run, batch_mode=True,
            connect_timeout=SSH_CONNECT_TIMEOUT_SEC, command_timeout_sec=SSH_COMMAND_TIMEOUT_SEC,
        )
    except Exception as exc:
        state.update(
            status="launch_failed",
            launch_error=f"{type(exc).__name__}: {exc}",
            rollback_attempted=True,
        )
        if not args.dry_run:
            save_state(state)
        try:
            rollback = run_ssh(
                str(state["camera_host"]),
                f"bash {shlex.quote(str(state['remote_camera_stop']))}",
                check=False,
                batch_mode=True,
                connect_timeout=SSH_CONNECT_TIMEOUT_SEC,
                command_timeout_sec=SSH_COMMAND_TIMEOUT_SEC,
                quiet=True,
            )
            after = _query_remote_acquisition(
                str(state["camera_host"]),
                str(state["remote_camera_start"]),
                batch_mode=True,
                connect_timeout=SSH_CONNECT_TIMEOUT_SEC,
                command_timeout_sec=SSH_COMMAND_TIMEOUT_SEC,
            )
            succeeded = rollback.returncode == 0 and not after["running"]
            state.update(
                rollback_succeeded=succeeded,
                rollback_error=None if succeeded else (rollback.stderr or "acquisition still running after rollback"),
                rollback_process_lines=after["lines"],
            )
            if not args.dry_run:
                save_state(state)
            if succeeded:
                raise CameraControlError(
                    f"Camera launch failed before verification: {exc}; rollback succeeded."
                ) from exc
        except CameraControlError:
            raise
        except Exception as rollback_exc:
            state.update(
                rollback_succeeded=False,
                rollback_error=f"{type(rollback_exc).__name__}: {rollback_exc}",
            )
            if not args.dry_run:
                save_state(state)
            raise CameraControlError(
                f"Camera launch failed before verification: {exc}; rollback failed: {rollback_exc}. "
                f"Recovery state retained at {state['state_file_path']}."
            ) from rollback_exc
    state.update(status="launched", launch_attempted=True)
    if not args.dry_run:
        save_state(state)
    if not args.dry_run:
        time.sleep(float(args.verify_wait_sec))
    verification_error = None
    acquisition = {"running": False, "lines": []}
    growth = {"exists": False, "growing": False}
    try:
        acquisition = _query_remote_acquisition(
            str(state["camera_host"]), str(state["remote_camera_start"]),
            dry_run=args.dry_run, batch_mode=True, connect_timeout=SSH_CONNECT_TIMEOUT_SEC,
            command_timeout_sec=SSH_COMMAND_TIMEOUT_SEC,
        )
        growth = verify_remote_output_growth(
            str(state["camera_host"]),
            str(state["remote_video_dir"]),
            growth_wait_sec=CAMERA_START_GROWTH_WAIT_SEC,
            dry_run=args.dry_run,
        )
    except Exception as exc:
        verification_error = f"post-launch verification command failed: {exc}"
    if not args.dry_run and verification_error is None:
        if not acquisition["running"]:
            verification_error = "the acquisition process was not alive after verification"
        elif not growth.get("exists"):
            verification_error = "the expected remote H264 output did not appear"
        elif not growth.get("growing"):
            verification_error = "the expected remote H264 output did not grow during verification"
    state["camera_start_process_verified"] = bool(acquisition["running"])
    state["camera_start_output_exists"] = bool(growth.get("exists"))
    state["camera_start_output_growing"] = bool(growth.get("growing"))
    state["camera_start_process_lines"] = acquisition["lines"]
    if acquisition["lines"]:
        state["camera_pid"] = str(acquisition["lines"][0]).split(None, 1)[0]
        state["camera_acquisition_identity"] = acquisition["lines"][0]
    if growth.get("remote_path"):
        state["remote_output_h264_path"] = growth["remote_path"]
    if verification_error:
        state.update(status="verification_failed", launch_verified=False, rollback_attempted=True)
        if not args.dry_run:
            save_state(state)
        try:
            rollback = run_ssh(
                str(state["camera_host"]), f"bash {shlex.quote(str(state['remote_camera_stop']))}",
                check=False, batch_mode=True, connect_timeout=SSH_CONNECT_TIMEOUT_SEC,
                command_timeout_sec=SSH_COMMAND_TIMEOUT_SEC, quiet=True,
            )
            after = _query_remote_acquisition(
                str(state["camera_host"]), str(state["remote_camera_start"]),
                batch_mode=True, connect_timeout=SSH_CONNECT_TIMEOUT_SEC,
                command_timeout_sec=SSH_COMMAND_TIMEOUT_SEC,
            )
            succeeded = rollback.returncode == 0 and not after["running"]
            state.update(rollback_succeeded=succeeded,
                         rollback_error=None if succeeded else (rollback.stderr or "acquisition still running after rollback"),
                         rollback_process_lines=after["lines"])
            if succeeded:
                state["camera_stop_confirmed"] = True
                state["camera_stop_confirmed_utc"] = utc_iso_now()
            if not args.dry_run:
                save_state(state)
            if not succeeded:
                raise CameraControlError(
                    f"Camera startup verification failed ({verification_error}); rollback did not stop acquisition. "
                    f"Recovery state retained at {state['state_file_path']}."
                )
        except CameraControlError:
            raise
        except Exception as exc:
            state.update(rollback_succeeded=False, rollback_error=f"{type(exc).__name__}: {exc}")
            if not args.dry_run:
                save_state(state)
            raise CameraControlError(
                f"Camera startup verification failed ({verification_error}); rollback failed: {exc}. "
                f"Recovery state retained at {state['state_file_path']}."
            ) from exc
        raise CameraControlError(f"Camera startup verification failed ({verification_error}); rollback succeeded.")

    state.update(
        status="recording",
        launch_verified=True,
        camera_start_verified=True,
        camera_start_confirmed_utc=utc_iso_now(),
        start_verified_utc=utc_iso_now(),
    )
    state["acquisition_status_lines"] = acquisition["lines"]
    append_event(
        local_video_dir,
        "camera_start_returned",
        {
            "verified": True,
            "acquisition_lines": acquisition["lines"],
            "remote_session_dir": state["remote_session_dir"],
            "remote_video_dir": state["remote_video_dir"],
        },
    )
    if not args.dry_run:
        save_state(state)
        write_video_manifest(state)
    print("Camera start command verified.")
    print(f"Camera host:        {state['camera_host']}")
    print(f"Remote session dir: {state['remote_session_dir']}")
    print(f"Local video dir:    {state['local_video_dir']}")
    print("CAMERA_RESULT_JSON " + json.dumps(state, sort_keys=True))
    return 0


def stop_camera(args, state: Optional[dict[str, object]] = None) -> int:
    if state is None:
        state = load_or_reconstruct_state(args)
    require_owned_state(state)
    camera_host = resolve_camera_host(args, state)
    local_video_dir = Path(state.get("local_video_dir", resolve_local_output_root(args) / "unknown" / "video"))
    local_video_dir.mkdir(parents=True, exist_ok=True)
    append_event(local_video_dir, "camera_stop_requested", {"camera_host": camera_host})
    result = run_ssh(
        camera_host,
        f"bash {shlex.quote(resolve_remote_stop(args, state))}",
        check=False,
        dry_run=args.dry_run,
        batch_mode=True,
        connect_timeout=SSH_CONNECT_TIMEOUT_SEC,
        command_timeout_sec=SSH_COMMAND_TIMEOUT_SEC,
    )
    after = {"running": False, "lines": []}
    if not args.dry_run:
        after = _query_remote_acquisition(
            camera_host,
            resolve_remote_start(args, state),
            batch_mode=True,
            connect_timeout=SSH_CONNECT_TIMEOUT_SEC,
            command_timeout_sec=SSH_COMMAND_TIMEOUT_SEC,
        )
    confirmed = result.returncode == 0 and not after["running"]
    state.update(
        camera_stop_command_returncode=result.returncode,
        camera_stop_confirmed=confirmed,
        camera_stop_confirmed_utc=utc_iso_now() if confirmed else None,
        camera_stop_process_lines=after["lines"],
        status="stopped" if confirmed else "stop_unconfirmed",
    )
    append_event(
        local_video_dir,
        "camera_stop_returned",
        {
            "camera_host": camera_host,
            "command_returncode": result.returncode,
            "confirmed": confirmed,
            "process_lines": after["lines"],
        },
    )
    _persist_state_and_manifest(state, dry_run=args.dry_run)
    if not confirmed:
        message = "Camera stop was not confirmed: the stop command failed or acquisition is still running."
        print("CAMERA_RESULT_JSON " + json.dumps(state, sort_keys=True))
        if getattr(args, "ignore_stop_errors", False):
            print(message, file=sys.stderr)
            return 1
        raise CameraControlError(message)
    print("Camera stop confirmed; acquisition process is no longer running.")
    print("CAMERA_RESULT_JSON " + json.dumps(state, sort_keys=True))
    return 0


def stop_camera_recovery(args) -> int:
    camera_host = resolve_camera_host(args)
    remote_start = resolve_remote_start(args)
    acquisition = _query_remote_acquisition(
        camera_host, remote_start, dry_run=args.dry_run, batch_mode=True,
        connect_timeout=SSH_CONNECT_TIMEOUT_SEC, command_timeout_sec=SSH_COMMAND_TIMEOUT_SEC,
    )
    lines = acquisition["lines"]
    if len(lines) != 1:
        if not lines:
            raise CameraControlError("Recovery stop refused: no matching camera acquisition is running.")
        raise CameraControlError("Recovery stop refused: multiple matching camera processes were found; refusing to kill ambiguously.")
    identified = lines[0]
    result = run_ssh(
        camera_host, f"bash {shlex.quote(resolve_remote_stop(args))}", check=False,
        dry_run=args.dry_run, batch_mode=True, connect_timeout=SSH_CONNECT_TIMEOUT_SEC,
        command_timeout_sec=SSH_COMMAND_TIMEOUT_SEC,
    )
    after = _query_remote_acquisition(
        camera_host, remote_start, dry_run=args.dry_run, batch_mode=True,
        connect_timeout=SSH_CONNECT_TIMEOUT_SEC, command_timeout_sec=SSH_COMMAND_TIMEOUT_SEC,
    )
    recovery_dir = resolve_local_output_root(args) / "camera_recovery"
    append_event(recovery_dir, "camera_recovery_stop", {
        "camera_host": camera_host, "remote_start": remote_start,
        "identified_process": identified, "stop_returncode": result.returncode,
        "stopped": not after["running"],
    })
    if result.returncode != 0 or after["running"]:
        raise CameraControlError("Recovery stop failed or the matching acquisition is still running; recovery record retained.")
    print(f"Recovery stop verified for process: {identified}")
    return 0


def preview_camera(args) -> int:
    camera_host = resolve_camera_host(args)
    preview_cmd = (
        "set -e; "
        "cam=$(command -v rpicam-hello || command -v libcamera-hello); "
        "if [ -z \"$cam\" ]; then echo 'No rpicam-hello or libcamera-hello found' >&2; exit 1; fi; "
        "mkdir -p /home/pi/stim_logs; "
        f"nohup \"$cam\" -t 0 --fullscreen >{shlex.quote(REMOTE_CAMERA_PREVIEW_LOG)} 2>&1 & "
        f"echo $! > {shlex.quote(REMOTE_CAMERA_PREVIEW_PID_FILE)}"
    )
    stop_cmd = (
        f"if [ -f {shlex.quote(REMOTE_CAMERA_PREVIEW_PID_FILE)} ]; then "
        f"pid=$(cat {shlex.quote(REMOTE_CAMERA_PREVIEW_PID_FILE)}); "
        "kill \"$pid\" 2>/dev/null || true; "
        "sleep 0.5; "
        "kill -9 \"$pid\" 2>/dev/null || true; "
        f"rm -f {shlex.quote(REMOTE_CAMERA_PREVIEW_PID_FILE)}; "
        "fi"
    )
    print(f"Starting remote camera preview on {camera_host}...")
    run_ssh(
        camera_host,
        preview_cmd,
        dry_run=args.dry_run,
        batch_mode=True,
        connect_timeout=SSH_CONNECT_TIMEOUT_SEC,
        command_timeout_sec=SSH_COMMAND_TIMEOUT_SEC,
    )
    print("Preview started. Type y and Enter to stop it.")
    if not args.dry_run:
        abnormal_input = False
        while True:
            try:
                response = input("> ").strip().lower()
            except EOFError:
                abnormal_input = True
                break
            if response == "y":
                break
            print("Preview still running. Type y and Enter to stop.")
        run_ssh(
            camera_host,
            stop_cmd,
            dry_run=args.dry_run,
            batch_mode=True,
            connect_timeout=SSH_CONNECT_TIMEOUT_SEC,
            command_timeout_sec=SSH_COMMAND_TIMEOUT_SEC,
        )
        print("Preview stopped.")
        if abnormal_input:
            raise CameraControlError("Preview input ended unexpectedly; preview was stopped safely.")
    return 0


def fetch_camera(args, state: Optional[dict[str, object]] = None) -> int:
    if state is None:
        state = load_or_reconstruct_state(args)
    require_owned_state(state)
    camera_host = resolve_camera_host(args, state)
    local_video_dir = Path(state["local_video_dir"])
    local_video_dir.mkdir(parents=True, exist_ok=True)
    if state.get("remote_raw_cleanup_completed"):
        # A completed destructive cleanup is an idempotent local-only path.
        # Never rediscover a remote directory after ownership has been secured.
        if not isinstance(state.get("remote_raw_manifest"), list) or not state.get("remote_raw_manifest"):
            raise CameraControlError("Previously secured camera state has no saved remote manifest")
        verification = verify_local_raw_files(
            state.get("remote_raw_manifest", []), local_video_dir
        )
        state["local_raw_verification"] = verification
        state["camera_raw_files_verified"] = bool(verification["files_verified"])
        state["camera_raw_hash_verified"] = bool(verification["hash_verified"])
        mp4 = _fresh_mp4_verification(state, dry_run=args.dry_run)
        state["ffprobe_results"] = mp4["results"]
        state["camera_mp4_verified"] = bool(mp4["verified"])
        state["camera_fetch_status"] = "already_secured" if (
            state["camera_raw_files_verified"]
            and state["camera_raw_hash_verified"]
            and state["camera_mp4_verified"]
        ) else "integrity_failed"
        state["camera_data_secured"] = state["camera_fetch_status"] == "already_secured" and bool(
            state.get("camera_stop_confirmed", False)
        )
        _persist_state_and_manifest(state, dry_run=args.dry_run)
        if state["camera_fetch_status"] != "already_secured":
            raise CameraControlError("Previously secured camera data no longer matches its saved manifest")
        print(f"Camera data already secured locally: {local_video_dir}")
        print("CAMERA_RESULT_JSON " + json.dumps(state, sort_keys=True))
        return 0

    remote_video_dir = str(state["remote_video_dir"])
    retention_requested = bool(
        state.get("remote_raw_retention_requested", False)
        or getattr(args, "keep_source_files", False)
    )
    state.update(
        camera_fetch_status="fetching",
        camera_transfer_command_completed=False,
        camera_fetch_completed=False,
        camera_conversion_completed=False,
        camera_conversion_deferred=False,
        camera_raw_files_verified=False,
        camera_raw_hash_verified=False,
        camera_mp4_verified=False,
        remote_raw_cleanup_attempted=False,
        remote_raw_cleanup_completed=False,
        remote_raw_retention_requested=retention_requested,
        remote_raw_cleanup_status="pending",
        remote_raw_cleanup_error=None,
        remote_raw_retained=True,
        camera_data_secured=False,
    )
    append_event(
        local_video_dir,
        "camera_fetch_requested",
        {
            "camera_host": camera_host,
            "remote_video_dir": remote_video_dir,
            "local_video_dir": str(local_video_dir),
            "skip_conversion": bool(args.skip_conversion),
        },
    )
    try:
        state["remote_raw_manifest"] = fetch_remote_manifest(
            camera_host, remote_video_dir, dry_run=args.dry_run
        )
        state["camera_raw_file_count"] = len(state["remote_raw_manifest"])
        if args.dry_run:
            run_rsync(
                camera_host,
                remote_video_dir,
                local_video_dir,
                remove_source_files=False,
                dry_run=True,
            )
            state["camera_transfer_command_completed"] = True
            state["camera_fetch_completed"] = True
            state["camera_fetch_status"] = "dry_run"
            _persist_state_and_manifest(state, dry_run=True)
            print(f"Fetched camera files to: {local_video_dir} (dry run)")
            print("CAMERA_RESULT_JSON " + json.dumps(state, sort_keys=True))
            return 0
        _persist_state_and_manifest(state, dry_run=args.dry_run)
        run_rsync(
            camera_host,
            remote_video_dir,
            local_video_dir,
            remove_source_files=False,
            dry_run=args.dry_run,
        )
        state["camera_transfer_command_completed"] = True
        state["camera_fetch_completed"] = True
        local_verification = verify_local_raw_files(
            state["remote_raw_manifest"], local_video_dir
        )
        state["local_raw_verification"] = local_verification
        state["camera_raw_files_verified"] = bool(local_verification["files_verified"])
        state["camera_raw_hash_verified"] = bool(local_verification["hash_verified"])
        if not state["camera_raw_files_verified"] or not state["camera_raw_hash_verified"]:
            state["camera_fetch_status"] = "integrity_failed"
            state["remote_raw_cleanup_status"] = "failed"
            state["remote_raw_cleanup_error"] = "; ".join(local_verification["errors"])
            _persist_state_and_manifest(state, dry_run=args.dry_run)
            raise CameraControlError(
                "Local H264 verification failed; remote raw files were retained. "
                + state["remote_raw_cleanup_error"]
            )
        if args.skip_conversion:
            state["camera_conversion_deferred"] = True
            state["camera_fetch_status"] = "conversion_deferred"
            state["remote_raw_cleanup_status"] = "pending_conversion"
            state["remote_raw_cleanup_error"] = None
            _persist_state_and_manifest(state, dry_run=args.dry_run)
        else:
            conversion = _convert_and_validate_files(
                local_video_dir,
                framerate=int(state.get("framerate", CAMERA_FRAMERATE)),
                dry_run=args.dry_run,
            )
            state["converted_mp4_files"] = conversion["converted_mp4_files"]
            state["ffprobe_results"] = conversion["ffprobe_results"]
            state["camera_conversion_completed"] = True
            state["camera_conversion_deferred"] = False
            cleanup = fresh_cleanup_gate(
                state,
                keep_source_files=retention_requested,
                dry_run=args.dry_run,
            )
            state["camera_fetch_status"] = "secured" if cleanup["secured"] else "retained"
            _persist_state_and_manifest(state, dry_run=args.dry_run)
            if not cleanup["secured"]:
                print(f"Camera raw files retained: {cleanup['error']}", file=sys.stderr)
    except Exception as exc:
        if state.get("camera_fetch_status") in {None, "fetching"}:
            state["camera_fetch_status"] = "failed"
        if state.get("remote_raw_cleanup_status") in {None, "pending"}:
            state["remote_raw_cleanup_status"] = "failed"
        if not args.dry_run:
            save_state(state)
            write_video_manifest(state)
        print("CAMERA_RESULT_JSON " + json.dumps(state, sort_keys=True))
        if isinstance(exc, CameraControlError):
            raise
        raise CameraControlError(f"Camera fetch failed: {exc}") from exc
    append_event(
        local_video_dir,
        "camera_fetch_returned",
        {
            "camera_host": camera_host,
            "remote_video_dir": remote_video_dir,
            "local_video_dir": str(local_video_dir),
        },
    )
    state["updated_utc"] = utc_iso_now()
    _persist_state_and_manifest(state, dry_run=args.dry_run)
    print(f"Fetched camera files to: {local_video_dir}")
    print("CAMERA_RESULT_JSON " + json.dumps(state, sort_keys=True))
    return 0


def convert_camera(args, state: Optional[dict[str, object]] = None) -> int:
    if state is None:
        state = load_or_reconstruct_state(args)
    require_owned_state(state)
    local_video_dir = Path(state["local_video_dir"])
    local_video_dir.mkdir(parents=True, exist_ok=True)
    append_event(local_video_dir, "camera_conversion_requested", {"local_video_dir": str(local_video_dir)})
    manifest = state.get("remote_raw_manifest")
    if not isinstance(manifest, list) or not manifest:
        raise CameraControlError("Cannot convert safely without the saved remote H264 manifest")
    state["camera_raw_files_verified"] = False
    state["camera_raw_hash_verified"] = False
    state["camera_mp4_verified"] = False
    keep_remote = bool(
        state.get("remote_raw_retention_requested", False)
        or getattr(args, "keep_source_files", False)
    )
    if keep_remote:
        state["remote_raw_retention_requested"] = True
    cleanup_already_completed = bool(state.get("remote_raw_cleanup_completed"))
    verification = verify_local_raw_files(manifest, local_video_dir)
    state["local_raw_verification"] = verification
    state["camera_raw_files_verified"] = bool(verification["files_verified"])
    state["camera_raw_hash_verified"] = bool(verification["hash_verified"])
    if not state["camera_raw_files_verified"] or not state["camera_raw_hash_verified"]:
        state["camera_conversion_completed"] = False
        state["camera_data_secured"] = False
        state["remote_raw_cleanup_status"] = "failed"
        state["remote_raw_retained"] = not cleanup_already_completed
        state["remote_raw_cleanup_error"] = "; ".join(verification["errors"])
        _persist_state_and_manifest(state, dry_run=args.dry_run)
        raise CameraControlError("Current local H264 failed the saved remote manifest verification")
    try:
        conversion = _convert_and_validate_files(
            local_video_dir,
            framerate=int(state.get("framerate", CAMERA_FRAMERATE)),
            dry_run=args.dry_run,
        )
    except Exception as exc:
        state["camera_conversion_completed"] = False
        state["camera_conversion_deferred"] = False
        state["camera_mp4_verified"] = False
        state["camera_data_secured"] = False
        state["remote_raw_cleanup_status"] = "failed"
        state["remote_raw_retained"] = not cleanup_already_completed
        state["remote_raw_cleanup_error"] = str(exc)
        _persist_state_and_manifest(state, dry_run=args.dry_run)
        print("CAMERA_RESULT_JSON " + json.dumps(state, sort_keys=True))
        if isinstance(exc, CameraControlError):
            raise
        raise CameraControlError(f"Camera conversion failed: {exc}") from exc
    state["converted_mp4_files"] = conversion["converted_mp4_files"]
    state["ffprobe_results"] = conversion["ffprobe_results"]
    state["camera_conversion_completed"] = True
    state["camera_conversion_deferred"] = False
    if cleanup_already_completed:
        mp4 = _fresh_mp4_verification(state, dry_run=args.dry_run)
        state["ffprobe_results"] = mp4["results"]
        state["camera_mp4_verified"] = bool(mp4["verified"])
        state["camera_data_secured"] = bool(
            state["camera_raw_files_verified"]
            and state["camera_raw_hash_verified"]
            and state["camera_mp4_verified"]
            and state.get("camera_stop_confirmed", False)
        )
    else:
        cleanup = fresh_cleanup_gate(
            state,
            keep_source_files=keep_remote,
            dry_run=args.dry_run,
        )
        state["camera_fetch_status"] = "secured" if cleanup["secured"] else "retained"
    _persist_state_and_manifest(state, dry_run=args.dry_run)
    append_event(local_video_dir, "camera_conversion_returned", {"local_video_dir": str(local_video_dir)})
    print(f"Converted camera files in: {local_video_dir}")
    print("CAMERA_RESULT_JSON " + json.dumps(state, sort_keys=True))
    return 0


def status_camera(args) -> int:
    state = None
    try:
        state = load_state(allow_legacy_state=args.allow_legacy_state)
    except CameraStateNotFoundError:
        state = None
    camera_host = resolve_camera_host(args, state)
    remote_start = resolve_remote_start(args, state)
    acquisition = _query_remote_acquisition(
        camera_host,
        remote_start,
        dry_run=args.dry_run,
        batch_mode=True,
        connect_timeout=SSH_CONNECT_TIMEOUT_SEC,
        command_timeout_sec=SSH_COMMAND_TIMEOUT_SEC,
    )
    print("Camera status:")
    print(f"  Camera host: {camera_host}")
    if acquisition["running"]:
        print("  Acquisition: running")
        for line in acquisition["lines"]:
            print("   ", line)
    else:
        print("  Acquisition: idle")
    if state is not None:
        print(f"  Last saved session ID: {state.get('session_id')}")
        print(f"  Last local video dir: {state.get('local_video_dir')}")
    return 0


def print_last_state(args) -> int:
    print(json.dumps(load_state(allow_legacy_state=args.allow_legacy_state), indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Standalone second-Pi camera controller for rpi_visual_stimuli."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--host", "--camera-host", dest="camera_host", default=None, help=f"SSH host for camera Pi. Default: {DEFAULT_CAMERA_HOST}")
    common.add_argument("--dry-run", action="store_true", help="Print commands without running them.")
    common.add_argument(
        "--allow-legacy-state",
        action="store_true",
        help=f"Allow fallback to legacy state at {LEGACY_STATE_FILE}.",
    )
    common.add_argument("--remote-video-root", default=REMOTE_VIDEO_ROOT)
    common.add_argument("--local-output-root", default=str(LOCAL_VIDEO_ROOT))

    start = sub.add_parser("start", parents=[common], help="Start remote camera recording.")
    start.add_argument("--mouse-id", required=True, help="Mouse ID for session folder.")
    start.add_argument("--session-id", default=None, help="Optional session ID. Default: mouse_UTCtimestamp.")
    start.add_argument("--framerate", type=int, default=CAMERA_FRAMERATE)
    start.add_argument("--remote-repo", "--remote-camera-repo", dest="remote_camera_repo", default=REMOTE_CAMERA_REPO)
    start.add_argument("--remote-start", "--remote-camera-start", dest="remote_camera_start", default=REMOTE_CAMERA_START)
    start.add_argument("--remote-stop", "--remote-camera-stop", dest="remote_camera_stop", default=REMOTE_CAMERA_STOP)
    start.add_argument("--protocol-name", default=UNKNOWN_PROTOCOL_NAME)
    start.add_argument("--verify-wait-sec", type=float, default=DEFAULT_VERIFY_WAIT_SEC)
    start.set_defaults(func=start_camera)

    stop = sub.add_parser("stop", parents=[common], help="Stop remote camera recording.")
    stop.add_argument("--mouse-id", default=None, help="Mouse ID if no saved session state exists yet.")
    stop.add_argument("--session-id", default=None, help="Session ID if no saved session state exists yet.")
    stop.add_argument("--remote-stop", "--remote-camera-stop", dest="remote_camera_stop", default=REMOTE_CAMERA_STOP)
    stop.add_argument("--ignore-stop-errors", action="store_true", default=False)
    stop.set_defaults(func=stop_camera)

    recovery = sub.add_parser("stop-recovery", parents=[common], help="Explicitly stop one matching acquisition without local state.")
    recovery.add_argument("--remote-start", "--remote-camera-start", dest="remote_camera_start", default=REMOTE_CAMERA_START)
    recovery.add_argument("--remote-stop", "--remote-camera-stop", dest="remote_camera_stop", default=REMOTE_CAMERA_STOP)
    recovery.set_defaults(func=stop_camera_recovery)

    fetch = sub.add_parser("fetch", parents=[common], help="Fetch last remote camera files with rsync.")
    fetch.add_argument("--mouse-id", default=None, help="Mouse ID if no saved session state exists yet.")
    fetch.add_argument("--session-id", default=None, help="Session ID if no saved session state exists yet.")
    fetch.add_argument("--keep-source-files", action="store_true", help="Keep remote source video files after fetch.")
    fetch.add_argument("--skip-conversion", action="store_true", help="Fetch files only and skip local mp4 conversion.")
    fetch.set_defaults(func=fetch_camera)

    convert = sub.add_parser("convert", parents=[common], help="Convert fetched h264 files to mp4 locally.")
    convert.add_argument("--mouse-id", default=None, help="Mouse ID if no saved session state exists yet.")
    convert.add_argument("--session-id", default=None, help="Session ID if no saved session state exists yet.")
    convert.add_argument("--framerate", type=int, default=CAMERA_FRAMERATE)
    convert.add_argument("--keep-source-files", action="store_true", help="Retain verified remote source video files intentionally.")
    convert.set_defaults(func=convert_camera)

    preview = sub.add_parser("preview", parents=[common], help="Start a live camera preview, then stop it when you type y.")
    preview.set_defaults(func=preview_camera)

    stop_fetch = sub.add_parser("stop-fetch", parents=[common], help="Stop recording, wait, fetch files, and convert them.")
    stop_fetch.add_argument("--mouse-id", default=None, help="Mouse ID if no saved session state exists yet.")
    stop_fetch.add_argument("--session-id", default=None, help="Session ID if no saved session state exists yet.")
    stop_fetch.add_argument("--remote-stop", "--remote-camera-stop", dest="remote_camera_stop", default=REMOTE_CAMERA_STOP)
    stop_fetch.add_argument("--ignore-stop-errors", action="store_true", default=False)
    stop_fetch.add_argument("--keep-source-files", action="store_true", help="Keep remote source video files after fetch.")
    stop_fetch.add_argument("--skip-conversion", action="store_true", help="Stop and fetch without local mp4 conversion.")

    def do_stop_fetch(args):
        state = load_or_reconstruct_state(args)
        stop_result = stop_camera(args, state)
        if stop_result != 0:
            return stop_result
        if not args.dry_run:
            time.sleep(2.0)
        fetch_camera(args, state)
        return 0

    stop_fetch.set_defaults(func=do_stop_fetch)

    status = sub.add_parser("status", parents=[common], help="Check whether camera acquisition is running.")
    status.add_argument("--remote-start", "--remote-camera-start", dest="remote_camera_start", default=REMOTE_CAMERA_START)
    status.set_defaults(func=status_camera)

    preflight = sub.add_parser("preflight", parents=[common], help="Check local tools and remote camera readiness.")
    preflight.add_argument("--remote-repo", "--remote-camera-repo", dest="remote_camera_repo", default=REMOTE_CAMERA_REPO)
    preflight.add_argument("--remote-start", "--remote-camera-start", dest="remote_camera_start", default=REMOTE_CAMERA_START)
    preflight.add_argument("--remote-stop", "--remote-camera-stop", dest="remote_camera_stop", default=REMOTE_CAMERA_STOP)
    preflight.set_defaults(func=preflight_camera)

    last = sub.add_parser("last-state", parents=[common], help="Print the saved camera session state.")
    last.set_defaults(func=print_last_state)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    result = args.func(args)
    return int(result) if isinstance(result, int) else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except CameraControlError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(exc.exit_code)
