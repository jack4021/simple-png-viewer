from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from viewer import (
    ViewerError,
    collect_folder_images,
    collect_image_files,
    sort_images,
)


class ImageCollectionTests(unittest.TestCase):
    def test_single_png_is_returned_without_siblings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            selected = folder / "selected.PnG"
            selected.write_bytes(b"selected")
            (folder / "sibling.png").write_bytes(b"sibling")

            paths, index = collect_folder_images(str(selected))

            self.assertEqual(paths, [selected.resolve()])
            self.assertEqual(index, 0)

    def test_folder_filters_sorts_and_does_not_recurse(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / "b.png").write_bytes(b"b")
            (folder / "A.PNG").write_bytes(b"a")
            (folder / "notes.txt").write_bytes(b"notes")
            subfolder = folder / "nested"
            subfolder.mkdir()
            (subfolder / "nested.png").write_bytes(b"nested")

            paths, index = collect_folder_images(str(folder))

            self.assertEqual([path.name for path in paths], ["A.PNG", "b.png"])
            self.assertEqual(index, 0)

    def test_multiple_files_keep_argument_order(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            first = folder / "first.png"
            second = folder / "second.PNG"
            first.write_bytes(b"first")
            second.write_bytes(b"second")

            paths = collect_image_files([str(second), str(first)])

            self.assertEqual(paths, [second.resolve(), first.resolve()])

    def test_invalid_collection_inputs_raise_viewer_errors(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            text_file = folder / "notes.txt"
            text_file.write_text("notes", encoding="utf-8")
            empty_folder = folder / "empty"
            empty_folder.mkdir()

            cases = (
                (lambda: collect_folder_images(str(folder / "missing.png")), "path not found"),
                (lambda: collect_folder_images(str(text_file)), "not a PNG file"),
                (lambda: collect_folder_images(str(empty_folder)), "no PNG files"),
                (lambda: collect_image_files([str(text_file)]), "not a PNG file"),
                (lambda: collect_image_files([str(folder)]), "not a PNG file"),
                (lambda: collect_image_files([str(folder / "missing.png")]), "path not found"),
            )
            for collect, message in cases:
                with self.subTest(message=message):
                    with self.assertRaisesRegex(ViewerError, message):
                        collect()


class SortImagesTests(unittest.TestCase):
    def test_name_sort_is_case_insensitive_and_deterministic(self) -> None:
        paths = [Path(name) for name in ("b.png", "a.PNG", "B.PNG", "A.png")]

        ordered = sort_images(paths)

        self.assertEqual(
            [path.name for path in ordered],
            ["A.png", "a.PNG", "B.PNG", "b.png"],
        )
        self.assertEqual(
            [path.name for path in sort_images(paths, reverse=True)],
            ["b.png", "B.PNG", "a.PNG", "A.png"],
        )

    @patch("viewer.Path.stat", autospec=True)
    def test_metadata_sorts_and_tie_breakers(self, mock_stat) -> None:
        stats = {
            "a.png": SimpleNamespace(st_ctime=30, st_mtime=20, st_size=10),
            "b.png": SimpleNamespace(st_ctime=10, st_mtime=30, st_size=10),
            "c.png": SimpleNamespace(st_ctime=20, st_mtime=10, st_size=5),
        }
        mock_stat.side_effect = lambda path: stats[path.name]
        paths = [Path("b.png"), Path("a.png"), Path("c.png")]
        cases = (
            ("created", ["b.png", "c.png", "a.png"], ["a.png", "c.png", "b.png"]),
            ("modified", ["c.png", "a.png", "b.png"], ["b.png", "a.png", "c.png"]),
            ("size", ["c.png", "a.png", "b.png"], ["a.png", "b.png", "c.png"]),
        )

        for sort_by, ascending, descending in cases:
            with self.subTest(sort_by=sort_by, reverse=False):
                ordered = sort_images(paths, sort_by=sort_by)
                self.assertEqual([path.name for path in ordered], ascending)
            with self.subTest(sort_by=sort_by, reverse=True):
                ordered = sort_images(paths, sort_by=sort_by, reverse=True)
                self.assertEqual([path.name for path in ordered], descending)

    @patch("viewer.Path.stat", autospec=True)
    def test_unreadable_metadata_sorts_consistently(self, mock_stat) -> None:
        stats = {
            "a.png": SimpleNamespace(st_ctime=20, st_mtime=20, st_size=20),
            "c.png": SimpleNamespace(st_ctime=10, st_mtime=10, st_size=10),
        }

        def get_stat(path: Path) -> SimpleNamespace:
            if path.name == "missing.png":
                raise OSError("unavailable")
            return stats[path.name]

        mock_stat.side_effect = get_stat
        paths = [Path("a.png"), Path("missing.png"), Path("c.png")]

        ascending = sort_images(paths, sort_by="modified")
        descending = sort_images(paths, sort_by="modified", reverse=True)

        self.assertEqual(
            [path.name for path in ascending], ["missing.png", "c.png", "a.png"]
        )
        self.assertEqual(
            [path.name for path in descending], ["a.png", "c.png", "missing.png"]
        )

    def test_unknown_sort_order_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "unknown sort order"):
            sort_images([], sort_by="unknown")


if __name__ == "__main__":
    unittest.main()
