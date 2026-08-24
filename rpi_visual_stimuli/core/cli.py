from __future__ import annotations

import argparse
import math
from pathlib import Path
from typing import Callable, Optional, Tuple

from .config import default_system_config_path
from .session import validate_mouse_id


InputFn = Callable[[str], str]


def build_common_parser(description: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=description)
    camera_group = parser.add_mutually_exclusive_group()
    camera_group.add_argument("--camera", action="store_true", help="Enable face-camera recording without asking.")
    camera_group.add_argument("--no-camera", action="store_true", help="Disable face-camera recording without asking.")
    parser.add_argument("--mouse-id", default=None, help="Mouse ID; if omitted, prompt interactively.")
    parser.add_argument("--session-notes", default=None, help="Optional session notes; if omitted, prompt interactively.")
    parser.add_argument(
        "--system-config",
        default=str(default_system_config_path()),
        help="Path to the shared system configuration JSON.",
    )
    parser.add_argument("--preview-only", action="store_true", help="Build previews and plan the session without using RPG or camera.")
    parser.add_argument("--build-cache-only", action="store_true", help="Build and validate the persistent cache, then exit.")
    parser.add_argument("--dry-run", action="store_true", help="Validate prompts and planned actions without hardware side effects.")
    parser.add_argument("--test", action="store_true", help="Use the short hardware-test protocol settings.")
    return parser


def _read_response(prompt: str, input_fn: InputFn) -> str:
    try:
        try:
            response = input_fn(prompt)
        except TypeError:
            # Small test injectors sometimes expose iterator.__next__ directly.
            response = input_fn()  # type: ignore[call-arg]
    except (EOFError, StopIteration) as exc:
        raise EOFError("unexpected end of input while waiting for operator input") from exc
    if response is None:
        raise EOFError("unexpected end of input while waiting for operator input")
    return str(response).strip()


def prompt_required_text(prompt: str, *, input_fn: InputFn = input) -> str:
    while True:
        response = _read_response(prompt, input_fn)
        if response:
            return response
        print("Input is required; please enter a non-empty value.")


def prompt_optional_text(
    prompt: str,
    *,
    input_fn: InputFn = input,
    default: Optional[str] = None,
) -> str:
    response = _read_response(prompt, input_fn)
    return response if response else (default or "")


def prompt_text(prompt: str, *, input_fn: InputFn = input, default: Optional[str] = None) -> str:
    """Backward-compatible alias for an optional text prompt."""
    return prompt_optional_text(prompt, input_fn=input_fn, default=default)


def prompt_yes_no(prompt: str, *, default_yes: bool = True, input_fn: InputFn = input) -> bool:
    suffix = "[Y/n]" if default_yes else "[y/N]"
    while True:
        response = _read_response(f"{prompt} {suffix}: ", input_fn).lower()
        if not response:
            return default_yes
        if response in {"y", "yes"}:
            return True
        if response in {"n", "no"}:
            return False
        print("Invalid response; please answer y/yes or n/no.")


def prompt_int(
    prompt: str,
    *,
    default: int,
    minimum: Optional[int] = None,
    maximum: Optional[int] = None,
    input_fn: InputFn = input,
) -> int:
    _validate_numeric_bounds(default, minimum, maximum)
    while True:
        response = _read_response(f"{prompt} [{default}]: ", input_fn)
        if not response:
            return default
        try:
            value = int(response)
        except ValueError:
            print("Invalid integer; please try again.")
            continue
        if not _within_bounds(value, minimum, maximum):
            print(_range_message(minimum, maximum))
            continue
        return value


def prompt_float(
    prompt: str,
    *,
    default: float,
    minimum: Optional[float] = None,
    maximum: Optional[float] = None,
    input_fn: InputFn = input,
) -> float:
    _validate_numeric_bounds(default, minimum, maximum)
    while True:
        response = _read_response(f"{prompt} [{default}]: ", input_fn)
        if not response:
            return default
        try:
            value = float(response)
        except ValueError:
            print("Invalid number; please try again.")
            continue
        if not math.isfinite(value):
            print("Invalid number; NaN and infinity are not allowed.")
            continue
        if not _within_bounds(value, minimum, maximum):
            print(_range_message(minimum, maximum))
            continue
        return value


def prompt_choice(
    prompt: str,
    *,
    choices: tuple[str, ...],
    default: Optional[str] = None,
    input_fn: InputFn = input,
) -> str:
    normalized = tuple(choice.strip().lower() for choice in choices)
    if default is not None and default.lower() not in normalized:
        raise ValueError("default must be one of the provided choices")
    hint = "/".join(
        choice.upper() if default is not None and choice == default.lower() else choice
        for choice in normalized
    )
    while True:
        response = _read_response(f"{prompt} [{hint}]: ", input_fn).lower()
        if not response:
            if default is None:
                print(f"A choice is required; choose one of: {', '.join(normalized)}.")
                continue
            return default.lower()
        if response in normalized:
            return response
        print(f"Invalid choice; please choose one of: {', '.join(normalized)}.")


def _validate_numeric_bounds(value, minimum, maximum) -> None:
    if minimum is not None and maximum is not None and minimum > maximum:
        raise ValueError("minimum cannot be greater than maximum")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("numeric defaults must be finite")
    if not _within_bounds(value, minimum, maximum):
        raise ValueError("numeric default is outside the requested range")


def _within_bounds(value, minimum, maximum) -> bool:
    return (minimum is None or value >= minimum) and (maximum is None or value <= maximum)


def _range_message(minimum, maximum) -> str:
    if minimum is not None and maximum is not None:
        return f"Value must be between {minimum} and {maximum}; please try again."
    if minimum is not None:
        return f"Value must be at least {minimum}; please try again."
    return f"Value must be at most {maximum}; please try again."


def resolve_identity(args: argparse.Namespace, *, input_fn: InputFn = input) -> Tuple[str, str]:
    supplied_mouse_id = getattr(args, "mouse_id", None)
    if supplied_mouse_id is not None:
        mouse_id_raw = supplied_mouse_id
        validate_mouse_id(mouse_id_raw)
    else:
        while True:
            mouse_id_raw = prompt_required_text("Mouse ID: ", input_fn=input_fn)
            try:
                validate_mouse_id(mouse_id_raw)
            except ValueError as exc:
                print(f"Invalid Mouse ID: {exc}; please try again.")
                continue
    session_notes = (
        getattr(args, "session_notes", None)
        if getattr(args, "session_notes", None) is not None
        else prompt_optional_text("Session notes, optional: ", input_fn=input_fn)
    )
    return mouse_id_raw, session_notes


def resolve_camera_enabled(args: argparse.Namespace, *, input_fn: InputFn = input) -> bool:
    if args.camera:
        return True
    if args.no_camera:
        return False
    return prompt_yes_no("Record face camera?", default_yes=True, input_fn=input_fn)


def ensure_existing_path(path_text: str) -> Path:
    path = Path(path_text)
    if not path.exists():
        raise FileNotFoundError(path)
    return path
