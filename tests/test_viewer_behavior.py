from __future__ import annotations

import io
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

from viewer import PngViewer, default_config


class FakeVariable:
    def __init__(self, value: object) -> None:
        self.value = value

    def get(self) -> object:
        return self.value

    def set(self, value: object) -> None:
        self.value = value


class ShowTests(unittest.TestCase):
    def make_viewer(self) -> PngViewer:
        viewer = PngViewer.__new__(PngViewer)
        viewer.paths = [Path("a.png"), Path("b.png"), Path("c.png")]
        viewer.index = 0
        viewer.source = None
        viewer.photo = None
        viewer.error = None
        viewer.canvas = Mock()
        viewer.image_item = 1
        viewer.metadata_bg = 2
        viewer.metadata_item = 3
        viewer.metadata_base = ["old"]
        viewer.metadata_fields = ["old"]
        viewer._cancel_resize_job = Mock()
        viewer._render = Mock()
        return viewer

    def test_show_wraps_indices_and_replaces_the_source(self) -> None:
        viewer = self.make_viewer()
        loaded_images: list[Image.Image] = []

        def load_image(_path: Path):
            image = Image.new("RGB", (2, 3))
            loaded_images.append(image)
            self.addCleanup(image.close)
            return image, [("Title", "Example")]

        with patch("viewer.load_png_with_metadata", side_effect=load_image) as load:
            viewer._show(3)
            self.assertEqual(viewer.index, 0)
            first_source = viewer.source

            viewer._show(-1)

            self.assertEqual(viewer.index, 2)
            self.assertIsNot(viewer.source, first_source)
            self.assertIs(viewer.source, loaded_images[1])
            self.assertEqual(
                [call.args[0] for call in load.call_args_list],
                [Path("a.png"), Path("c.png")],
            )
            self.assertEqual(viewer.metadata_fields, ["Title: Example"])
            self.assertIsNone(viewer.error)
            self.assertEqual(viewer._render.call_count, 2)

    def test_unreadable_image_sets_an_error_without_raising(self) -> None:
        viewer = self.make_viewer()
        stderr = io.StringIO()

        with patch("viewer.load_png_with_metadata", side_effect=OSError("broken")):
            with redirect_stderr(stderr):
                viewer._show(1)

        self.assertEqual(viewer.index, 1)
        self.assertIsNone(viewer.source)
        self.assertEqual(viewer.error, "broken")
        self.assertEqual(viewer.metadata_base, [])
        self.assertEqual(viewer.metadata_fields, [])
        self.assertIn("cannot open b.png: broken", stderr.getvalue())
        viewer._render.assert_called_once_with()


class SlideshowTests(unittest.TestCase):
    def test_shuffled_pass_visits_each_other_image_once(self) -> None:
        viewer = PngViewer.__new__(PngViewer)
        viewer.paths = [Path(f"{index}.png") for index in range(4)]
        viewer.index = 0
        viewer._shuffle_remaining = []

        first_pass = [viewer._next_shuffled_index() for _ in range(3)]
        next_pass_index = viewer._next_shuffled_index()

        self.assertCountEqual(first_pass, [1, 2, 3])
        self.assertIn(next_pass_index, [1, 2, 3])
        self.assertNotIn(0, first_pass + [next_pass_index])

    def test_single_image_shuffle_stays_on_that_image(self) -> None:
        viewer = PngViewer.__new__(PngViewer)
        viewer.paths = [Path("only.png")]
        viewer.index = 0
        viewer._shuffle_remaining = []

        self.assertEqual(viewer._next_shuffled_index(), 0)

    def test_schedule_replaces_timer_and_pause_cancels_it(self) -> None:
        viewer = PngViewer.__new__(PngViewer)
        viewer.root = Mock()
        viewer.root.after.return_value = "new-job"
        viewer._slideshow_job = "old-job"
        viewer.slideshow_playing = True
        viewer.slideshow_interval = 1.5
        viewer._update_slideshow_menu = Mock()

        viewer._schedule_slideshow()

        viewer.root.after_cancel.assert_called_once_with("old-job")
        viewer.root.after.assert_called_once_with(1500, viewer._advance_slideshow)
        self.assertEqual(viewer._slideshow_job, "new-job")

        viewer.pause_slideshow()

        self.assertFalse(viewer.slideshow_playing)
        self.assertIsNone(viewer._slideshow_job)
        viewer.root.after_cancel.assert_called_with("new-job")
        viewer._update_slideshow_menu.assert_called_once_with()

    def test_start_resets_shuffle_and_does_not_start_twice(self) -> None:
        viewer = PngViewer.__new__(PngViewer)
        viewer.slideshow_playing = False
        viewer._shuffle_remaining = [1, 2]
        viewer._update_slideshow_menu = Mock()
        viewer._schedule_slideshow = Mock()

        viewer.start_slideshow()
        viewer.start_slideshow()

        self.assertTrue(viewer.slideshow_playing)
        self.assertEqual(viewer._shuffle_remaining, [])
        viewer._update_slideshow_menu.assert_called_once_with()
        viewer._schedule_slideshow.assert_called_once_with()

    def test_advance_uses_shuffle_and_reschedules(self) -> None:
        viewer = PngViewer.__new__(PngViewer)
        viewer.slideshow_playing = True
        viewer.shuffle_slideshow = True
        viewer._slideshow_job = "finished-job"
        viewer._next_shuffled_index = Mock(return_value=2)
        viewer._show = Mock()
        viewer._schedule_slideshow = Mock()

        viewer._advance_slideshow()

        self.assertIsNone(viewer._slideshow_job)
        viewer._show.assert_called_once_with(2)
        viewer._schedule_slideshow.assert_called_once_with()

    def test_manual_step_updates_shuffle_and_reschedules(self) -> None:
        viewer = PngViewer.__new__(PngViewer)
        viewer.paths = [Path("a.png"), Path("b.png"), Path("c.png")]
        viewer.index = 1
        viewer.shuffle_slideshow = True
        viewer._shuffle_remaining = [0, 2]
        viewer.slideshow_playing = True
        viewer._schedule_slideshow = Mock()
        viewer._show = lambda index: setattr(viewer, "index", index % len(viewer.paths))

        viewer.step(1)

        self.assertEqual(viewer.index, 2)
        self.assertEqual(viewer._shuffle_remaining, [0])
        viewer._schedule_slideshow.assert_called_once_with()


class SettingsCallbackTests(unittest.TestCase):
    def make_viewer(self) -> PngViewer:
        viewer = PngViewer.__new__(PngViewer)
        viewer.config = default_config()
        viewer.config_file = Path("unused-config.yaml")
        viewer.allow_config_save = True
        return viewer

    def test_unwritable_config_is_not_overwritten_by_menu_changes(self) -> None:
        viewer = self.make_viewer()
        viewer.allow_config_save = False
        viewer.show_metadata_var = FakeVariable(False)
        viewer.show_metadata = False
        viewer._render = Mock()

        with patch("viewer.save_config") as save:
            viewer.toggle_metadata()

        self.assertTrue(viewer.show_metadata)
        self.assertTrue(viewer.config["view"]["metadata"])
        save.assert_not_called()
        viewer._render.assert_called_once_with()

    def test_metadata_toggle_persists_and_rerenders(self) -> None:
        viewer = self.make_viewer()
        viewer.show_metadata_var = FakeVariable(False)
        viewer.show_metadata = False
        viewer._render = Mock()

        with patch("viewer.save_config") as save:
            viewer.toggle_metadata()

        self.assertTrue(viewer.show_metadata)
        self.assertTrue(viewer.config["view"]["metadata"])
        save.assert_called_once_with(viewer.config_file, viewer.config)
        viewer._render.assert_called_once_with()

    def test_slideshow_speed_persists_and_reschedules(self) -> None:
        viewer = self.make_viewer()
        viewer.slideshow_interval_var = FakeVariable(2.0)
        viewer.slideshow_interval = 1.0
        viewer.slideshow_playing = True
        viewer._schedule_slideshow = Mock()

        with patch("viewer.save_config") as save:
            viewer._on_slideshow_speed_changed()

        self.assertEqual(viewer.slideshow_interval, 2.0)
        self.assertEqual(viewer.config["slideshow"]["interval"], 2)
        save.assert_called_once_with(viewer.config_file, viewer.config)
        viewer._schedule_slideshow.assert_called_once_with()

    def test_invalid_slideshow_speed_is_ignored(self) -> None:
        viewer = self.make_viewer()
        viewer.slideshow_interval_var = FakeVariable(float("nan"))
        viewer.slideshow_interval = 3.0
        viewer.slideshow_playing = True
        viewer._schedule_slideshow = Mock()

        with patch("viewer.save_config") as save:
            viewer._on_slideshow_speed_changed()

        self.assertEqual(viewer.slideshow_interval, 3.0)
        save.assert_not_called()
        viewer._schedule_slideshow.assert_not_called()

    def test_shuffle_toggle_resets_pending_pass_and_persists(self) -> None:
        viewer = self.make_viewer()
        viewer.shuffle_var = FakeVariable(True)
        viewer.shuffle_slideshow = False
        viewer._shuffle_remaining = [1, 2]

        with patch("viewer.save_config") as save:
            viewer._on_slideshow_shuffle_changed()

        self.assertTrue(viewer.shuffle_slideshow)
        self.assertEqual(viewer._shuffle_remaining, [])
        self.assertTrue(viewer.config["slideshow"]["shuffle"])
        save.assert_called_once_with(viewer.config_file, viewer.config)


if __name__ == "__main__":
    unittest.main()
