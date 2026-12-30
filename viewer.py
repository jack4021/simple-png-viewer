"""A small, single-folder PNG viewer.

Usage:
    python viewer.py "C:\\path\\to\\image.png"
    python viewer.py "C:\\path\\to\\one.png" "C:\\path\\to\\two.png"
    python viewer.py "C:\\path\\to\\folder"
    python viewer.py --slideshow "C:\\path\\to\\folder"

Passing one file opens only that PNG. Passing several files opens them in the
given order. Passing a folder opens its first PNG. With no path, the viewer
opens the absolute folder set as default_folder in config.yaml. Left / Right
move between the listed PNGs (wrapping at the ends). The Sort menu changes their order.
Space
starts or pauses a slideshow in the current order, or in shuffled order when
slideshow.shuffle is enabled (-s / --slideshow starts with the slideshow
already playing), M toggles the metadata panel, F11 toggles full-screen mode
(the mouse cursor hides after two seconds without movement and returns when it
moves), Esc leaves full-screen mode or otherwise closes the window, and Q quits.
"""

from __future__ import annotations

import argparse
import math
import os
import random
import sys
from datetime import datetime
from pathlib import Path

import tkinter as tk

import yaml
from PIL import ExifTags, Image, ImageOps, ImageTk

WINDOW_WIDTH = 1000
WINDOW_HEIGHT = 700
BACKGROUND = "#151515"
FOREGROUND = "#e6e6e6"
RESIZE_DELAY_MS = 60
CURSOR_HIDE_DELAY_MS = 2000
DEFAULT_SORT_BY = "name"
DEFAULT_SHOW_METADATA = False
DEFAULT_SLIDESHOW_INTERVAL = 3
DEFAULT_SLIDESHOW_SHUFFLE = False
DEFAULT_WEB_PIN = ""
WEB_PIN_MIN_LENGTH = 4
WEB_PIN_MAX_LENGTH = 12
SLIDESHOW_SPEED_OPTIONS: tuple[tuple[str, int], ...] = (
    ("1 second", 1),
    ("2 seconds", 2),
    ("3 seconds", 3),
    ("5 seconds", 5),
    ("10 seconds", 10),
    ("20 seconds", 20),
    ("30 seconds", 30),
    ("60 seconds", 60),
)
MAX_SLIDESHOW_INTERVAL = 86400  # seconds (one day)
SORT_OPTIONS: tuple[tuple[str, str], ...] = (
    ("Name", "name"),
    ("Date created/changed", "created"),
    ("Date modified", "modified"),
    ("Size", "size"),
)
SORT_VALUES = {value for _label, value in SORT_OPTIONS}
CONFIG_FILENAME = "config.yaml"
APP_DIR = Path(__file__).resolve().parent


class ViewerError(Exception):
    """An error that can be explained to the user without a traceback."""


def default_config() -> dict:
    return {
        "default_folder": None,
        "sort": {"by": DEFAULT_SORT_BY, "reverse": False},
        "view": {"metadata": DEFAULT_SHOW_METADATA},
        "slideshow": {
            "interval": DEFAULT_SLIDESHOW_INTERVAL,
            "shuffle": DEFAULT_SLIDESHOW_SHUFFLE,
        },
        "web": {"pin": DEFAULT_WEB_PIN},
    }


def is_valid_web_pin(value: object) -> bool:
    """Return whether value is a PIN usable by the separate web viewer."""
    return (
        isinstance(value, str)
        and value.isascii()
        and value.isdigit()
        and WEB_PIN_MIN_LENGTH <= len(value) <= WEB_PIN_MAX_LENGTH
    )


def is_valid_slideshow_interval(value: object) -> bool:
    """Return whether value is a usable slideshow delay in seconds."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value) and 0 < value <= MAX_SLIDESHOW_INTERVAL
    except (OverflowError, TypeError, ValueError):
        return False


def config_path() -> Path:
    return APP_DIR / CONFIG_FILENAME


def load_config(path: Path) -> dict:
    """Load settings from YAML, falling back to defaults for missing or bad values.

    Unknown keys are kept so that a config written by a newer version is not
    discarded when this version saves a menu change.
    """
    return load_config_with_status(path)[0]


def load_config_with_status(path: Path) -> tuple[dict, bool]:
    """Load settings and report whether the existing file can be rewritten.

    The second value is False when an existing config file could not be read
    or parsed as a mapping. Callers that save settings can then avoid
    replacing a damaged file with defaults.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default_config(), True
    except (OSError, UnicodeError) as exc:
        print(f"viewer.py: cannot read config {path}: {exc}", file=sys.stderr)
        return default_config(), False

    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        print(f"viewer.py: ignoring invalid config {path}: {exc}", file=sys.stderr)
        return default_config(), False

    if data is None:
        return default_config(), True
    if not isinstance(data, dict):
        print(f"viewer.py: ignoring invalid config {path}: expected a mapping", file=sys.stderr)
        return default_config(), False

    config = data
    default_folder = config.get("default_folder")
    if default_folder is None or default_folder == "":
        config["default_folder"] = None
    elif not isinstance(default_folder, str):
        print(
            f"viewer.py: default_folder in {path} must be an absolute path; ignoring it",
            file=sys.stderr,
        )
        config["default_folder"] = None
    elif not Path(default_folder).is_absolute():
        print(
            f"viewer.py: default_folder {default_folder!r} in {path} must be an "
            "absolute path; ignoring it",
            file=sys.stderr,
        )
        config["default_folder"] = None

    sort = config.get("sort")
    if not isinstance(sort, dict):
        sort = {}
        config["sort"] = sort

    sort_by = sort.get("by")
    if not isinstance(sort_by, str) or sort_by not in SORT_VALUES:
        if "by" in sort:
            print(
                f"viewer.py: unknown sort order {sort_by!r} in {path}; using {DEFAULT_SORT_BY!r}",
                file=sys.stderr,
            )
        sort["by"] = DEFAULT_SORT_BY

    if not isinstance(sort.get("reverse"), bool):
        if "reverse" in sort:
            print(
                f"viewer.py: sort.reverse in {path} must be true or false; using false",
                file=sys.stderr,
            )
        sort["reverse"] = False

    view = config.get("view")
    if not isinstance(view, dict):
        view = {}
        config["view"] = view

    if not isinstance(view.get("metadata"), bool):
        if "metadata" in view:
            print(
                f"viewer.py: view.metadata in {path} must be true or false; using false",
                file=sys.stderr,
            )
        view["metadata"] = DEFAULT_SHOW_METADATA

    slideshow = config.get("slideshow")
    if not isinstance(slideshow, dict):
        slideshow = {}
        config["slideshow"] = slideshow

    if not is_valid_slideshow_interval(slideshow.get("interval")):
        if "interval" in slideshow:
            print(
                f"viewer.py: slideshow.interval in {path} must be a positive number of "
                f"seconds (at most {MAX_SLIDESHOW_INTERVAL}); using "
                f"{DEFAULT_SLIDESHOW_INTERVAL}",
                file=sys.stderr,
            )
        slideshow["interval"] = DEFAULT_SLIDESHOW_INTERVAL

    if not isinstance(slideshow.get("shuffle"), bool):
        if "shuffle" in slideshow:
            print(
                f"viewer.py: slideshow.shuffle in {path} must be true or false; using false",
                file=sys.stderr,
            )
        slideshow["shuffle"] = DEFAULT_SLIDESHOW_SHUFFLE

    web = config.get("web")
    if not isinstance(web, dict):
        web = {}
        config["web"] = web

    pin = web.get("pin")
    if pin is None or pin == "":
        web["pin"] = DEFAULT_WEB_PIN
    elif not is_valid_web_pin(pin):
        print(
            f"viewer.py: web.pin in {path} must be {WEB_PIN_MIN_LENGTH} to "
            f"{WEB_PIN_MAX_LENGTH} digits in quotes; leaving it empty",
            file=sys.stderr,
        )
        web["pin"] = DEFAULT_WEB_PIN

    return config, True


def save_config(path: Path, config: dict) -> bool:
    """Write the config as YAML, returning whether it was saved."""
    try:
        text = yaml.safe_dump(config, sort_keys=False, default_flow_style=False)
        temp_path = path.with_name(path.name + ".tmp")
        temp_path.write_text(text, encoding="utf-8")
        os.replace(temp_path, path)
    except (OSError, yaml.YAMLError) as exc:
        print(f"viewer.py: cannot save config {path}: {exc}", file=sys.stderr)
        return False
    return True


def sort_images(
    paths: list[Path],
    sort_by: str = DEFAULT_SORT_BY,
    reverse: bool = False,
) -> list[Path]:
    """Return paths ordered by name, creation/change date, modification date, or size."""
    if sort_by not in SORT_VALUES:
        raise ValueError(f"unknown sort order: {sort_by}")

    # Keep name order as the tie-breaker for every sort mode.
    ordered = sorted(paths, key=lambda path: (path.name.casefold(), path.name))
    if sort_by == "name":
        if reverse:
            ordered.reverse()
        return ordered

    def metadata_key(path: Path) -> tuple[int, float]:
        try:
            info = path.stat()
        except OSError:
            return (0, 0.0)
        if sort_by == "created":
            # Without st_birthtime, st_ctime is the metadata-change time.
            value = getattr(info, "st_birthtime", info.st_ctime)
        elif sort_by == "modified":
            value = info.st_mtime
        else:  # size
            value = info.st_size
        return (1, float(value))

    # Python's sort is stable, so equal values stay in ascending name order.
    ordered.sort(key=metadata_key, reverse=reverse)
    return ordered


def collect_folder_images(
    image_path: str,
    sort_by: str = DEFAULT_SORT_BY,
    reverse: bool = False,
) -> tuple[list[Path], int]:
    """Return the PNG files to browse and the index to open first.

    image_path may be a PNG file (shown by itself) or a folder (start at its
    first PNG). The optional sort arguments choose the folder order.
    """
    raw_path = Path(image_path).expanduser()
    try:
        target = raw_path.resolve(strict=True)
    except FileNotFoundError as exc:
        raise ViewerError(f"path not found: {raw_path}") from exc
    except (OSError, RuntimeError) as exc:
        raise ViewerError(f"cannot open {raw_path}: {exc}") from exc

    if target.is_file():
        if target.suffix.casefold() != ".png":
            raise ViewerError(f"not a PNG file: {target}")
        return [target], 0
    if not target.is_dir():
        raise ViewerError(f"not a file or folder: {target}")

    folder = target
    paths: list[Path] = []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.is_file() and Path(entry.path).suffix.casefold() == ".png":
                    paths.append(Path(entry.path))
    except OSError as exc:
        raise ViewerError(f"cannot read folder {folder}: {exc}") from exc

    paths = sort_images(paths, sort_by, reverse)
    if not paths:
        raise ViewerError(f"no PNG files in folder: {folder}")
    return paths, 0


def collect_image_files(image_paths: list[str]) -> list[Path]:
    """Return the given PNG files in order, checking that each one exists."""
    paths: list[Path] = []
    for image_path in image_paths:
        raw_path = Path(image_path).expanduser()
        try:
            target = raw_path.resolve(strict=True)
        except FileNotFoundError as exc:
            raise ViewerError(f"path not found: {raw_path}") from exc
        except (OSError, RuntimeError) as exc:
            raise ViewerError(f"cannot open {raw_path}: {exc}") from exc

        if not target.is_file():
            raise ViewerError(f"not a PNG file: {raw_path}")
        if target.suffix.casefold() != ".png":
            raise ViewerError(f"not a PNG file: {target}")
        paths.append(target)
    return paths


def _clean_metadata_text(value: object, max_chars: int = 400) -> str:
    """Turn an embedded value into one printable line, truncated if long."""
    if isinstance(value, bytes):
        text = value.decode("utf-8", errors="replace")
    else:
        text = str(value)
    text = " ".join(text.replace("\x00", " ").split())
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return text


def _format_exif_value(value: object) -> str:
    if isinstance(value, bytes):
        try:
            decoded = value.decode("utf-8").strip("\x00")
        except UnicodeDecodeError:
            return f"{len(value)} bytes"
        if not decoded or any(ch not in "\r\n\t" and not ch.isprintable() for ch in decoded):
            return f"{len(value)} bytes"
        return _clean_metadata_text(decoded, max_chars=120)
    if isinstance(value, (tuple, list)):
        return ", ".join(_format_exif_value(item) for item in value)
    return _clean_metadata_text(value, max_chars=200)


def extract_embedded_metadata(image: Image.Image) -> list[tuple[str, str]]:
    """Return text chunks, EXIF tags, and other embedded PNG properties."""
    fields: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(key: str, value: str) -> None:
        label = _clean_metadata_text(key, max_chars=60)
        if not label or not value or label in seen:
            return
        seen.add(label)
        fields.append((label, value))

    # tEXt, zTXt, and iTXt chunks.
    try:
        text_chunks = image.text
    except Exception:
        text_chunks = {}
    for key, value in text_chunks.items():
        add(str(key), _clean_metadata_text(value))

    info = image.info
    dpi = info.get("dpi")
    if isinstance(dpi, (tuple, list)) and len(dpi) == 2:
        try:
            x_dpi, y_dpi = (round(float(value), 2) for value in dpi)
            add("DPI", f"{x_dpi:g} × {y_dpi:g}")
        except (TypeError, ValueError):
            pass
    gamma = info.get("gamma")
    if isinstance(gamma, (int, float)) and not isinstance(gamma, bool):
        add("Gamma", f"{float(gamma):g}")
    srgb = info.get("srgb")
    if isinstance(srgb, int) and not isinstance(srgb, bool):
        add("sRGB intent", str(srgb))
    icc_profile = info.get("icc_profile")
    if isinstance(icc_profile, (bytes, bytearray)) and icc_profile:
        add("ICC profile", format_file_size(len(icc_profile)))
    if isinstance(info.get("transparency"), (bytes, bytearray)):
        add("Transparency", "transparent palette")

    # eXIf chunk, including the nested Exif IFD when present.
    try:
        exif = image.getexif()
    except Exception:
        exif = None
    if exif:
        entries = list(exif.items())
        try:
            entries.extend(exif.get_ifd(0x8769).items())
        except Exception:
            pass
        for tag, value in entries:
            if tag in (0x8769, 0x8825):  # ExifOffset / GPSInfo pointers
                continue
            name = ExifTags.TAGS.get(tag, f"Tag {tag:#06x}")
            add(f"EXIF {name}", _format_exif_value(value))

    return fields


def load_png_with_metadata(path: Path) -> tuple[Image.Image, list[tuple[str, str]]]:
    """Decode a PNG and return the image along with its embedded metadata."""
    with Image.open(path) as opened:
        if opened.format != "PNG":
            raise ValueError(f"file is not a PNG (detected {opened.format or 'unknown'})")
        try:
            embedded = extract_embedded_metadata(opened)
        except Exception:
            embedded = []
        if opened.mode.startswith("I;16"):
            # Pillow clips 16-bit grayscale when converting straight to RGB,
            # so bring it down to 8-bit first.
            transparent_gray = opened.info.get("transparency")
            image = opened.point(lambda value: value / 257).convert("L")
            if isinstance(transparent_gray, int) and 0 <= transparent_gray <= 0xFFFF:
                # Compare at the original bit depth so the transparent sample
                # is not lost or altered when its value is reduced to 8-bit.
                # A lookup table is needed because point(function) only handles
                # affine transforms for 16-bit images.
                alpha_lut = [255] * 0x10000
                alpha_lut[transparent_gray] = 0
                alpha = opened.convert("I").point(alpha_lut, "L")
                image.putalpha(alpha)
                # Tk's PhotoImage drops the alpha of an LA image; RGBA is the
                # mode the rest of the viewer uses for transparent PNGs.
                image = image.convert("RGBA")
            return ImageOps.exif_transpose(image), embedded
        has_alpha = opened.mode in ("RGBA", "LA", "PA") or "transparency" in opened.info
        image = ImageOps.exif_transpose(opened)
        return image.convert("RGBA" if has_alpha else "RGB"), embedded


def load_png(path: Path) -> Image.Image:
    """Decode a PNG into an RGB or RGBA image suitable for Tk."""
    return load_png_with_metadata(path)[0]


def format_file_size(size: int) -> str:
    """Format a byte count using binary units, e.g. 1.5 MB."""
    if size < 1024:
        return f"{size} B"
    value = float(size)
    for unit in ("KB", "MB", "GB", "TB"):
        value /= 1024
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}"
    return f"{size} B"


def describe_image_lines(path: Path, width: int, height: int, mode: str) -> list[str]:
    """Build the base metadata lines for an image that loaded successfully."""
    lines = [path.name, f"{width} × {height} px · {mode}"]
    try:
        info = path.stat()
    except OSError:
        return lines

    details = [format_file_size(info.st_size)]
    try:
        details.append(f"Modified {datetime.fromtimestamp(info.st_mtime):%Y-%m-%d %H:%M}")
    except (OSError, OverflowError, ValueError):
        pass
    lines.append(" · ".join(details))
    return lines


def describe_image(
    path: Path,
    width: int,
    height: int,
    mode: str,
    embedded: list[tuple[str, str]] | None = None,
) -> str:
    """Build the metadata overlay text for an image that loaded successfully."""
    lines = describe_image_lines(path, width, height, mode)
    for key, value in embedded or ():
        lines.append(f"{key}: {value}")
    return "\n".join(lines)


class PngViewer:
    def __init__(
        self,
        root: tk.Tk,
        paths: list[Path],
        index: int,
        config: dict | None = None,
        config_file: Path | None = None,
        start_slideshow: bool = False,
        initial_sort_applied: bool = True,
        allow_config_save: bool = True,
    ) -> None:
        self.root = root
        self.paths = paths
        self.index = index
        self.source: Image.Image | None = None
        self.photo: ImageTk.PhotoImage | None = None
        self.error: str | None = None
        self._resize_job: str | None = None
        self._canvas_size = (0, 0)
        self.config = config if config is not None else default_config()
        self.config_file = config_file if config_file is not None else config_path()
        self.allow_config_save = allow_config_save
        self.sort_applied = initial_sort_applied
        sort = self.config.get("sort")
        if not isinstance(sort, dict):
            sort = default_config()["sort"]
            self.config["sort"] = sort
        self.sort_by = sort.get("by", DEFAULT_SORT_BY)
        self.reverse_order = bool(sort.get("reverse", False))
        view = self.config.get("view")
        if not isinstance(view, dict):
            view = default_config()["view"]
            self.config["view"] = view
        self.show_metadata = bool(view.get("metadata", DEFAULT_SHOW_METADATA))
        slideshow = self.config.get("slideshow")
        if not isinstance(slideshow, dict):
            slideshow = default_config()["slideshow"]
            self.config["slideshow"] = slideshow
        interval = slideshow.get("interval", DEFAULT_SLIDESHOW_INTERVAL)
        if not is_valid_slideshow_interval(interval):
            interval = DEFAULT_SLIDESHOW_INTERVAL
        self.slideshow_interval = float(interval)
        shuffle = slideshow.get("shuffle", DEFAULT_SLIDESHOW_SHUFFLE)
        self.shuffle_slideshow = (
            shuffle if isinstance(shuffle, bool) else DEFAULT_SLIDESHOW_SHUFFLE
        )
        self._shuffle_remaining: list[int] = []
        self.slideshow_playing = False
        self._slideshow_job: str | None = None
        self.metadata_base: list[str] = []
        self.metadata_fields: list[str] = []
        self.fullscreen = False
        self._windowed_geometry: str | None = None
        self._restore_job: str | None = None
        self._cursor_hidden = False
        self._hide_cursor_job: str | None = None
        self.sort_var = tk.StringVar(
            master=root, value=self.sort_by if initial_sort_applied else ""
        )
        self.reverse_var = tk.BooleanVar(
            master=root,
            value=self.reverse_order if initial_sort_applied else False,
        )
        self.show_metadata_var = tk.BooleanVar(master=root, value=self.show_metadata)
        self.fullscreen_var = tk.BooleanVar(master=root, value=self.fullscreen)
        self.slideshow_interval_var = tk.DoubleVar(
            master=root, value=self.slideshow_interval
        )
        self.shuffle_var = tk.BooleanVar(master=root, value=self.shuffle_slideshow)

        root.title("PNG Viewer")
        root.configure(bg=BACKGROUND)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self._build_menus()

        self.canvas = tk.Canvas(
            root,
            bg=BACKGROUND,
            highlightthickness=0,
            bd=0,
            takefocus=1,
        )
        self.canvas.pack(fill="both", expand=True)
        self.image_item = self.canvas.create_image(0, 0, anchor="center", state="hidden")
        self.metadata_bg = self.canvas.create_rectangle(
            0, 0, 0, 0, fill="#0b0b0b", outline="#3a3a3a", state="hidden"
        )
        self.metadata_item = self.canvas.create_text(
            0,
            0,
            anchor="nw",
            fill=FOREGROUND,
            font=("Segoe UI", 10),
            justify="left",
            state="hidden",
        )
        self.message_item = self.canvas.create_text(
            0,
            0,
            anchor="center",
            fill=FOREGROUND,
            font=("Segoe UI", 13),
            justify="center",
            state="hidden",
        )

        root.bind("<Left>", lambda _event: self.step(-1))
        root.bind("<Right>", lambda _event: self.step(1))
        root.bind("<space>", lambda _event: self.toggle_slideshow())
        root.bind("<m>", lambda _event: self.toggle_metadata())
        root.bind("<M>", lambda _event: self.toggle_metadata())
        root.bind("<F11>", lambda _event: self.toggle_fullscreen())
        root.bind("<Escape>", self._on_escape)
        root.bind("<q>", self._on_quit_key)
        root.bind("<Q>", self._on_quit_key)
        root.bind("<Motion>", self._on_mouse_motion)
        self.canvas.bind("<Configure>", self._on_configure)
        self.canvas.focus_set()

        # Let Tk lay out the canvas so the first render knows the window size.
        root.update_idletasks()
        self._show(index)
        if start_slideshow:
            self.start_slideshow()

    def _build_menus(self) -> None:
        """Build the menu bar. Add future top-level menus here."""
        menubar = tk.Menu(self.root, tearoff=False)
        self.menubar = menubar

        self.file_menu = tk.Menu(menubar, tearoff=False)
        self.file_menu.add_command(
            label="Quit",
            accelerator="Q",
            command=self.close,
        )
        menubar.add_cascade(label="File", menu=self.file_menu)

        self.sort_menu = tk.Menu(menubar, tearoff=False)
        for label, sort_by in SORT_OPTIONS:
            self.sort_menu.add_radiobutton(
                label=label,
                variable=self.sort_var,
                value=sort_by,
                command=self._on_sort_changed,
            )
        self.sort_menu.add_separator()
        self.sort_menu.add_checkbutton(
            label="Reverse order",
            variable=self.reverse_var,
            command=self._on_sort_changed,
        )
        menubar.add_cascade(label="Sort", menu=self.sort_menu)

        self.view_menu = tk.Menu(menubar, tearoff=False)
        self.view_menu.add_checkbutton(
            label="Show metadata",
            accelerator="M",
            variable=self.show_metadata_var,
            command=self._on_metadata_toggled,
        )
        self.view_menu.add_separator()
        self.view_menu.add_checkbutton(
            label="Full screen",
            accelerator="F11",
            variable=self.fullscreen_var,
            command=self._on_fullscreen_toggled,
        )
        menubar.add_cascade(label="View", menu=self.view_menu)

        self.slideshow_menu = tk.Menu(menubar, tearoff=False)
        self.slideshow_menu.add_command(
            label="Start slideshow",
            accelerator="Space",
            command=self.toggle_slideshow,
        )
        self.slideshow_menu.add_separator()
        self.slideshow_menu.add_checkbutton(
            label="Shuffle",
            variable=self.shuffle_var,
            command=self._on_slideshow_shuffle_changed,
        )
        self.speed_menu = tk.Menu(self.slideshow_menu, tearoff=False)
        for label, seconds in SLIDESHOW_SPEED_OPTIONS:
            self.speed_menu.add_radiobutton(
                label=label,
                variable=self.slideshow_interval_var,
                value=float(seconds),
                command=self._on_slideshow_speed_changed,
            )
        self.slideshow_menu.add_cascade(label="Speed", menu=self.speed_menu)
        menubar.add_cascade(label="Slideshow", menu=self.slideshow_menu)
        self.root.configure(menu=menubar)

    def _save_config(self) -> None:
        """Write menu changes back unless the config file could not be read."""
        if self.allow_config_save:
            save_config(self.config_file, self.config)

    def _on_sort_changed(self) -> None:
        selected_sort_by = self.sort_var.get()
        # Explicit file lists start in argument order with no radio selection.
        # Reverse can be chosen first, using the saved sort criterion.
        sort_by = selected_sort_by or self.sort_by
        reverse = bool(self.reverse_var.get())
        if (
            self.sort_applied
            and selected_sort_by
            and sort_by == self.sort_by
            and reverse == self.reverse_order
        ):
            return

        current = self.paths[self.index]
        self.paths = sort_images(self.paths, sort_by, reverse)
        self.index = self.paths.index(current)
        self.sort_by = sort_by
        self.reverse_order = reverse
        self.sort_applied = True
        self.sort_var.set(sort_by)
        sort = self.config.get("sort")
        if not isinstance(sort, dict):
            sort = {}
            self.config["sort"] = sort
        sort["by"] = sort_by
        sort["reverse"] = reverse
        self._save_config()
        self._shuffle_remaining = []
        self._update_title()

    def toggle_metadata(self) -> None:
        self.show_metadata_var.set(not self.show_metadata_var.get())
        self._on_metadata_toggled()

    def toggle_fullscreen(self) -> None:
        self.set_fullscreen(not self.fullscreen)

    def _on_fullscreen_toggled(self) -> None:
        self.set_fullscreen(bool(self.fullscreen_var.get()))

    def _cancel_restore_job(self) -> None:
        if self._restore_job is not None:
            self.root.after_cancel(self._restore_job)
            self._restore_job = None

    def _cancel_hide_cursor_job(self) -> None:
        if self._hide_cursor_job is not None:
            self.root.after_cancel(self._hide_cursor_job)
            self._hide_cursor_job = None

    def _restore_cursor(self) -> None:
        self._cancel_hide_cursor_job()
        if self._cursor_hidden:
            self._cursor_hidden = False
            self.canvas.configure(cursor="")

    def _schedule_hide_cursor(self) -> None:
        self._cancel_hide_cursor_job()
        if not self.fullscreen:
            return
        self._hide_cursor_job = self.root.after(
            CURSOR_HIDE_DELAY_MS, self._hide_cursor
        )

    def _hide_cursor(self) -> None:
        self._hide_cursor_job = None
        if not self.fullscreen:
            return
        try:
            self.canvas.configure(cursor="none")
        except tk.TclError:
            return
        self._cursor_hidden = True

    def _on_mouse_motion(self, _event: tk.Event) -> None:
        if not self.fullscreen:
            return
        self._restore_cursor()
        self._schedule_hide_cursor()

    def set_fullscreen(self, enabled: bool) -> None:
        if enabled == self.fullscreen:
            self.fullscreen_var.set(enabled)
            return

        if enabled:
            self._cancel_restore_job()
            saved_geometry = self.root.geometry()
            # The menu bar stays visible in full screen unless it is detached.
            self.root.configure(menu="")
            try:
                self.root.attributes("-fullscreen", True)
            except tk.TclError as exc:
                self.root.configure(menu=self.menubar)
                print(f"viewer.py: cannot enter full screen: {exc}", file=sys.stderr)
                self.fullscreen_var.set(False)
                return
            self._windowed_geometry = saved_geometry
            self.fullscreen = True
            self.fullscreen_var.set(True)
            self.canvas.focus_set()
            self._schedule_hide_cursor()
            return

        self._restore_cursor()
        try:
            self.root.attributes("-fullscreen", False)
        except tk.TclError:
            pass
        self.fullscreen = False
        self.fullscreen_var.set(False)
        # Let the window manager finish leaving full screen before the menu
        # bar and the saved geometry are put back; doing both in the same
        # step can lose the menu bar's height on Windows.
        self._restore_job = self.root.after_idle(self._restore_windowed_view)

    def _restore_windowed_view(self) -> None:
        self._restore_job = None
        self.root.configure(menu=self.menubar)
        if self._windowed_geometry is not None:
            geometry = self._windowed_geometry
            self._windowed_geometry = None
            self.root.geometry(geometry)
        self.canvas.focus_set()

    def _on_escape(self, _event: tk.Event) -> None:
        if self.fullscreen:
            self.set_fullscreen(False)
        else:
            self.close()

    def _on_metadata_toggled(self) -> None:
        show = bool(self.show_metadata_var.get())
        if show == self.show_metadata:
            return

        self.show_metadata = show
        view = self.config.get("view")
        if not isinstance(view, dict):
            view = {}
            self.config["view"] = view
        view["metadata"] = show
        self._save_config()
        self._render()

    def _update_title(self) -> None:
        name = self.paths[self.index].name
        position = f"({self.index + 1} / {len(self.paths)})"
        suffix = " - unreadable" if self.source is None else ""
        self.root.title(f"{name}   {position}{suffix}")

    def step(self, delta: int) -> None:
        self._show(self.index + delta)
        if self.shuffle_slideshow and self.index in self._shuffle_remaining:
            self._shuffle_remaining.remove(self.index)
        if self.slideshow_playing:
            # Give the newly chosen image a full interval before advancing.
            self._schedule_slideshow()

    def toggle_slideshow(self) -> None:
        if self.slideshow_playing:
            self.pause_slideshow()
        else:
            self.start_slideshow()

    def start_slideshow(self) -> None:
        if self.slideshow_playing:
            return
        self.slideshow_playing = True
        self._shuffle_remaining = []
        self._update_slideshow_menu()
        self._schedule_slideshow()

    def pause_slideshow(self) -> None:
        if not self.slideshow_playing and self._slideshow_job is None:
            return
        self.slideshow_playing = False
        self._cancel_slideshow_job()
        self._update_slideshow_menu()

    def _update_slideshow_menu(self) -> None:
        label = "Pause slideshow" if self.slideshow_playing else "Start slideshow"
        self.slideshow_menu.entryconfigure(0, label=label)

    def _cancel_slideshow_job(self) -> None:
        if self._slideshow_job is not None:
            self.root.after_cancel(self._slideshow_job)
            self._slideshow_job = None

    def _schedule_slideshow(self) -> None:
        self._cancel_slideshow_job()
        if not self.slideshow_playing:
            return
        delay_ms = max(1, round(self.slideshow_interval * 1000))
        self._slideshow_job = self.root.after(delay_ms, self._advance_slideshow)

    def _next_shuffled_index(self) -> int:
        count = len(self.paths)
        if count <= 1:
            return self.index
        while self._shuffle_remaining:
            candidate = self._shuffle_remaining.pop()
            if 0 <= candidate < count and candidate != self.index:
                return candidate
        # Start a new shuffled pass, skipping the image already on screen.
        self._shuffle_remaining = [
            index for index in range(count) if index != self.index
        ]
        random.shuffle(self._shuffle_remaining)
        return self._shuffle_remaining.pop()

    def _advance_slideshow(self) -> None:
        self._slideshow_job = None
        if not self.slideshow_playing:
            return
        if self.shuffle_slideshow:
            self._show(self._next_shuffled_index())
        else:
            # Advance in the current sort order, wrapping like the arrow keys.
            self._show(self.index + 1)
        self._schedule_slideshow()

    def _on_slideshow_shuffle_changed(self) -> None:
        shuffle = bool(self.shuffle_var.get())
        if shuffle == self.shuffle_slideshow:
            return
        self.shuffle_slideshow = shuffle
        self._shuffle_remaining = []
        slideshow = self.config.get("slideshow")
        if not isinstance(slideshow, dict):
            slideshow = {}
            self.config["slideshow"] = slideshow
        slideshow["shuffle"] = shuffle
        self._save_config()

    def _on_slideshow_speed_changed(self) -> None:
        interval = float(self.slideshow_interval_var.get())
        if (
            not is_valid_slideshow_interval(interval)
            or interval == self.slideshow_interval
        ):
            return

        self.slideshow_interval = interval
        slideshow = self.config.get("slideshow")
        if not isinstance(slideshow, dict):
            slideshow = {}
            self.config["slideshow"] = slideshow
        slideshow["interval"] = int(interval) if interval.is_integer() else interval
        self._save_config()
        if self.slideshow_playing:
            # Apply the new speed to the current image right away.
            self._schedule_slideshow()

    def _show(self, index: int) -> None:
        self._cancel_resize_job()
        self.index = index % len(self.paths)
        path = self.paths[self.index]

        self.canvas.itemconfigure(self.image_item, image="", state="hidden")
        self.canvas.itemconfigure(self.metadata_bg, state="hidden")
        self.canvas.itemconfigure(self.metadata_item, state="hidden")
        self.photo = None
        self.metadata_base = []
        self.metadata_fields = []
        if self.source is not None:
            self.source.close()
            self.source = None

        self.error = None
        try:
            self.source, embedded = load_png_with_metadata(path)
        except Exception as exc:  # A broken image should not close the viewer.
            self.error = str(exc) or type(exc).__name__
            print(f"viewer.py: cannot open {path.name}: {self.error}", file=sys.stderr)
        else:
            self.metadata_base = describe_image_lines(
                path, self.source.width, self.source.height, self.source.mode
            )
            self.metadata_fields = [f"{key}: {value}" for key, value in embedded]

        self._render()

    def _cancel_resize_job(self) -> None:
        if self._resize_job is not None:
            self.root.after_cancel(self._resize_job)
            self._resize_job = None

    def _metadata_visible(self) -> bool:
        return bool(
            self.show_metadata
            and self.source is not None
            and self.metadata_base
        )

    def _layout(self, width: int) -> tuple[int, int, int]:
        """Return (metadata panel width, image left x, image area width)."""
        if self._metadata_visible():
            panel_width = max(1, width // 3)
            return panel_width, panel_width, max(1, width - panel_width)
        return 0, 0, width

    def _on_configure(self, event: tk.Event) -> None:
        if event.width <= 1 or event.height <= 1:
            return
        size = (event.width, event.height)
        if size == self._canvas_size:
            return
        self._canvas_size = size

        # Keep the current image centered while dragging, and redraw at most
        # once per RESIZE_DELAY_MS so resizing stays responsive.
        _panel_width, image_left, image_width = self._layout(event.width)
        self.canvas.coords(
            self.image_item, image_left + image_width / 2, event.height / 2
        )
        self.canvas.coords(self.message_item, event.width / 2, event.height / 2)
        self._render_metadata(event.width, event.height)
        if self._resize_job is None:
            self._resize_job = self.root.after(RESIZE_DELAY_MS, self._resize_finished)

    def _resize_finished(self) -> None:
        self._resize_job = None
        self._render()

    def _render(self) -> None:
        width = self.canvas.winfo_width()
        height = self.canvas.winfo_height()
        if width <= 1 or height <= 1:
            return

        if self.source is None:
            name = self.paths[self.index].name
            self.photo = None
            self.canvas.itemconfigure(self.image_item, image="", state="hidden")
            self.canvas.coords(self.message_item, width / 2, height / 2)
            self.canvas.itemconfigure(
                self.message_item,
                text=f"Could not open {name}\n\n{self.error}",
                width=max(100, width - 80),
                state="normal",
            )
            self._render_metadata(width, height)
            self._update_title()
            return

        source_width, source_height = self.source.size
        _panel_width, image_left, image_width = self._layout(width)
        scale = min(image_width / source_width, height / source_height)
        target_width = min(image_width, max(1, round(source_width * scale)))
        target_height = min(height, max(1, round(source_height * scale)))

        if (target_width, target_height) == self.source.size:
            frame = self.source
        else:
            frame = self.source.resize(
                (target_width, target_height),
                Image.Resampling.LANCZOS,
                reducing_gap=2.0,
            )

        self.photo = ImageTk.PhotoImage(frame)
        self.canvas.coords(
            self.image_item, image_left + image_width / 2, height / 2
        )
        self.canvas.itemconfigure(self.image_item, image=self.photo, state="normal")
        self.canvas.itemconfigure(self.message_item, state="hidden")
        self._render_metadata(width, height)
        self._update_title()

    def _render_metadata(self, width: int, height: int) -> None:
        if not self._metadata_visible() or width <= 1 or height <= 1:
            self.canvas.itemconfigure(self.metadata_bg, state="hidden")
            self.canvas.itemconfigure(self.metadata_item, state="hidden")
            return

        panel_width = max(1, width // 3)
        pad_x = 14
        pad_y = 12
        text_width = max(20, panel_width - 2 * pad_x)
        available_height = max(1, height - 2 * pad_y)
        total_fields = len(self.metadata_fields)

        def show_candidate(count: int, with_more: bool) -> tuple[int, int, int, int] | None:
            lines = list(self.metadata_base)
            lines.extend(self.metadata_fields[:count])
            remaining = total_fields - count
            if with_more and remaining > 0:
                noun = "field" if remaining == 1 else "fields"
                lines.append(f"… +{remaining} more embedded {noun}")
            self.canvas.itemconfigure(
                self.metadata_item,
                text="\n".join(lines),
                width=text_width,
                state="normal",
            )
            self.canvas.coords(self.metadata_item, pad_x, pad_y)
            return self.canvas.bbox(self.metadata_item)

        def fits(box: tuple[int, int, int, int] | None) -> bool:
            return box is not None and (box[3] - box[1]) <= available_height

        bbox = show_candidate(total_fields, False)
        if not fits(bbox) and total_fields:
            # Keep the base lines and fit as many embedded fields as possible,
            # with a "+N more" note when some had to be left out.
            low, high = 0, total_fields - 1
            best: int | None = None
            while low <= high:
                mid = (low + high) // 2
                if fits(show_candidate(mid, True)):
                    best = mid
                    low = mid + 1
                else:
                    high = mid - 1
            if best is None:
                bbox = show_candidate(0, False)
            else:
                bbox = show_candidate(best, True)
        self.canvas.coords(self.metadata_bg, 0, 0, panel_width, height)
        self.canvas.itemconfigure(self.metadata_bg, state="normal")
        self.canvas.tag_raise(self.metadata_bg, self.metadata_item)
        self.canvas.tag_raise(self.metadata_item)

    def _on_quit_key(self, event: tk.Event) -> None:
        # Plain-key bindings in Tk also fire when extra modifiers are held.
        # The modifier bits differ by platform: on Windows, Mod1 is NumLock
        # and Mod2/Alt is Alt, so NumLock must not be treated as a modifier.
        windowingsystem = self.root.tk.call("tk", "windowingsystem")
        if windowingsystem == "win32":
            ignored = 0x0004 | 0x0010 | 0x20000  # Control, Alt
        elif windowingsystem == "aqua":
            ignored = 0x0004 | 0x0008 | 0x0010  # Control, Command/Option
        else:
            ignored = 0x0004 | 0x0008  # Control, Alt
        if event.state & ignored:
            return
        self.close()

    def close(self) -> None:
        self._cancel_restore_job()
        self._cancel_hide_cursor_job()
        self._cancel_resize_job()
        self.slideshow_playing = False
        self._cancel_slideshow_job()
        if self.source is not None:
            self.source.close()
            self.source = None
        self.root.destroy()


def size_window(root: tk.Tk) -> None:
    screen_width = root.winfo_screenwidth()
    screen_height = root.winfo_screenheight()
    width = max(320, min(WINDOW_WIDTH, screen_width - 80))
    height = max(240, min(WINDOW_HEIGHT, screen_height - 120))
    x = max(0, (screen_width - width) // 2)
    y = max(0, (screen_height - height) // 3)
    root.geometry(f"{width}x{height}+{x}+{y}")
    root.minsize(320, 240)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="View PNG images.")
    parser.add_argument(
        "paths",
        nargs="*",
        metavar="path",
        help=(
            "PNG file(s) to open, or a single folder of PNG files to browse; "
            "defaults to default_folder from config.yaml when omitted"
        ),
    )
    parser.add_argument(
        "-s",
        "--slideshow",
        action="store_true",
        help="start playing the slideshow as soon as the viewer opens",
    )
    args = parser.parse_args(argv)

    config_file = config_path()
    config, config_can_be_saved = load_config_with_status(config_file)
    sort_by = config["sort"]["by"]
    reverse = config["sort"]["reverse"]

    input_paths = args.paths
    if not input_paths:
        default_folder = config.get("default_folder")
        if not default_folder:
            parser.error("no path given and no default_folder is configured")
        input_paths = [default_folder]

    try:
        if len(input_paths) == 1:
            paths, index = collect_folder_images(input_paths[0], sort_by, reverse)
        else:
            paths = collect_image_files(input_paths)
            index = 0
    except ViewerError as exc:
        parser.error(str(exc))

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        print(f"viewer.py: cannot open a window: {exc}", file=sys.stderr)
        return 1

    size_window(root)
    PngViewer(
        root,
        paths,
        index,
        config,
        config_file,
        start_slideshow=args.slideshow,
        initial_sort_applied=len(input_paths) == 1,
        allow_config_save=config_can_be_saved,
    )
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
