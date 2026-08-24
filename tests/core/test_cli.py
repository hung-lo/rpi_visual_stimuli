from __future__ import annotations

import argparse
import unittest

from rpi_visual_stimuli.core.cli import (
    build_common_parser,
    prompt_choice,
    prompt_float,
    prompt_int,
    prompt_optional_text,
    prompt_required_text,
    prompt_yes_no,
    resolve_camera_enabled,
    resolve_identity,
)


class CliTests(unittest.TestCase):
    def test_camera_flags_are_mutually_exclusive(self):
        parser = build_common_parser("demo")
        with self.assertRaises(SystemExit):
            parser.parse_args(["--camera", "--no-camera"])

    def test_interactive_camera_prompt_defaults_to_yes(self):
        parser = build_common_parser("demo")
        args = parser.parse_args([])
        self.assertTrue(resolve_camera_enabled(args, input_fn=lambda _prompt: ""))

    def test_strict_prompts_retry_invalid_values(self):
        values = iter(["", "valid"])
        self.assertEqual(prompt_required_text("ID: ", input_fn=values.__next__), "valid")

        values = iter(["2.9", "abc", "3"])
        self.assertEqual(prompt_int("Count", default=1, minimum=1, maximum=5, input_fn=values.__next__), 3)

        values = iter(["nan", "inf", "0.5"])
        self.assertEqual(prompt_float("Value", default=0.1, minimum=0.0, maximum=1.0, input_fn=values.__next__), 0.5)

        values = iter(["maybe", "yes"])
        self.assertTrue(prompt_yes_no("Continue", input_fn=values.__next__))

        values = iter(["other", "b"])
        self.assertEqual(prompt_choice("Choice", choices=("a", "b"), input_fn=values.__next__), "b")

    def test_optional_text_blank_is_valid_but_eof_is_not(self):
        self.assertEqual(prompt_optional_text("Notes: ", input_fn=lambda _prompt: ""), "")
        with self.assertRaises(EOFError):
            prompt_optional_text("Notes: ", input_fn=iter(()).__next__)

    def test_identity_cli_overrides_bypass_prompts_and_validate(self):
        args = argparse.Namespace(mouse_id="V1_001", session_notes="session note")
        self.assertEqual(resolve_identity(args, input_fn=lambda _prompt: "unexpected"), ("V1_001", "session note"))
        with self.assertRaises(ValueError):
            resolve_identity(argparse.Namespace(mouse_id="!!!", session_notes=None), input_fn=lambda _prompt: "unexpected")

    def test_common_parser_exposes_identity_overrides(self):
        parser = build_common_parser("demo")
        args = parser.parse_args(["--mouse-id", "V1_001", "--session-notes", "notes"])
        self.assertEqual(args.mouse_id, "V1_001")
        self.assertEqual(args.session_notes, "notes")
