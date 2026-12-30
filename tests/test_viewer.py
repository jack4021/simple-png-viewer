from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from viewer import PngViewer, default_config, load_config, load_png_with_metadata


class FakeVariable:
    def __init__(self, value: object) -> None:
        self.value = value

    def get(self) -> object:
        return self.value

    def set(self, value: object) -> None:
        self.value = value


class ConfigTests(unittest.TestCase):
    def test_invalid_utf8_falls_back_to_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config_file = Path(directory) / "config.yaml"
            config_file.write_bytes(b'default_folder: "\xff"\n')
            stderr = io.StringIO()

            with redirect_stderr(stderr):
                config = load_config(config_file)

            self.assertEqual(config, default_config())
            self.assertIn("cannot read config", stderr.getvalue())


class SortMenuTests(unittest.TestCase):
    def make_viewer(
        self,
        selected_sort: str = "",
        reverse: bool = False,
        sort_applied: bool = False,
    ) -> PngViewer:
        # Exercise the callback without creating a Tk window.
        viewer = PngViewer.__new__(PngViewer)
        viewer.sort_var = FakeVariable(selected_sort)
        viewer.reverse_var = FakeVariable(reverse)
        viewer.sort_by = "name"
        viewer.reverse_order = False
        viewer.sort_applied = sort_applied
        viewer.allow_config_save = True
        viewer.paths = [Path("b.png"), Path("a.png")]
        viewer.index = 0
        viewer.config = default_config()
        viewer.config_file = Path("config.yaml")
        viewer._shuffle_remaining = [1]
        viewer._update_title = lambda: None
        return viewer

    def test_first_selection_sorts_argument_ordered_paths(self) -> None:
        viewer = self.make_viewer()

        with patch("viewer.save_config") as save:
            viewer._on_sort_changed()

        self.assertEqual([path.name for path in viewer.paths], ["a.png", "b.png"])
        self.assertEqual(viewer.index, 1)
        self.assertEqual(viewer.sort_var.get(), "name")
        self.assertEqual(viewer._shuffle_remaining, [])
        save.assert_called_once_with(viewer.config_file, viewer.config)

    def test_saved_criterion_sorts_argument_ordered_paths(self) -> None:
        # Explicit file lists start in argument order, so picking the sort
        # criterion already saved in config.yaml must still sort the list.
        viewer = self.make_viewer(selected_sort="name")

        with patch("viewer.save_config") as save:
            viewer._on_sort_changed()

        self.assertEqual([path.name for path in viewer.paths], ["a.png", "b.png"])
        self.assertEqual(viewer.index, 1)
        self.assertTrue(viewer.sort_applied)
        save.assert_called_once_with(viewer.config_file, viewer.config)

    def test_repeating_the_applied_sort_is_a_no_op(self) -> None:
        viewer = self.make_viewer(selected_sort="name", sort_applied=True)

        with patch("viewer.save_config") as save:
            viewer._on_sort_changed()

        self.assertEqual([path.name for path in viewer.paths], ["b.png", "a.png"])
        save.assert_not_called()

    def test_reverse_can_be_selected_before_a_sort_option(self) -> None:
        viewer = self.make_viewer(reverse=True)

        with patch("viewer.save_config"):
            viewer._on_sort_changed()

        self.assertEqual([path.name for path in viewer.paths], ["b.png", "a.png"])
        self.assertEqual(viewer.index, 0)
        self.assertEqual(viewer.sort_var.get(), "name")
        self.assertTrue(viewer.reverse_order)
        self.assertTrue(viewer.config["sort"]["reverse"])


class ImageLoadingTests(unittest.TestCase):
    def save_gray16(
        self,
        path: Path,
        pixels: list[int],
        transparency: int | None = None,
    ) -> None:
        with Image.new("I;16", (len(pixels), 1)) as image:
            image.putdata(pixels)
            if transparency is not None:
                image.info["transparency"] = transparency
            image.save(path)

    def test_gray16_is_reduced_to_8_bit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "gray16.png"
            self.save_gray16(path, [0, 65535])

            image, _embedded = load_png_with_metadata(path)
            self.addCleanup(image.close)

            self.assertEqual(image.mode, "L")
            self.assertEqual(
                [image.getpixel((0, 0)), image.getpixel((1, 0))],
                [0, 255],
            )

    def test_transparent_gray16_preserves_alpha(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "gray16-transparent.png"
            self.save_gray16(path, [0, 256, 65535], transparency=256)

            image, _embedded = load_png_with_metadata(path)
            self.addCleanup(image.close)

            # RGBA, not LA: Tk's PhotoImage drops the alpha of an LA image.
            self.assertEqual(image.mode, "RGBA")
            self.assertEqual(
                [image.getpixel((x, 0))[3] for x in range(3)],
                [255, 0, 255],
            )
            self.assertEqual(image.getpixel((0, 0)), (0, 0, 0, 255))
            self.assertEqual(image.getpixel((2, 0)), (255, 255, 255, 255))


if __name__ == "__main__":
    unittest.main()
