from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, PngImagePlugin, UnidentifiedImageError

from viewer import describe_image, format_file_size, load_png_with_metadata


class ImageLoadingTests(unittest.TestCase):
    def test_opaque_png_is_loaded_as_rgb(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "opaque.png"
            with Image.new("RGB", (2, 3), (10, 20, 30)) as image:
                image.save(path)

            loaded, embedded = load_png_with_metadata(path)
            self.addCleanup(loaded.close)

            self.assertEqual(loaded.mode, "RGB")
            self.assertEqual(loaded.size, (2, 3))
            self.assertEqual(loaded.getpixel((0, 0)), (10, 20, 30))
            self.assertEqual(embedded, [])

    def test_rgba_png_preserves_alpha(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "alpha.png"
            with Image.new("RGBA", (1, 1), (10, 20, 30, 40)) as image:
                image.save(path)

            loaded, _embedded = load_png_with_metadata(path)
            self.addCleanup(loaded.close)

            self.assertEqual(loaded.mode, "RGBA")
            self.assertEqual(loaded.getpixel((0, 0)), (10, 20, 30, 40))

    def test_palette_transparency_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "palette.png"
            with Image.new("P", (2, 1)) as image:
                image.putpalette([0, 0, 0, 255, 0, 0] + [0] * 762)
                image.putdata([0, 1])
                image.info["transparency"] = bytes([0, 128])
                image.save(path)

            loaded, embedded = load_png_with_metadata(path)
            self.addCleanup(loaded.close)

            self.assertEqual(loaded.mode, "RGBA")
            self.assertEqual(loaded.getpixel((0, 0)), (0, 0, 0, 0))
            self.assertEqual(loaded.getpixel((1, 0)), (255, 0, 0, 128))
            self.assertIn(("Transparency", "transparent palette"), embedded)

    def test_exif_orientation_is_applied(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "oriented.png"
            exif = Image.Exif()
            exif[0x0112] = 6
            with Image.new("RGB", (2, 1)) as image:
                image.putdata([(255, 0, 0), (0, 0, 255)])
                image.save(path, exif=exif)

            loaded, embedded = load_png_with_metadata(path)
            self.addCleanup(loaded.close)

            self.assertEqual(loaded.size, (1, 2))
            self.assertEqual(loaded.getpixel((0, 0)), (255, 0, 0))
            self.assertEqual(loaded.getpixel((0, 1)), (0, 0, 255))
            self.assertIn(("EXIF Orientation", "6"), embedded)

    def test_text_and_standard_png_metadata_are_extracted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "metadata.png"
            png_info = PngImagePlugin.PngInfo()
            png_info.add_text("Title", "  A title\nwith lines  ")
            with Image.new("RGB", (1, 1), "black") as image:
                image.save(
                    path,
                    pnginfo=png_info,
                    dpi=(72, 144),
                    icc_profile=b"fake profile",
                )

            loaded, embedded = load_png_with_metadata(path)
            self.addCleanup(loaded.close)
            fields = dict(embedded)

            self.assertEqual(fields["Title"], "A title with lines")
            self.assertIn("DPI", fields)
            self.assertEqual(fields["ICC profile"], "12 B")

    def test_metadata_errors_do_not_prevent_image_loading(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "valid.png"
            with Image.new("RGB", (1, 1)) as image:
                image.save(path)

            with patch("viewer.extract_embedded_metadata", side_effect=ValueError("bad")):
                loaded, embedded = load_png_with_metadata(path)
            self.addCleanup(loaded.close)

            self.assertEqual(loaded.mode, "RGB")
            self.assertEqual(embedded, [])

    def test_non_png_contents_are_rejected_despite_extension(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "actually-jpeg.png"
            with Image.new("RGB", (1, 1)) as image:
                image.save(path, format="JPEG")

            with self.assertRaisesRegex(ValueError, "file is not a PNG"):
                load_png_with_metadata(path)

    def test_corrupt_image_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "corrupt.png"
            path.write_bytes(b"not an image")

            with self.assertRaises(UnidentifiedImageError):
                load_png_with_metadata(path)


class DescriptionTests(unittest.TestCase):
    def test_file_size_formatting_boundaries(self) -> None:
        cases = (
            (0, "0 B"),
            (1023, "1023 B"),
            (1024, "1.0 KB"),
            (1536, "1.5 KB"),
            (1024**2, "1.0 MB"),
            (1024**3, "1.0 GB"),
            (1024**4, "1.0 TB"),
        )
        for size, expected in cases:
            with self.subTest(size=size):
                self.assertEqual(format_file_size(size), expected)

    def test_description_without_stat_still_includes_basic_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "missing.png"

            description = describe_image(
                missing,
                10,
                20,
                "RGB",
                [("Title", "Example")],
            )

            self.assertEqual(
                description,
                "missing.png\n10 × 20 px · RGB\nTitle: Example",
            )


if __name__ == "__main__":
    unittest.main()
