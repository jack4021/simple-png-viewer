from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

import yaml

from viewer import (
    default_config,
    is_valid_slideshow_interval,
    is_valid_web_pin,
    load_config,
    save_config,
)


class ConfigLoadingTests(unittest.TestCase):
    def load_text(self, text: str) -> dict:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(text, encoding="utf-8")
            with redirect_stderr(io.StringIO()):
                return load_config(path)

    def test_missing_and_empty_files_use_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            self.assertEqual(load_config(path), default_config())

            path.write_text("", encoding="utf-8")
            self.assertEqual(load_config(path), default_config())

    def test_malformed_and_non_mapping_yaml_use_defaults(self) -> None:
        for text in ("sort: [\n", "- one\n- two\n"):
            with self.subTest(text=text):
                self.assertEqual(self.load_text(text), default_config())

    def test_partial_config_receives_missing_defaults(self) -> None:
        config = self.load_text(yaml.safe_dump({"sort": {"by": "size"}}))

        expected = default_config()
        expected["sort"]["by"] = "size"
        self.assertEqual(config, expected)

    def test_valid_values_and_unknown_keys_are_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            data = {
                "default_folder": str(Path(directory).resolve()),
                "sort": {"by": "created", "reverse": True},
                "view": {"metadata": True},
                "slideshow": {"interval": 1.5, "shuffle": True},
                "web": {"pin": "012345"},
                "future": {"enabled": True, "values": [1, 2]},
            }
            path = Path(directory) / "config.yaml"
            path.write_text(yaml.safe_dump(data), encoding="utf-8")

            self.assertEqual(load_config(path), data)

    def test_invalid_values_are_replaced_without_dropping_unknown_keys(self) -> None:
        data = {
            "default_folder": "relative/folder",
            "sort": {"by": "unknown", "reverse": "false", "future": 7},
            "view": {"metadata": "yes"},
            "slideshow": {"interval": 0, "shuffle": 1},
            "web": {"pin": "12ab", "future": 9},
            "future": {"enabled": True},
        }

        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(yaml.safe_dump(data), encoding="utf-8")
            with redirect_stderr(stderr):
                config = load_config(path)

        expected = default_config()
        expected["sort"]["future"] = 7
        expected["web"]["future"] = 9
        expected["future"] = {"enabled": True}
        self.assertEqual(config, expected)
        self.assertIn("web.pin", stderr.getvalue())

    def test_default_config_returns_independent_nested_values(self) -> None:
        first = default_config()
        second = default_config()

        first["sort"]["by"] = "size"
        first["view"]["metadata"] = True

        self.assertEqual(second, default_config())
        self.assertNotEqual(first, second)


class WebPinTests(unittest.TestCase):
    def test_valid_pins(self) -> None:
        for value in ("1234", "012345", "987654321012"):
            with self.subTest(value=value):
                self.assertTrue(is_valid_web_pin(value))

    def test_invalid_pins(self) -> None:
        for value in (
            "",
            None,
            1234,
            True,
            "123",
            "1234567890123",
            "12 34",
            "12ab",
            "１２３４",
            "١٢٣٤",
        ):
            with self.subTest(value=value):
                self.assertFalse(is_valid_web_pin(value))


class SlideshowIntervalTests(unittest.TestCase):
    def test_valid_intervals(self) -> None:
        for value in (0.001, 1, 1.5, 86400):
            with self.subTest(value=value):
                self.assertTrue(is_valid_slideshow_interval(value))

    def test_invalid_intervals(self) -> None:
        for value in (
            None,
            "3",
            True,
            False,
            0,
            -1,
            86400.001,
            float("inf"),
            float("-inf"),
            float("nan"),
        ):
            with self.subTest(value=value):
                self.assertFalse(is_valid_slideshow_interval(value))


class ConfigSavingTests(unittest.TestCase):
    def test_save_and_load_round_trip_preserves_settings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            config = default_config()
            config["default_folder"] = str(Path(directory).resolve())
            config["sort"] = {"by": "modified", "reverse": True}
            config["view"]["metadata"] = True
            config["slideshow"] = {"interval": 2.5, "shuffle": True}
            config["web"]["pin"] = "012345"
            config["future"] = {"enabled": True}

            self.assertTrue(save_config(path, config))

            self.assertEqual(load_config(path), config)
            self.assertFalse(path.with_name(path.name + ".tmp").exists())

    def test_save_errors_are_reported_without_raising(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            stderr = io.StringIO()

            with patch("viewer.Path.write_text", side_effect=OSError("disk full")):
                with redirect_stderr(stderr):
                    saved = save_config(path, default_config())

            self.assertFalse(saved)
            self.assertIn("cannot save config", stderr.getvalue())
            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
