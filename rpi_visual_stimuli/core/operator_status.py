from __future__ import annotations

from typing import Callable, Optional

from .duration import estimated_local_completion
from .progress import StatusReporter, format_clock_seconds


def camera_recording_elapsed_sec(
    confirmed_monotonic_ns: Optional[int],
    *,
    stop_confirmed_monotonic_ns: Optional[int] = None,
    now_monotonic_ns: Optional[int] = None,
) -> Optional[float]:
    if confirmed_monotonic_ns is None:
        return None
    end_ns = stop_confirmed_monotonic_ns
    if end_ns is None:
        end_ns = now_monotonic_ns
    if end_ns is None:
        return None
    return max(0.0, (int(end_ns) - int(confirmed_monotonic_ns)) / 1_000_000_000.0)


def camera_rec_label(
    camera_enabled: bool,
    confirmed_monotonic_ns: Optional[int],
    *,
    stop_confirmed_monotonic_ns: Optional[int] = None,
    now_monotonic_ns: Optional[int] = None,
) -> str:
    if not camera_enabled:
        return "CAM OFF"
    elapsed = camera_recording_elapsed_sec(
        confirmed_monotonic_ns,
        stop_confirmed_monotonic_ns=stop_confirmed_monotonic_ns,
        now_monotonic_ns=now_monotonic_ns,
    )
    return f"REC {format_clock_seconds(elapsed or 0.0)}"


def make_task_status_formatter(
    *,
    total_count: int,
    camera_enabled: bool,
    confirmed_ns_fn: Callable[[], Optional[int]],
    stop_ns_fn: Callable[[], Optional[int]],
    now_ns_fn: Callable[[], int],
) -> Callable[[str, int, str, float, float], str]:
    def formatter(_line: str, current_index: int, current_condition: str, _elapsed: float, remaining: float) -> str:
        rec = camera_rec_label(
            camera_enabled,
            confirmed_ns_fn(),
            stop_confirmed_monotonic_ns=stop_ns_fn(),
            now_monotonic_ns=now_ns_fn(),
        )
        if current_condition == "final_gray":
            return f"{rec} | FINAL GRAY | planned {format_clock_seconds(remaining)}"
        fraction = 100.0 if total_count <= 0 else min(100.0, max(0.0, 100.0 * current_index / total_count))
        finish = estimated_local_completion(max(0.0, remaining)).strftime("%H:%M:%S")
        return (
            f"{rec} | TASK {current_index}/{total_count} ({fraction:.1f}%) | "
            f"{current_condition} | planned remaining {format_clock_seconds(remaining)} | finish ~{finish}"
        )

    return formatter


def make_baseline_status_callback(
    reporter: StatusReporter,
    *,
    confirmed_ns_fn: Callable[[], Optional[int]],
    stop_ns_fn: Callable[[], Optional[int]],
    now_ns_fn: Callable[[], int],
) -> Callable[[dict[str, object]], None]:
    def callback(snapshot: dict[str, object]) -> None:
        rec = camera_rec_label(
            True,
            confirmed_ns_fn(),
            stop_confirmed_monotonic_ns=stop_ns_fn(),
            now_monotonic_ns=now_ns_fn(),
        )
        gray_remaining = float(snapshot["gray_remaining_sec"])
        if bool(snapshot.get("override_requested")) and gray_remaining > 0.0:
            message = f"{rec} | PRE override requested | gray {format_clock_seconds(gray_remaining)} remaining"
        else:
            gray_state = "gray satisfied" if gray_remaining <= 0.0 else f"gray {format_clock_seconds(gray_remaining)} remaining"
            message = (
                f"{rec} | PRE {format_clock_seconds(float(snapshot['baseline_remaining_sec']))} remaining | "
                f"{gray_state}"
            )
        reporter.update(message, phase="PRE", force=bool(snapshot.get("override_requested")))

    return callback


def format_cleanup_status(stage: str, elapsed_sec: Optional[float] = None) -> str:
    if stage == "camera_stop_confirmed":
        if elapsed_sec is None:
            return "REC stopped | camera stop confirmed"
        return f"REC stopped {format_clock_seconds(elapsed_sec)} | camera stop confirmed"
    if stage == "raw_transfer_started":
        return "VIDEO | transferring/verifying raw..."
    if stage == "conversion_started":
        return "VIDEO | converting/verifying MP4..."
    if stage == "camera_data_secured":
        return "VIDEO | camera data secured"
    return stage
