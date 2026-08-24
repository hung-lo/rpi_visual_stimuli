from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from .metadata import atomic_write_json, update_session_metadata


SESSION_OUTPUT_SCHEMA_VERSION = 2
EVENT_LOG_SCHEMA_VERSION = 1
PLANNED_SEQUENCE_SCHEMA_VERSION = 1
STIMULUS_MANIFEST_SCHEMA_VERSION = 1


def resolve_session_status(
    *,
    visual_protocol_completed: bool,
    camera_enabled: bool,
    camera_left_running: bool = False,
    camera_data_secured: Optional[bool] = None,
    camera_cleanup_error: Optional[str] = None,
    video_pending: bool = False,
    interrupted: bool = False,
    primary_exception: Optional[BaseException] = None,
    other_cleanup_error: Optional[str] = None,
) -> str:
    if interrupted:
        return "interrupted"
    if primary_exception is not None:
        return "failed"
    if camera_enabled and camera_cleanup_error:
        return "protocol_complete_camera_cleanup_failed" if visual_protocol_completed else "failed"
    if other_cleanup_error:
        return "cleanup_failed"
    if camera_enabled and camera_left_running:
        return "stimulus_complete_camera_left_running"
    if visual_protocol_completed:
        if not camera_enabled or camera_data_secured is True:
            return "complete"
        if video_pending:
            return "protocol_complete_video_pending"
        return "incomplete"
    return "incomplete"


def session_status_exit_code(status: str) -> int:
    if status == "interrupted":
        return 130
    if status in {"complete", "stimulus_complete_camera_left_running"}:
        return 0
    return 1


def _relative_path(session_root: Path, path: Optional[Path]) -> Optional[str]:
    if path is None:
        return None
    try:
        return str(path.relative_to(session_root))
    except ValueError:
        return str(path)


def build_session_manifest(
    session,
    *,
    protocol: str,
    status: str,
    camera_enabled: bool,
) -> dict[str, Any]:
    video_manifest_path = session.video_directory / "video_manifest.json"
    return {
        "session_id": session.session_id,
        "mouse_id": session.mouse_id,
        "protocol": protocol,
        "session_output_schema_version": SESSION_OUTPUT_SCHEMA_VERSION,
        "event_log_schema_version": EVENT_LOG_SCHEMA_VERSION,
        "planned_sequence_schema_version": PLANNED_SEQUENCE_SCHEMA_VERSION,
        "stimulus_manifest_schema_version": STIMULUS_MANIFEST_SCHEMA_VERSION,
        "status": status,
        "files": {
            "metadata": _relative_path(session.session_root, session.metadata_path),
            "planned_sequence": _relative_path(session.session_root, session.planned_sequence_path),
            "event_log": _relative_path(session.session_root, session.event_log_path),
            "stimulus_manifest": _relative_path(session.session_root, session.stimulus_manifest_path),
            "video_manifest": (
                _relative_path(session.session_root, video_manifest_path)
                if camera_enabled and video_manifest_path.exists()
                else None
            ),
        },
    }


def write_session_manifest(
    session,
    *,
    protocol: str,
    status: str,
    camera_enabled: bool,
) -> dict[str, Any]:
    payload = build_session_manifest(
        session,
        protocol=protocol,
        status=status,
        camera_enabled=camera_enabled,
    )
    atomic_write_json(session.session_manifest_path, payload)
    return payload


def write_final_session_status(
    session,
    *,
    protocol: str,
    status: str,
    camera_enabled: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Persist one resolved final status consistently in both session outputs."""
    metadata = update_session_metadata(session.metadata_path, session_status=status)
    manifest = write_session_manifest(
        session,
        protocol=protocol,
        status=status,
        camera_enabled=camera_enabled,
    )
    return metadata, manifest
