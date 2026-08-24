from __future__ import annotations

from dataclasses import dataclass, field
import sys
import time
from typing import Callable, Optional, TextIO


STATUS_TTY_INTERVAL_SEC = 1.0
STATUS_NON_TTY_INTERVAL_SEC = 30.0


def format_seconds(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours:d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:d}:{secs:02d}"


def format_clock_seconds(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


class StatusReporter:
    """Throttled operator output; callers decide which safe boundaries to report."""

    def __init__(
        self,
        *,
        stream: Optional[TextIO] = None,
        clock_fn: Callable[[], float] = time.monotonic,
        tty_interval_sec: float = STATUS_TTY_INTERVAL_SEC,
        non_tty_interval_sec: float = STATUS_NON_TTY_INTERVAL_SEC,
    ) -> None:
        self.stream = stream or sys.stdout
        self.clock_fn = clock_fn
        isatty = getattr(self.stream, "isatty", None)
        self.interactive = bool(isatty()) if callable(isatty) else False
        self.interval_sec = tty_interval_sec if self.interactive else non_tty_interval_sec
        self._last_output_monotonic: Optional[float] = None
        self._last_phase: Optional[str] = None
        self._last_line_length = 0
        self._finished = False

    def update(self, message: str, *, phase: Optional[str] = None, force: bool = False) -> bool:
        if self._finished:
            return False
        now = self.clock_fn()
        phase_changed = phase is not None and phase != self._last_phase
        if (
            not force
            and not phase_changed
            and self._last_output_monotonic is not None
            and now - self._last_output_monotonic < self.interval_sec
        ):
            return False
        if self.interactive:
            padding = " " * max(0, self._last_line_length - len(message))
            self.stream.write("\r" + message + padding)
            self._last_line_length = len(message)
        else:
            self.stream.write(message + "\n")
        self.stream.flush()
        self._last_output_monotonic = now
        if phase is not None:
            self._last_phase = phase
        return True

    def finish(self) -> None:
        if self._finished:
            return
        if self.interactive:
            self.stream.write("\n")
            self.stream.flush()
        self._finished = True


def render_progress_line(
    *,
    current_index: int,
    total_count: int,
    current_condition: str,
    elapsed_seconds: float,
    remaining_seconds: float,
    bar_width: int = 20,
) -> str:
    if total_count <= 0:
        fraction = 1.0
    else:
        fraction = min(1.0, max(0.0, current_index / total_count))
    completed_width = int(round(fraction * bar_width))
    completed_width = min(bar_width, max(0, completed_width))
    bar = "#" * completed_width + "-" * (bar_width - completed_width)
    remaining = max(0.0, remaining_seconds)
    return (
        f"[{bar}] "
        f"{current_index}/{total_count} "
        f"{fraction * 100:5.1f}% "
        f"{current_condition} "
        f"elapsed {format_seconds(elapsed_seconds)} "
        f"ETA {format_seconds(remaining)}"
    )


@dataclass
class ProgressReporter:
    total_count: int
    bar_width: int = 20
    stream: Optional[TextIO] = None
    _last_line_length: int = field(default=0, init=False)
    _finished: bool = field(default=False, init=False)
    _interactive: bool = field(default=False, init=False)
    status_reporter: Optional[StatusReporter] = None
    status_formatter: Optional[Callable[[str, int, str, float, float], str]] = None

    def __post_init__(self) -> None:
        if self.stream is None:
            self.stream = sys.stdout
        isatty = getattr(self.stream, "isatty", None)
        self._interactive = bool(isatty()) if callable(isatty) else False

    def update(
        self,
        *,
        current_index: int,
        current_condition: str,
        elapsed_seconds: float,
        remaining_seconds: float,
    ) -> None:
        line = render_progress_line(
            current_index=current_index,
            total_count=self.total_count,
            current_condition=current_condition,
            elapsed_seconds=elapsed_seconds,
            remaining_seconds=remaining_seconds,
            bar_width=self.bar_width,
        )
        if self.status_formatter is not None:
            line = self.status_formatter(line, current_index, current_condition, elapsed_seconds, remaining_seconds)
        if self.status_reporter is not None:
            phase = current_condition.split("=", 1)[0]
            self.status_reporter.update(line, phase=phase)
            return
        if self._interactive:
            padding = " " * max(0, self._last_line_length - len(line))
            self.stream.write("\r" + line + padding)
            self.stream.flush()
            self._last_line_length = len(line)
            return
        self.stream.write(line + "\n")
        self.stream.flush()

    def finish(self) -> None:
        if self._finished:
            return
        if self.status_reporter is not None:
            self.status_reporter.finish()
            self._finished = True
            return
        if self._interactive:
            self.stream.write("\n")
            self.stream.flush()
        self._finished = True
