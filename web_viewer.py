"""A separate web viewer for browsing a folder of PNG images.

Usage:
    python web_viewer.py "C:\\path\\to\\folder"
    python web_viewer.py "C:\\path\\to\\one.png" "C:\\path\\to\\two.png"
    python web_viewer.py

With no path, the viewer uses default_folder from config.yaml. A PIN is
required before the viewer, its image list, or any image can be fetched.
Set web.pin in config.yaml (4-12 digits); if it is empty, this script generates
a 6-digit PIN and saves it there. The server listens on all IPv4 interfaces so
a phone on the same Wi-Fi can open the printed LAN URL. The chosen port is
saved in web_viewer.json and reused on later launches when still available.
"""

from __future__ import annotations

import argparse
import functools
import html
import hmac
import ipaddress
import json
import math
import os
import random
import re
import secrets
import socket
import sys
import textwrap
import threading
import time
import urllib.parse
import webbrowser
import zlib
from dataclasses import dataclass, replace
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Iterable

import yaml

from viewer import (
    APP_DIR,
    DEFAULT_SORT_BY,
    SORT_OPTIONS,
    SORT_VALUES,
    ViewerError,
    collect_folder_images,
    collect_image_files,
    config_path,
    is_valid_web_pin,
    load_config_with_status,
    save_config,
    sort_images,
)

STATE_FILENAME = "web_viewer.json"
SESSION_COOKIE = "img_viewer_session"
MIN_PORT = 1024
MAX_PORT = 65535
DEFAULT_HOST = "0.0.0.0"
GENERATED_PIN_DIGITS = 6
MAX_LOGIN_FAILURES = 5
LOGIN_WINDOW_SECONDS = 60.0
MAX_LOGIN_BODY_BYTES = 1024
MAX_SORT_BODY_BYTES = 1024
MAX_FILTER_BODY_BYTES = 8 * 1024
MAX_DISCARD_BODY_BYTES = 64 * 1024
LINGER_TIMEOUT_SECONDS = 0.5
LINGER_POLL_SECONDS = 0.1
SESSION_IDLE_TIMEOUT_SECONDS = 24 * 60 * 60
MAX_SESSIONS = 128
REQUEST_TIMEOUT_SECONDS = 30
TLS_LOG_INTERVAL_SECONDS = 60.0
IMAGE_PATH_RE = re.compile(r"/image/([0-9]{1,9})")
CONTENT_SECURITY_POLICY = (
    "default-src 'none'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "style-src 'unsafe-inline'; "
    "script-src 'unsafe-inline'; "
    "form-action 'self'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'"
)


@functools.lru_cache(maxsize=1)
def local_host_names() -> frozenset[str]:
    names = {"localhost"}
    for getter in (socket.gethostname, socket.getfqdn):
        try:
            name = getter().rstrip(".").lower()
        except OSError:
            continue
        if name:
            names.add(name)
    return frozenset(names)


def hostname_is_allowed(hostname: str) -> bool:
    """Allow loopback/local host names and IP literals, but not other domains."""
    name = hostname.rstrip(".").lower()
    if not name:
        return False
    if name in local_host_names():
        return True
    labels = name.split(".")
    if len(labels) >= 2 and labels[-1] in ("local", "localhost") and all(labels):
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


def host_header_is_allowed(host_header: str | None) -> bool:
    if not host_header:
        return False
    host_header = host_header.strip(" \t")
    if not host_header:
        return False
    if any(ch in host_header for ch in "\r\n\t /\\?#@,"):
        return False
    try:
        parsed = urllib.parse.urlsplit("//" + host_header)
        hostname = parsed.hostname
        parsed.port
    except ValueError:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.path or parsed.query or parsed.fragment:
        return False
    return hostname is not None and hostname_is_allowed(hostname)


def origin_is_allowed(origin: str) -> bool:
    origin = origin.strip(" \t")
    if origin == "null":
        return False
    try:
        parsed = urllib.parse.urlsplit(origin)
        parsed.port
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return False
    return parsed.hostname is not None and hostname_is_allowed(parsed.hostname)


# ---------------------------------------------------------------------------
# Saved port


def state_path() -> Path:
    return APP_DIR / STATE_FILENAME


def load_saved_port(path: Path) -> int | None:
    """Return the saved port, or None when missing, invalid, or unreadable."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as exc:
        print(f"web_viewer.py: cannot read port state {path}: {exc}", file=sys.stderr)
        return None

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        print(
            f"web_viewer.py: ignoring invalid port state {path}: {exc}",
            file=sys.stderr,
        )
        return None

    port = data.get("port") if isinstance(data, dict) else None
    if (
        isinstance(port, bool)
        or not isinstance(port, int)
        or not MIN_PORT <= port <= MAX_PORT
    ):
        print(f"web_viewer.py: ignoring invalid port in {path}", file=sys.stderr)
        return None
    return port


def save_saved_port(path: Path, port: int) -> bool:
    """Atomically store the chosen port, returning whether it was saved."""
    try:
        text = json.dumps({"port": port}) + "\n"
        temp_path = path.with_name(path.name + ".tmp")
        temp_path.write_text(text, encoding="utf-8")
        os.replace(temp_path, path)
    except OSError as exc:
        print(f"web_viewer.py: cannot save port state {path}: {exc}", file=sys.stderr)
        return False
    return True


# ---------------------------------------------------------------------------
# PIN setup


@dataclass(frozen=True)
class PinSetup:
    pin: str
    generated: bool
    persisted: bool


def generate_web_pin() -> str:
    """Return a random six-digit PIN without a leading zero."""
    lowest = 10 ** (GENERATED_PIN_DIGITS - 1)
    return str(lowest + secrets.randbelow(9 * lowest))


def ensure_web_pin(
    config: dict, config_file: Path, allow_save: bool = True
) -> PinSetup:
    """Return the configured PIN, generating and saving one when empty.

    When allow_save is False, a generated PIN is returned for this run without
    rewriting the config file.
    """
    web = config.get("web")
    if not isinstance(web, dict):
        web = {}
        config["web"] = web

    pin = web.get("pin")
    if isinstance(pin, str) and is_valid_web_pin(pin):
        return PinSetup(pin, generated=False, persisted=True)

    pin = generate_web_pin()
    web["pin"] = pin
    persisted = save_config(config_file, config) if allow_save else False
    return PinSetup(pin, generated=True, persisted=persisted)


# ---------------------------------------------------------------------------
# Display names from PNG text chunks

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_TEXT_CHUNK_TYPES = (b"tEXt", b"zTXt", b"iTXt")
MAX_PNG_TEXT_CHUNK_BYTES = 1 << 20
CHARACTER_CHUNK_KEY = "character"
MAX_CHARACTER_NAME_CHARS = 80


def _decode_png_text_chunk(chunk_type: bytes, data: bytes, key: str) -> str | None:
    """Return the text of a tEXt/zTXt/iTXt chunk when its keyword is key."""
    keyword, separator, rest = data.partition(b"\x00")
    if not separator:
        return None
    if keyword.decode("latin-1", "replace").strip().casefold() != key:
        return None
    if chunk_type == b"tEXt":
        return rest.decode("latin-1", "replace")
    if chunk_type == b"zTXt":
        if rest[:1] != b"\x00":
            return None
        try:
            return zlib.decompress(rest[1:]).decode("latin-1", "replace")
        except zlib.error:
            return None
    # iTXt: compression flag, compression method, language tag and translated
    # keyword (both NUL-terminated), then the UTF-8 text.
    if len(rest) < 2:
        return None
    compressed, method = rest[0], rest[1]
    _language, _, rest = rest[2:].partition(b"\x00")
    _translated, separator, text = rest.partition(b"\x00")
    if not separator:
        return None
    if compressed:
        if method != 0:
            return None
        try:
            text = zlib.decompress(text)
        except zlib.error:
            return None
    return text.decode("utf-8", "replace")


def read_png_text_chunks(path: Path, keys: Iterable[str]) -> dict[str, str]:
    """Return the named PNG text chunks present in a file.

    Keys are matched case-insensitively and returned in lower case. Only the
    chunk headers are read, so this is cheap for large images, and the scan
    stops as soon as every requested key has been found. Any unexpected file
    (not a PNG, truncated, bad chunk) counts as "no value" so one odd file
    cannot break the image list.
    """
    wanted = {key.strip().casefold() for key in keys if key.strip()}
    found: dict[str, str] = {}
    if not wanted:
        return found
    try:
        with path.open("rb") as handle:
            if handle.read(8) != PNG_SIGNATURE:
                return found
            while wanted:
                header = handle.read(8)
                if len(header) < 8:
                    break
                length = int.from_bytes(header[:4], "big")
                chunk_type = header[4:8]
                if chunk_type == b"IEND":
                    break
                if chunk_type in PNG_TEXT_CHUNK_TYPES and length <= MAX_PNG_TEXT_CHUNK_BYTES:
                    data = handle.read(length)
                    if len(data) < length:
                        break
                    handle.seek(4, os.SEEK_CUR)  # CRC
                    keyword = data.partition(b"\x00")[0].decode("latin-1", "replace")
                    keyword = keyword.strip().casefold()
                    if keyword in wanted:
                        value = _decode_png_text_chunk(chunk_type, data, keyword)
                        if value is not None:
                            found[keyword] = value
                            wanted.discard(keyword)
                else:
                    handle.seek(length, os.SEEK_CUR)
                    handle.seek(4, os.SEEK_CUR)  # CRC
    except OSError:
        return found
    return found


def read_png_text_chunk(path: Path, key: str) -> str | None:
    """Return the value of a named PNG text chunk, or None when it is absent."""
    return read_png_text_chunks(path, (key,)).get(key.strip().casefold())


def normalize_character_name(value: str | None) -> str | None:
    """Return a display-safe name, or None when the value is unusable."""
    if value is None:
        return None
    value = " ".join(value.split())
    if not value or len(value) > MAX_CHARACTER_NAME_CHARS:
        return None
    return value


def read_character_name(path: Path) -> str | None:
    """Return the display name stored in a PNG's 'character' chunk, if any.

    Missing, empty, oversized or non-text values return None so callers can
    treat the name as optional.
    """
    return normalize_character_name(read_png_text_chunk(path, CHARACTER_CHUNK_KEY))


# ---------------------------------------------------------------------------
# Filter configuration


FILTER_CONFIG_FILENAMES = ("filters.yaml", "filters.yml", "filters.json")
MAX_DISCOVERED_FILTER_VALUES = 200


@dataclass(frozen=True)
class FilterValue:
    """One selectable option of a filter category.

    ``exact`` options compare the whole chunk value (case-insensitively);
    otherwise the option matches when ``needle`` appears inside the value.
    """

    value: str
    label: str
    needle: str
    exact: bool


@dataclass(frozen=True)
class FilterCategory:
    key: str
    label: str
    chunk: str
    values: tuple[FilterValue, ...]


def _filter_warn(message: str) -> None:
    print(f"web_viewer.py: {message}", file=sys.stderr)


def filter_config_path(app_dir: Path = APP_DIR) -> Path | None:
    """Return the first filter file (YAML or JSON) present next to the script."""
    for name in FILTER_CONFIG_FILENAMES:
        candidate = app_dir / name
        if candidate.is_file():
            return candidate
    return None


def _parse_filter_values(key: str, raw: object) -> tuple[FilterValue, ...] | None:
    """Parse a category's optional ``values`` entry; None means invalid."""
    options: list[FilterValue] = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, str):
                _filter_warn(f"filter {key!r}: values must be strings")
                return None
            text = " ".join(item.split())
            if not text:
                _filter_warn(f"filter {key!r}: empty value ignored")
                continue
            options.append(FilterValue(text, text, text, exact=True))
    elif isinstance(raw, dict):
        for label, needle in raw.items():
            if not isinstance(label, str) or not isinstance(needle, str):
                _filter_warn(f"filter {key!r}: values mapping must be text")
                return None
            label_text = " ".join(label.split())
            needle_text = " ".join(needle.split())
            if not label_text or not needle_text:
                _filter_warn(f"filter {key!r}: empty label or match text ignored")
                continue
            options.append(
                FilterValue(label_text, label_text, needle_text, exact=False)
            )
    else:
        _filter_warn(f"filter {key!r}: values must be a list or a mapping")
        return None
    return _dedupe_filter_values(options)


def _dedupe_filter_values(options: list[FilterValue]) -> tuple[FilterValue, ...]:
    seen: set[str] = set()
    unique: list[FilterValue] = []
    for option in options:
        if option.value in seen:
            continue
        seen.add(option.value)
        unique.append(option)
    return tuple(unique)


def parse_filters(data: object) -> list[FilterCategory]:
    """Turn parsed filter-file data into categories, skipping bad entries."""
    if data is None:
        return []
    if not isinstance(data, dict):
        _filter_warn("filter file must be a mapping with a 'filters' key")
        return []
    raw = data.get("filters")
    if raw is None:
        return []
    if not isinstance(raw, dict):
        _filter_warn("'filters' must be a mapping of category id to settings")
        return []

    categories: list[FilterCategory] = []
    for key, spec in raw.items():
        if not isinstance(key, str) or not key.strip():
            _filter_warn("filter category ids must be text; entry skipped")
            continue
        key = key.strip()
        if not isinstance(spec, dict):
            _filter_warn(f"filter {key!r}: must be a mapping; skipped")
            continue
        chunk = spec.get("chunk")
        if not isinstance(chunk, str) or not chunk.strip():
            _filter_warn(f"filter {key!r}: missing 'chunk' name; skipped")
            continue
        label = spec.get("label", key)
        if not isinstance(label, str) or not label.strip():
            _filter_warn(f"filter {key!r}: invalid 'label'; skipped")
            continue
        values_spec = spec.get("values")
        if values_spec is None:
            values: tuple[FilterValue, ...] = ()
        else:
            parsed = _parse_filter_values(key, values_spec)
            if parsed is None:
                continue
            values = parsed
        categories.append(
            FilterCategory(key, " ".join(label.split()), chunk.strip(), values)
        )
    return categories


def load_filters(path: Path | None) -> list[FilterCategory]:
    """Load filter categories from a YAML or JSON file.

    A missing, unreadable or malformed file yields no filters so the viewer
    still starts; the problem is reported on stderr.
    """
    if path is None:
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError) as exc:
        _filter_warn(f"cannot read filter file {path}: {exc}")
        return []
    try:
        if path.suffix.lower() == ".json":
            data = json.loads(text)
        else:
            data = yaml.safe_load(text)
    except (json.JSONDecodeError, yaml.YAMLError) as exc:
        _filter_warn(f"ignoring invalid filter file {path}: {exc}")
        return []
    return parse_filters(data)


def filter_value_matches(text: str, option: FilterValue) -> bool:
    normalized = " ".join(text.split()).casefold()
    if option.exact:
        return normalized == option.needle.casefold()
    return option.needle.casefold() in normalized


# ---------------------------------------------------------------------------
# Login state


@dataclass(frozen=True)
class LoginResult:
    ok: bool
    throttled: bool
    retry_after: int
    token: str | None


class ViewerApp:
    """State shared by all HTTP handler threads."""

    def __init__(
        self,
        paths: list[Path],
        pin: str,
        clock: Callable[[], float] = time.monotonic,
        *,
        sort_by: str = DEFAULT_SORT_BY,
        reverse: bool = False,
        initial_sorted: bool = True,
        config_file: Path | None = None,
        config: dict | None = None,
        allow_config_save: bool = False,
        filters: list[FilterCategory] | None = None,
    ) -> None:
        if not is_valid_web_pin(pin):
            raise ValueError("web PIN must be 4 to 12 digits")
        if sort_by not in SORT_VALUES:
            raise ValueError(f"unknown sort order: {sort_by}")
        self.pin = pin
        self._clock = clock
        self._lock = threading.Lock()
        self._sessions: dict[str, float] = {}
        self._login_failures: dict[str, list[float]] = {}
        # The order given on the command line, kept so explicit file lists can
        # return to it after sorting or shuffling. Callers pass folder lists
        # already sorted (main() uses collect_folder_images()).
        self._given_paths = list(paths)
        self._all_paths = list(paths)
        self._paths = list(paths)
        self._raw_chunks = self._read_chunks(self._given_paths, filters or [])
        self._characters = {
            path: normalize_character_name(
                self._raw_chunks[path].get(CHARACTER_CHUNK_KEY)
            )
            for path in self._given_paths
        }
        self._filters = self._resolve_filters(filters or [])
        self._filter_values = self._build_filter_values(self._filters)
        self._filter_selection: dict[str, tuple[str, ...]] = {}
        self.sort_by = sort_by
        self.reverse = bool(reverse)
        self.order = "sort" if initial_sorted else "given"
        self._given_order_available = not initial_sorted
        self._config_file = config_file
        self._config = config
        self._allow_config_save = allow_config_save
        self._apply_filter_locked()

    @staticmethod
    def _read_chunks(
        paths: list[Path], filters: list[FilterCategory]
    ) -> dict[Path, dict[str, str]]:
        keys = [CHARACTER_CHUNK_KEY] + [category.chunk for category in filters]
        return {path: read_png_text_chunks(path, keys) for path in paths}

    def _resolve_filters(
        self, filters: list[FilterCategory]
    ) -> list[FilterCategory]:
        """Fill in categories without explicit values from the images."""
        resolved: list[FilterCategory] = []
        for category in filters:
            if category.values:
                resolved.append(category)
                continue
            chunk_key = category.chunk.casefold()
            discovered: dict[str, str] = {}
            for path in self._given_paths:
                raw = self._raw_chunks[path].get(chunk_key)
                if raw is None:
                    continue
                text = " ".join(raw.split())
                if text and text.casefold() not in discovered:
                    discovered[text.casefold()] = text
            ordered = sorted(discovered.values(), key=lambda text: text.casefold())
            if len(ordered) > MAX_DISCOVERED_FILTER_VALUES:
                _filter_warn(
                    f"filter {category.key!r}: {len(ordered)} values found; "
                    f"only the first {MAX_DISCOVERED_FILTER_VALUES} are offered"
                )
                ordered = ordered[:MAX_DISCOVERED_FILTER_VALUES]
            options = tuple(
                FilterValue(text, text, text, exact=True) for text in ordered
            )
            resolved.append(replace(category, values=options))
        return resolved

    def _build_filter_values(
        self, filters: list[FilterCategory]
    ) -> dict[Path, dict[str, tuple[str, ...]]]:
        values_by_path: dict[Path, dict[str, tuple[str, ...]]] = {}
        for path in self._given_paths:
            chunks = self._raw_chunks[path]
            per_category: dict[str, tuple[str, ...]] = {}
            for category in filters:
                raw = chunks.get(category.chunk.casefold())
                if raw is None:
                    continue
                matched = tuple(
                    option.value
                    for option in category.values
                    if filter_value_matches(raw, option)
                )
                if matched:
                    per_category[category.key] = matched
            values_by_path[path] = per_category
        return values_by_path

    def _build_manifest_locked(self) -> bytes:
        sort_options = [
            {"value": value, "label": label} for label, value in SORT_OPTIONS
        ]
        if self._given_order_available:
            sort_options.insert(0, {"value": "given", "label": "Given order"})
        return json.dumps(
            {
                "count": len(self._paths),
                "total_count": len(self._all_paths),
                "names": [path.name for path in self._paths],
                "characters": [self._characters[path] for path in self._paths],
                "order": self.order,
                "sort": {"by": self.sort_by, "reverse": self.reverse},
                "sort_options": sort_options,
                "filters": [
                    {
                        "key": category.key,
                        "label": category.label,
                        "values": [
                            {"value": option.value, "label": option.label}
                            for option in category.values
                        ],
                    }
                    for category in self._filters
                ],
                "filter_selection": {
                    key: list(values)
                    for key, values in self._filter_selection.items()
                },
            },
            ensure_ascii=True,
        ).encode("utf-8")

    def _matches_filter_locked(self, path: Path) -> bool:
        values = self._filter_values.get(path, {})
        for key, wanted in self._filter_selection.items():
            matched = values.get(key, ())
            if not any(value in matched for value in wanted):
                return False
        return True

    def _apply_filter_locked(self) -> None:
        """Rebuild the visible list from the ordered list plus the filter."""
        if self._filter_selection:
            self._paths = [
                path for path in self._all_paths if self._matches_filter_locked(path)
            ]
        else:
            self._paths = list(self._all_paths)
        self._manifest = self._build_manifest_locked()

    def set_filter(self, selection: dict[str, list[str]] | None) -> None:
        """Show only images matching the selection; {} clears the filter.

        Within a category any listed value matches; across categories every
        category must match. Unknown categories or values raise ValueError.
        """
        if selection is None:
            selection = {}
        if not isinstance(selection, dict):
            raise ValueError("filter selection must be an object")
        known = {
            category.key: {option.value for option in category.values}
            for category in self._filters
        }
        cleaned: dict[str, tuple[str, ...]] = {}
        for key, values in selection.items():
            if not isinstance(key, str) or key not in known:
                raise ValueError(f"unknown filter category: {key}")
            if not isinstance(values, (list, tuple)):
                raise ValueError(f"filter values for {key} must be a list")
            picked: list[str] = []
            for value in values:
                if not isinstance(value, str) or value not in known[key]:
                    raise ValueError(f"unknown value for filter {key}: {value!r}")
                if value not in picked:
                    picked.append(value)
            if picked:
                cleaned[key] = tuple(picked)
        with self._lock:
            self._filter_selection = cleaned
            self._apply_filter_locked()

    @property
    def paths(self) -> list[Path]:
        with self._lock:
            return list(self._paths)

    @property
    def manifest(self) -> bytes:
        with self._lock:
            return self._manifest

    def _save_sort_locked(self) -> None:
        config = self._config
        if (
            not self._allow_config_save
            or self._config_file is None
            or not isinstance(config, dict)
        ):
            return
        sort = config.get("sort")
        if not isinstance(sort, dict):
            sort = {}
            config["sort"] = sort
        if sort.get("by") == self.sort_by and sort.get("reverse") == self.reverse:
            return
        sort["by"] = self.sort_by
        sort["reverse"] = self.reverse
        save_config(self._config_file, config)

    def set_sort(self, sort_by: str, reverse: bool = False) -> None:
        """Reorder the list; "given" restores the command-line order."""
        if sort_by == "given":
            if not self._given_order_available:
                raise ValueError("unknown sort order: given")
        elif sort_by not in SORT_VALUES:
            raise ValueError(f"unknown sort order: {sort_by}")
        with self._lock:
            if sort_by == "given":
                self._all_paths = list(self._given_paths)
                self.order = "given"
                # Argument order has no reversed state; the page only sends
                # reverse=false for given order, and the manifest must match.
                self.reverse = False
            else:
                self._all_paths = sort_images(self._all_paths, sort_by, reverse)
                self.sort_by = sort_by
                self.order = "sort"
                self.reverse = bool(reverse)
            self._apply_filter_locked()
            if sort_by != "given":
                self._save_sort_locked()

    def shuffle(self) -> None:
        """Shuffle the list for this session only; nothing is saved."""
        with self._lock:
            if len(self._all_paths) > 1:
                original = list(self._all_paths)
                for _ in range(8):
                    random.shuffle(self._all_paths)
                    if self._all_paths != original:
                        break
                else:
                    # random.shuffle kept repeating the same order (tiny lists,
                    # or a stubbed RNG); rotate instead so it always changes.
                    self._all_paths = original[1:] + original[:1]
                self.order = "shuffled"
            self._apply_filter_locked()

    def _prune_sessions_locked(self, now: float) -> None:
        expired = [
            token
            for token, last_seen in self._sessions.items()
            if now - last_seen >= SESSION_IDLE_TIMEOUT_SECONDS
        ]
        for token in expired:
            del self._sessions[token]

    def _prune_login_failures_locked(self, now: float) -> None:
        for client in list(self._login_failures):
            attempts = [
                attempt
                for attempt in self._login_failures[client]
                if now - attempt < LOGIN_WINDOW_SECONDS
            ]
            if attempts:
                self._login_failures[client] = attempts
            else:
                del self._login_failures[client]

    def attempt_login(self, client: str, pin: str) -> LoginResult:
        now = self._clock()
        with self._lock:
            self._prune_sessions_locked(now)
            self._prune_login_failures_locked(now)
            attempts = self._login_failures.get(client, [])

            if len(attempts) >= MAX_LOGIN_FAILURES:
                retry_after = max(
                    1, math.ceil(LOGIN_WINDOW_SECONDS - (now - attempts[0]))
                )
                return LoginResult(False, True, retry_after, None)

            if hmac.compare_digest(pin.encode("utf-8"), self.pin.encode("utf-8")):
                self._login_failures.pop(client, None)
                token = secrets.token_urlsafe(32)
                if len(self._sessions) >= MAX_SESSIONS:
                    oldest = min(
                        self._sessions, key=lambda key: self._sessions[key]
                    )
                    del self._sessions[oldest]
                self._sessions[token] = now
                return LoginResult(True, False, 0, token)

            attempts.append(now)
            self._login_failures[client] = attempts
            if len(attempts) >= MAX_LOGIN_FAILURES:
                retry_after = max(
                    1, math.ceil(LOGIN_WINDOW_SECONDS - (now - attempts[0]))
                )
                return LoginResult(False, True, retry_after, None)
            return LoginResult(False, False, 0, None)

    def is_authenticated(self, token: str | None) -> bool:
        if not token:
            return False
        now = self._clock()
        with self._lock:
            self._prune_sessions_locked(now)
            if token not in self._sessions:
                return False
            self._sessions[token] = now
            return True


# ---------------------------------------------------------------------------
# Pages


LOGIN_PAGE_TEMPLATE = textwrap.dedent(
    """\
    <!doctype html>
    <html lang="en">
    <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
    <meta name="color-scheme" content="dark">
    <title>PNG Viewer - PIN required</title>
    <link rel="icon" href="data:,">
    <style>
    :root { color-scheme: dark; font-family: system-ui, -apple-system, "Segoe UI", sans-serif; }
    * { box-sizing: border-box; }
    html, body { min-height: 100%; margin: 0; }
    body {
      min-height: 100vh; min-height: 100dvh; display: grid; place-items: center;
      padding: 1.5rem; background: #151515; color: #e6e6e6;
    }
    .card {
      width: min(100%, 22rem); padding: 1.75rem; border: 1px solid #303030;
      border-radius: 14px; background: #1c1c1c; box-shadow: 0 18px 60px rgba(0, 0, 0, .35);
    }
    h1 { margin: 0 0 .4rem; font-size: 1.25rem; font-weight: 600; }
    p { margin: 0 0 1.25rem; color: #a3a3a3; font-size: .95rem; line-height: 1.45; }
    code { color: #d8d8d8; }
    label { display: block; margin-bottom: .45rem; color: #cfcfcf; font-size: .9rem; }
    input {
      width: 100%; padding: .8rem 1rem; border: 1px solid #454545; border-radius: 9px;
      background: #121212; color: #f5f5f5; font: inherit; font-size: 1.5rem;
      letter-spacing: .3em; text-align: center; outline: none;
    }
    input:focus { border-color: #7aa7ff; box-shadow: 0 0 0 3px rgba(122, 167, 255, .22); }
    button {
      width: 100%; margin-top: 1rem; padding: .75rem 1rem; border: 0; border-radius: 9px;
      background: #e6e6e6; color: #151515; font: inherit; font-weight: 650; cursor: pointer;
    }
    button:hover { background: #fff; }
    button:focus-visible { outline: 2px solid #7aa7ff; outline-offset: 2px; }
    .error {
      margin: 0 0 1rem; padding: .65rem .75rem; border-radius: 8px;
      background: rgba(255, 107, 107, .12); color: #ffb4b4; font-size: .9rem;
    }
    </style>
    </head>
    <body>
    <main class="card">
      <h1>PNG Viewer</h1>
      <p>Enter the PIN from <code>config.yaml</code> to view the images.</p>
      <!--ERROR-->
      <form action="/login" method="post">
        <label for="pin">PIN</label>
        <input id="pin" name="pin" type="password" inputmode="numeric" pattern="[0-9]*" minlength="4" maxlength="12" autocomplete="off" required autofocus>
        <button type="submit">Unlock</button>
      </form>
    </main>
    </body>
    </html>
    """
)


def login_page(error: str | None = None) -> bytes:
    error_html = ""
    if error:
        error_html = (
            '<div class="error" role="alert">' + html.escape(error, quote=True) + "</div>"
        )
    return LOGIN_PAGE_TEMPLATE.replace("<!--ERROR-->", error_html).encode("utf-8")


VIEWER_PAGE = textwrap.dedent(
    r"""
    <!doctype html>
    <html lang="en">
    <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
    <meta name="color-scheme" content="dark">
    <title>PNG Viewer</title>
    <link rel="icon" href="data:,">
    <style>
    :root {
      color-scheme: dark;
      --bg: #151515;
      --panel: #1d1d1d;
      --border: #343434;
      --fg: #e6e6e6;
      --muted: #9e9e9e;
      --accent: #7aa7ff;
      --bar-height: 3.5rem;
      font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
    }
    * { box-sizing: border-box; }
    html, body {
      width: 100%; height: 100%; margin: 0; overflow: hidden;
      background: var(--bg); color: var(--fg);
    }
    [hidden] { display: none !important; }
    body { overscroll-behavior: none; }
    .viewer {
      height: 100vh; height: 100dvh; display: flex; flex-direction: column;
      padding: env(safe-area-inset-top) env(safe-area-inset-right) env(safe-area-inset-bottom) env(safe-area-inset-left);
      background: var(--bg);
    }
    .bar {
      flex: none; height: var(--bar-height); display: flex; align-items: center;
      justify-content: center; position: relative; z-index: 3;
    }
    .position {
      display: inline-flex; align-items: center; gap: .5rem;
      padding: .3rem .75rem; border: 1px solid var(--border); border-radius: 999px;
      background: var(--panel); color: var(--muted); font-size: 1.02rem;
      font-variant-numeric: tabular-nums; line-height: 1;
    }
    .position-input {
      width: 2.5ch; padding: .18rem .3rem; border: 1px solid #4a4a4a; border-radius: 6px;
      background: #121212; color: var(--fg); font: inherit;
      font-variant-numeric: tabular-nums; text-align: center; line-height: 1.2; outline: none;
    }
    .position-input:focus { border-color: var(--accent); box-shadow: 0 0 0 3px rgba(122, 167, 255, .22); }
    .position-input:disabled { opacity: .55; }
    .position-total { white-space: nowrap; }
    .bar-actions {
      position: absolute; right: max(.6rem, env(safe-area-inset-right)); top: 50%;
      transform: translateY(-50%); display: flex; align-items: center; gap: .4rem;
    }
    .sort-toggle {
      display: inline-flex; align-items: center; gap: .35rem;
      height: 2.15rem; padding: 0 .85rem; border: 1px solid var(--border); border-radius: 999px;
      background: var(--panel); color: var(--fg); font: inherit; font-size: .92rem;
      cursor: pointer; touch-action: manipulation;
    }
    .sort-toggle:hover { background: #2a2a2a; }
    .sort-toggle:active { transform: scale(.96); }
    .sort-toggle:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
    .sort-toggle[aria-expanded="true"], .sort-toggle.is-active {
      border-color: var(--accent); color: var(--accent);
    }
    .sort-toggle svg { width: 1.05rem; height: 1.05rem; }
    .sort-panel {
      position: absolute; z-index: 4; top: calc(100% + .25rem);
      right: max(.6rem, env(safe-area-inset-right));
      width: min(17rem, calc(100vw - 1rem)); display: grid; gap: .6rem;
      padding: .85rem; border: 1px solid var(--border); border-radius: 12px;
      background: var(--panel); box-shadow: 0 16px 44px rgba(0, 0, 0, .5); text-align: left;
    }
    .filter-panel {
      width: min(20rem, calc(100vw - 1rem));
      display: flex; flex-direction: column; gap: .6rem;
      max-height: calc(100dvh - var(--bar-height) - env(safe-area-inset-top, 0px) - 1.5rem);
    }
    .filter-status { flex: none; color: var(--muted); font-size: .82rem; }
    /* One scroll area for the whole panel: nested scroll boxes clipped the
       value lists and made the bottom of long categories hard to reach.
       grid-auto-rows keeps each group at its natural height so the list
       overflows and scrolls instead of squeezing groups (overflow: hidden
       lets grid items shrink to zero otherwise). */
    .filter-groups {
      flex: 1 1 auto; min-height: 0; display: grid; gap: .35rem;
      grid-auto-rows: max-content; align-content: start;
      overflow-y: auto; overscroll-behavior: contain;
    }
    .filter-panel .sort-shuffle { flex: none; }
    .filter-group {
      border: 1px solid #3a3a3a; border-radius: 8px; background: #171717; overflow: hidden;
    }
    .filter-group summary {
      padding: .5rem .65rem; cursor: pointer; color: var(--fg); font-size: .92rem;
      user-select: none; -webkit-user-select: none;
    }
    .filter-group summary:focus-visible { outline: 2px solid var(--accent); outline-offset: -2px; }
    .filter-options { display: grid; gap: .1rem; padding: 0 .65rem .55rem; }
    .filter-option {
      display: flex; align-items: center; gap: .5rem; padding: .2rem 0;
      color: #d8d8d8; font-size: .9rem; cursor: pointer;
    }
    .filter-option input {
      width: 1rem; height: 1rem; margin: 0; accent-color: var(--accent); cursor: pointer;
    }
    .sort-label {
      color: var(--muted); font-size: .78rem; text-transform: uppercase;
      letter-spacing: .06em; margin-bottom: -.3rem;
    }
    .sort-select {
      width: 100%; padding: .55rem .6rem; border: 1px solid #4a4a4a; border-radius: 8px;
      background: #121212; color: var(--fg); font: inherit; font-size: .95rem; outline: none;
    }
    .sort-select:focus { border-color: var(--accent); box-shadow: 0 0 0 3px rgba(122, 167, 255, .22); }
    .sort-select:disabled, .sort-shuffle:disabled { opacity: .55; cursor: default; }
    .sort-check {
      display: flex; align-items: center; gap: .5rem; color: var(--fg);
      font-size: .95rem; cursor: pointer;
    }
    .sort-check input {
      width: 1.05rem; height: 1.05rem; margin: 0; accent-color: var(--accent);
      cursor: pointer;
    }
    .sort-check input:disabled { cursor: default; }
    .sort-shuffle {
      padding: .55rem .8rem; border: 1px solid var(--border); border-radius: 8px;
      background: #262626; color: var(--fg); font: inherit; font-size: .95rem;
      font-weight: 600; cursor: pointer; touch-action: manipulation;
    }
    .sort-shuffle:hover { background: #303030; }
    .sort-shuffle:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
    .sort-shuffle.is-active { border-color: var(--accent); color: var(--accent); }
    .stage {
      position: relative; flex: 1 1 auto; min-height: 0; overflow: hidden;
      touch-action: pan-y; user-select: none; -webkit-user-select: none;
    }
    .frame {
      position: absolute; inset: 0; display: flex; align-items: center; justify-content: center;
      padding: 0 clamp(2.75rem, 6vw, 4.5rem) .9rem; pointer-events: none;
    }
    #image {
      display: block; width: 100%; height: 100%; max-width: 100%; max-height: 100%;
      object-fit: contain; opacity: 1; transform: translate3d(0, 0, 0);
      transition: transform 160ms ease, opacity 140ms ease;
      -webkit-user-drag: none; pointer-events: none;
    }
    #image.is-loading { opacity: .28; }
    #image.is-failed { opacity: 0; }
    .stage.is-dragging #image, .stage.is-zooming #image { transition: none; }
    .stage.is-hover-zoomed #image { transform: scale(2); }
    .spinner {
      position: absolute; left: 50%; top: 50%; width: 2.25rem; height: 2.25rem;
      margin: -1.125rem 0 0 -1.125rem;
      border: 3px solid rgba(255, 255, 255, .16); border-top-color: var(--fg);
      border-radius: 50%; animation: spin .8s linear infinite; pointer-events: none;
    }
    @keyframes spin { to { transform: rotate(360deg); } }
    .message {
      position: absolute; left: 50%; top: 50%; transform: translate(-50%, -50%);
      max-width: min(32rem, calc(100% - 8rem)); padding: .8rem 1rem;
      border: 1px solid var(--border); border-radius: 10px;
      background: rgba(24, 24, 24, .92); color: var(--fg); font-size: .98rem;
      line-height: 1.45; text-align: center; overflow-wrap: anywhere; pointer-events: none;
    }
    .name-badge {
      position: absolute; z-index: 1; left: 0; top: 0;
      max-width: calc(100% - .75rem); padding: .3rem .7rem;
      border: 1px solid rgba(255, 255, 255, .14); border-radius: 999px;
      background: rgba(18, 18, 18, .72); color: #f4f4f4;
      font-size: .85rem; font-weight: 600; line-height: 1.25; letter-spacing: .01em;
      white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
      pointer-events: none; backdrop-filter: blur(6px); -webkit-backdrop-filter: blur(6px);
    }
    .nav {
      position: absolute; top: 50%; transform: translateY(-50%); z-index: 2;
      display: grid; place-items: center; width: 3rem; height: 3rem; padding: 0;
      border: 1px solid rgba(255, 255, 255, .14); border-radius: 50%;
      background: rgba(24, 24, 24, .68); color: #f1f1f1; cursor: pointer;
      backdrop-filter: blur(6px); -webkit-backdrop-filter: blur(6px);
      transition: background-color 120ms ease, opacity 120ms ease, transform 120ms ease;
      touch-action: manipulation;
    }
    .nav:hover { background: rgba(52, 52, 52, .9); }
    .nav:active { transform: translateY(-50%) scale(.94); }
    .nav:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
    .nav:disabled { opacity: .25; cursor: default; pointer-events: none; }
    .nav-prev { left: max(.55rem, env(safe-area-inset-left)); }
    .nav-next { right: max(.55rem, env(safe-area-inset-right)); }
    .nav svg { width: 1.5rem; height: 1.5rem; }
    @media (max-height: 480px) {
      :root { --bar-height: 2.9rem; }
      .nav { width: 2.6rem; height: 2.6rem; }
      .frame { padding-bottom: .35rem; }
    }
    @media (max-width: 520px) {
      .sort-toggle span { display: none; }
      .sort-toggle { padding: 0 .6rem; }
    }
    @media (max-width: 420px) {
      .nav { width: 2.6rem; height: 2.6rem; }
      .nav-prev { left: .25rem; }
      .nav-next { right: .25rem; }
      .message { max-width: calc(100% - 6.5rem); }
    }
    /* Phones and other narrow/touch screens: fill the screen width and scroll
       vertically when the image is taller than the stage. The arrows float
       over the image instead of reserving side gutters. */
    @media (max-width: 640px), (pointer: coarse) and (orientation: portrait) {
      body { touch-action: manipulation; }
      .stage { overflow-y: auto; overflow-x: hidden; overscroll-behavior: contain; }
      .frame {
        position: relative; inset: auto; min-height: 100%;
        align-items: flex-start; justify-content: flex-start;
        padding: 0 0 .6rem;
      }
      #image { width: 100%; height: auto; max-height: none; margin: auto 0; }
      /* Double-tap zoom: the image grows to 225% width and the stage scrolls
         in both directions. */
      .stage.is-zoomed { overflow-x: auto; touch-action: pan-x pan-y; }
      .stage.is-zoomed #image { flex: none; width: 225%; max-width: none; }
      .nav { position: fixed; top: calc(50% + var(--bar-height) / 2); }
      .message { position: fixed; top: calc(50% + var(--bar-height) / 2); }
    }
    @media (prefers-reduced-motion: reduce) {
      #image, .nav { transition: none; }
      .spinner { animation: none; }
    }
    </style>
    </head>
    <body>
    <main class="viewer">
      <header class="bar">
        <div class="position" aria-label="Image position">
          <input id="position" class="position-input" type="text" inputmode="numeric" pattern="[0-9]*" autocomplete="off" spellcheck="false" aria-label="Image number" value="1" disabled>
          <span class="position-total" id="total">of &hellip;</span>
        </div>
        <div class="bar-actions">
          <button class="sort-toggle" id="filterButton" type="button" aria-expanded="false" aria-controls="filterPanel" aria-label="Filter images" title="Filter images" hidden>
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 5h16l-6 7v6l-4 2v-8L4 5z"/></svg>
            <span>Filter</span>
          </button>
          <button class="sort-toggle" id="sortButton" type="button" aria-expanded="false" aria-controls="sortPanel" aria-label="Sort and shuffle" title="Sort and shuffle">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 6h16M4 12h10M4 18h6"/></svg>
            <span>Sort</span>
          </button>
        </div>
        <div class="sort-panel" id="sortPanel" role="group" aria-label="Image order" hidden>
          <label class="sort-label" for="sortSelect">Sort by</label>
          <select class="sort-select" id="sortSelect" disabled></select>
          <label class="sort-check"><input id="reverseOrder" type="checkbox" disabled> Reverse order</label>
          <button class="sort-shuffle" id="shuffleButton" type="button" aria-pressed="false" disabled>Shuffle</button>
        </div>
        <div class="sort-panel filter-panel" id="filterPanel" role="group" aria-label="Image filters" hidden>
          <div class="filter-status" id="filterStatus"></div>
          <div class="filter-groups" id="filterGroups"></div>
          <button class="sort-shuffle" id="filterClear" type="button" disabled>Clear filters</button>
        </div>
      </header>
      <section class="stage" id="stage" aria-label="Image viewer">
        <div class="frame">
          <img id="image" alt="" draggable="false">
        </div>
        <div class="name-badge" id="nameBadge" hidden></div>
        <div class="spinner" id="spinner" aria-hidden="true"></div>
        <div class="message" id="message" role="status" hidden>Loading&hellip;</div>
        <button class="nav nav-prev" id="prev" type="button" aria-label="Previous image" title="Previous image (Left arrow)" disabled>
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 18l-6-6 6-6"/></svg>
        </button>
        <button class="nav nav-next" id="next" type="button" aria-label="Next image" title="Next image (Right arrow)" disabled>
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 6l6 6-6 6"/></svg>
        </button>
      </section>
    </main>
    <script>
    (() => {
      'use strict';

      const img = document.getElementById('image');
      const spinner = document.getElementById('spinner');
      const message = document.getElementById('message');
      const stage = document.getElementById('stage');
      const prevButton = document.getElementById('prev');
      const nextButton = document.getElementById('next');
      const positionInput = document.getElementById('position');
      const totalLabel = document.getElementById('total');
      const badge = document.getElementById('nameBadge');
      const sortButton = document.getElementById('sortButton');
      const sortPanel = document.getElementById('sortPanel');
      const sortSelect = document.getElementById('sortSelect');
      const reverseCheck = document.getElementById('reverseOrder');
      const shuffleButton = document.getElementById('shuffleButton');
      const filterButton = document.getElementById('filterButton');
      const filterPanel = document.getElementById('filterPanel');
      const filterGroups = document.getElementById('filterGroups');
      const filterStatus = document.getElementById('filterStatus');
      const filterClear = document.getElementById('filterClear');

      let count = 0;
      let totalCount = 0;
      let names = [];
      let characters = [];
      let current = 0;
      let hasImage = false;
      let listVersion = 0;
      let loadToken = 0;
      let drag = null;
      let lastTap = null;
      let tapStart = null;
      let zoomRestoreScroll = 0;
      let zoomAnimation = null;
      let order = 'sort';
      let sortState = { by: 'name', reverse: false };
      let orderBusy = false;
      let pendingFilter = null;
      let pendingOrder = null;
      let filterSpec = [];
      let filterSignature = '';
      let filterSelection = {};
      const preloads = new Map();
      // Must match the @media rule in the stylesheet that switches the stage
      // to the fit-width, scrollable layout.
      const MOBILE_QUERY = '(max-width: 640px), (pointer: coarse) and (orientation: portrait)';
      const ZOOM_DURATION_MS = 280;
      const ZOOM_EASING = 'cubic-bezier(0.4, 0, 0.2, 1)';

      function isMobileLayout() {
        return window.matchMedia(MOBILE_QUERY).matches;
      }

      function clearHoverZoom() {
        stage.classList.remove('is-hover-zoomed');
      }

      function prefersReducedMotion() {
        return window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      }

      function cancelZoomAnimation() {
        const state = zoomAnimation;
        if (!state) return;
        zoomAnimation = null;
        if (state.frame) window.cancelAnimationFrame(state.frame);
        if (state.timer) window.clearTimeout(state.timer);
        state.animation.onfinish = null;
        try {
          state.animation.cancel();
        } catch (error) {
          // Ignore an animation the browser already finished or cancelled.
        }
        stage.classList.remove('is-zooming');
        img.style.transformOrigin = '';
        img.style.transform = '';
      }

      function startZoomAnimation(scale, originX, originY) {
        // The final layout and scroll position are already in place. Scale
        // the image from its previous visual size around the matching point,
        // then animate back to its natural size so the change is smooth.
        img.style.transform = '';
        img.style.transformOrigin = originX + 'px ' + originY + 'px';
        if (prefersReducedMotion() || typeof img.animate !== 'function') {
          img.style.transformOrigin = '';
          placeNameBadge();
          return;
        }
        stage.classList.add('is-zooming');
        const animation = img.animate(
          [
            { transform: 'scale(' + scale + ')' },
            { transform: 'scale(1)' },
          ],
          { duration: ZOOM_DURATION_MS, easing: ZOOM_EASING }
        );
        const state = { animation, frame: 0, timer: 0 };
        zoomAnimation = state;
        const finish = () => {
          if (zoomAnimation !== state) return;
          zoomAnimation = null;
          if (state.frame) window.cancelAnimationFrame(state.frame);
          if (state.timer) window.clearTimeout(state.timer);
          animation.onfinish = null;
          try {
            animation.cancel();
          } catch (error) {
            // Ignore an animation the browser already finished or cancelled.
          }
          stage.classList.remove('is-zooming');
          img.style.transformOrigin = '';
          placeNameBadge();
        };
        const trackBadge = () => {
          if (zoomAnimation !== state) return;
          placeNameBadge();
          state.frame = window.requestAnimationFrame(trackBadge);
        };
        state.frame = window.requestAnimationFrame(trackBadge);
        animation.onfinish = finish;
        // Also finish on a timer in case animation events are throttled.
        state.timer = window.setTimeout(finish, ZOOM_DURATION_MS + 120);
        placeNameBadge();
      }

      function animateZoomChange(oldRect, finalRect) {
        const scale = finalRect.width > 0 ? oldRect.width / finalRect.width : 1;
        if (!(scale > 0) || Math.abs(scale - 1) < 0.001) {
          placeNameBadge();
          return;
        }
        // Choose the transform origin that makes the scaled final layout
        // exactly cover the previous visual rectangle.
        startZoomAnimation(
          scale,
          (oldRect.left - finalRect.left) / (1 - scale),
          (oldRect.top - finalRect.top) / (1 - scale)
        );
      }

      function imageContentRect() {
        // Layout offsets are not affected by the image's CSS transform, so this
        // stays correct while the image is zoomed or zooming back out.
        const parent = img.offsetParent;
        if (!parent) return null;
        const parentRect = parent.getBoundingClientRect();
        const left = parentRect.left + parent.clientLeft + img.offsetLeft;
        const top = parentRect.top + parent.clientTop + img.offsetTop;
        const width = img.offsetWidth;
        const height = img.offsetHeight;
        const nw = img.naturalWidth;
        const nh = img.naturalHeight;
        if (nw <= 0 || nh <= 0 || width <= 0 || height <= 0) return null;
        // object-fit: contain draws the image centred inside the element box.
        const scale = Math.min(width / nw, height / nh);
        const contentWidth = nw * scale;
        const contentHeight = nh * scale;
        const contentLeft = left + (width - contentWidth) / 2;
        const contentTop = top + (height - contentHeight) / 2;
        return {
          baseLeft: left,
          baseTop: top,
          left: contentLeft,
          top: contentTop,
          right: contentLeft + contentWidth,
          bottom: contentTop + contentHeight,
        };
      }

      function updateHoverZoom(event) {
        if (event.pointerType !== 'mouse' || isMobileLayout()) {
          clearHoverZoom();
          return;
        }
        if (drag !== null) return;
        if (event.target.closest && event.target.closest('button, input, a')) {
          clearHoverZoom();
          return;
        }
        if (img.classList.contains('is-loading') || img.classList.contains('is-failed')) {
          clearHoverZoom();
          return;
        }
        const content = imageContentRect();
        if (!content) {
          clearHoverZoom();
          return;
        }
        const x = event.clientX;
        const y = event.clientY;
        if (x < content.left || x > content.right || y < content.top || y > content.bottom) {
          clearHoverZoom();
          return;
        }
        img.style.transformOrigin = (x - content.baseLeft) + 'px ' + (y - content.baseTop) + 'px';
        stage.classList.add('is-hover-zoomed');
      }

      function toggleZoom(clientX, clientY) {
        if (!isMobileLayout() || img.naturalWidth === 0) return;
        if (zoomAnimation) return;
        if (stage.classList.contains('is-zoomed')) {
          const oldRect = img.getBoundingClientRect();
          stage.classList.remove('is-zoomed');
          stage.scrollLeft = 0;
          stage.scrollTop = zoomRestoreScroll;
          animateZoomChange(oldRect, img.getBoundingClientRect());
          return;
        }
        const oldRect = img.getBoundingClientRect();
        const stageRect = stage.getBoundingClientRect();
        const fx = oldRect.width > 0 ? (clientX - oldRect.left) / oldRect.width : 0.5;
        const fy = oldRect.height > 0 ? (clientY - oldRect.top) / oldRect.height : 0.5;
        zoomRestoreScroll = stage.scrollTop;
        stage.classList.add('is-zoomed');
        // Keep the tapped point under the finger: recompute after the width
        // change has been laid out, then set the scroll offsets.
        const zoomed = img.getBoundingClientRect();
        const contentX = zoomed.left - stageRect.left + stage.scrollLeft;
        const contentY = zoomed.top - stageRect.top + stage.scrollTop;
        stage.scrollLeft = contentX + fx * zoomed.width - (clientX - stageRect.left);
        stage.scrollTop = contentY + fy * zoomed.height - (clientY - stageRect.top);
        animateZoomChange(oldRect, img.getBoundingClientRect());
      }

      function mod(value, modulus) {
        return ((value % modulus) + modulus) % modulus;
      }

      function imageUrl(index) {
        // The version keeps /image/<index> URLs unique per image list: after a
        // filter, sort, or shuffle the same index can point at a different
        // file, and an unchanged URL would leave the old picture on screen.
        return '/image/' + index + '?v=' + listVersion;
      }

      function showMessage(text) {
        message.textContent = text;
        message.hidden = false;
      }

      function hideMessage() {
        message.hidden = true;
        message.textContent = '';
      }

      // Optional display name from the image's PNG 'character' text chunk.
      // Anything other than a non-empty string is treated as "no name".
      function characterName(index) {
        const value = characters[index];
        if (typeof value !== 'string') return null;
        const name = value.trim();
        return name === '' ? null : name;
      }

      function updateNameBadge() {
        const name = characterName(current);
        if (name === null) {
          badge.hidden = true;
          badge.textContent = '';
          return;
        }
        badge.textContent = name;
        badge.hidden = false;
        placeNameBadge();
      }

      function placeNameBadge() {
        if (badge.hidden) return;
        const rect = img.getBoundingClientRect();
        const stageRect = stage.getBoundingClientRect();
        let left = rect.left;
        let top = rect.top;
        let width = rect.width;
        const nw = img.naturalWidth;
        const nh = img.naturalHeight;
        if (nw > 0 && nh > 0 && rect.width > 0 && rect.height > 0) {
          // object-fit: contain draws the image centred inside the box.
          const scale = Math.min(rect.width / nw, rect.height / nh);
          width = nw * scale;
          left = rect.left + (rect.width - width) / 2;
          top = rect.top + (rect.height - nh * scale) / 2;
        }
        const inset = 10;
        badge.style.maxWidth = Math.max(48, Math.round(width - inset * 2)) + 'px';
        badge.style.left = Math.max(4, Math.round(left - stageRect.left + stage.scrollLeft + inset)) + 'px';
        badge.style.top = Math.max(4, Math.round(top - stageRect.top + stage.scrollTop + inset)) + 'px';
      }

      function positionWidth() {
        const digits = Math.max(2, String(Math.max(count, 1)).length);
        return (digits + 1.15) + 'ch';
      }

      function syncPosition() {
        if (count === 0) {
          positionInput.value = '';
          positionInput.disabled = true;
          totalLabel.textContent = 'of 0';
          document.title = 'PNG Viewer';
          prevButton.disabled = true;
          nextButton.disabled = true;
          return;
        }
        positionInput.disabled = false;
        positionInput.value = String(current + 1);
        positionInput.style.width = positionWidth();
        totalLabel.textContent = 'of ' + count;
        document.title = names[current] + ' (' + (current + 1) + ' of ' + count + ') - PNG Viewer';
        const disabled = count <= 1;
        prevButton.disabled = disabled;
        nextButton.disabled = disabled;
      }

      function showEmptyState() {
        loadToken += 1;
        resetDragVisual();
        clearHoverZoom();
        stage.classList.remove('is-zoomed');
        img.onload = null;
        img.onerror = null;
        img.removeAttribute('src');
        img.classList.remove('is-loading');
        img.classList.add('is-failed');
        spinner.hidden = true;
        badge.hidden = true;
        hasImage = false;
        showMessage('No images match the filter.');
        syncPosition();
      }

      function resetDragVisual() {
        stage.classList.remove('is-dragging');
        cancelZoomAnimation();
        img.style.transform = '';
      }

      function prunePreloads() {
        const keep = new Set();
        if (count > 1) {
          keep.add(mod(current + 1, count));
          keep.add(mod(current - 1, count));
        }
        for (const index of Array.from(preloads.keys())) {
          if (!keep.has(index)) preloads.delete(index);
        }
      }

      function preloadNeighbors() {
        if (count <= 1) {
          preloads.clear();
          return;
        }
        prunePreloads();
        for (const index of [mod(current + 1, count), mod(current - 1, count)]) {
          if (index === current || preloads.has(index)) continue;
          const pre = new Image();
          pre.decoding = 'async';
          pre.src = imageUrl(index);
          preloads.set(index, pre);
        }
      }

      async function sessionExpired() {
        try {
          const response = await fetch('/api/manifest', {
            cache: 'no-store',
            credentials: 'same-origin',
          });
          return response.status === 401;
        } catch (error) {
          return false;
        }
      }

      function render() {
        if (count === 0) return;
        hasImage = true;
        const token = ++loadToken;
        const index = current;
        const name = names[index] || ('Image ' + (index + 1));
        resetDragVisual();
        clearHoverZoom();
        stage.classList.remove('is-zoomed');
        stage.scrollLeft = 0;
        stage.scrollTop = 0;
        badge.hidden = true;
        hideMessage();
        img.alt = name;
        img.classList.remove('is-failed');
        img.classList.add('is-loading');
        spinner.hidden = false;

        img.onload = () => {
          if (token !== loadToken) return;
          img.classList.remove('is-loading');
          spinner.hidden = true;
          preloadNeighbors();
          updateNameBadge();
        };
        img.onerror = async () => {
          if (token !== loadToken) return;
          const expired = await sessionExpired();
          if (token !== loadToken) return;
          if (expired) {
            window.location.reload();
            return;
          }
          img.classList.remove('is-loading');
          img.classList.add('is-failed');
          spinner.hidden = true;
          badge.hidden = true;
          showMessage('Could not load ' + name + '.');
          prunePreloads();
        };
        img.src = imageUrl(index);
      }

      function goTo(index) {
        if (count === 0) return;
        const next = mod(index, count);
        if (next === current) {
          syncPosition();
          return;
        }
        current = next;
        syncPosition();
        render();
      }

      function step(delta) {
        goTo(current + delta);
      }

      function restorePosition() {
        if (count > 0) positionInput.value = String(current + 1);
      }

      function buildSortOptions(options) {
        sortSelect.textContent = '';
        for (const option of options) {
          if (!option || typeof option.value !== 'string' || typeof option.label !== 'string') continue;
          const element = document.createElement('option');
          element.value = option.value;
          element.textContent = option.label;
          sortSelect.appendChild(element);
        }
        if (order === 'shuffled') {
          // Shown as its own state so picking the saved criterion again fires
          // a change event and restores the sorted order.
          const element = document.createElement('option');
          element.value = 'shuffled';
          element.textContent = 'Shuffled';
          sortSelect.appendChild(element);
        }
      }

      function syncSortControls() {
        const wanted = order === 'given' ? 'given' : order === 'shuffled' ? 'shuffled' : sortState.by;
        let matched = false;
        for (const option of sortSelect.options) {
          if (option.value === wanted) {
            matched = true;
            break;
          }
        }
        if (matched) sortSelect.value = wanted;
        reverseCheck.checked = sortState.reverse;
        const shuffled = order === 'shuffled';
        shuffleButton.classList.toggle('is-active', shuffled);
        shuffleButton.setAttribute('aria-pressed', shuffled ? 'true' : 'false');
      }

      function setSortPanelOpen(open) {
        sortPanel.hidden = !open;
        sortButton.setAttribute('aria-expanded', open ? 'true' : 'false');
        if (open) setFilterPanelOpen(false);
      }

      function setFilterPanelOpen(open) {
        filterPanel.hidden = !open;
        filterButton.setAttribute('aria-expanded', open ? 'true' : 'false');
        if (open) setSortPanelOpen(false);
      }

      function buildFilterControls(spec) {
        const list = Array.isArray(spec) ? spec : [];
        const signature = JSON.stringify(list);
        if (signature === filterSignature) return;
        filterSignature = signature;
        filterSpec = list;
        filterGroups.textContent = '';
        filterButton.hidden = list.length === 0;
        if (list.length === 0) {
          setFilterPanelOpen(false);
          return;
        }
        for (const category of list) {
          if (
            !category ||
            typeof category.key !== 'string' ||
            typeof category.label !== 'string' ||
            !Array.isArray(category.values)
          ) {
            continue;
          }
          const group = document.createElement('details');
          group.className = 'filter-group';
          group.dataset.key = category.key;
          group.addEventListener('toggle', () => {
            group.dataset.touched = '1';
          });
          const summary = document.createElement('summary');
          summary.dataset.label = category.label;
          summary.textContent = category.label;
          group.appendChild(summary);
          const options = document.createElement('div');
          options.className = 'filter-options';
          for (const option of category.values) {
            if (
              !option ||
              typeof option.value !== 'string' ||
              typeof option.label !== 'string'
            ) {
              continue;
            }
            const row = document.createElement('label');
            row.className = 'filter-option';
            const box = document.createElement('input');
            box.type = 'checkbox';
            box.value = option.value;
            box.addEventListener('change', requestFilter);
            const text = document.createElement('span');
            text.textContent = option.label;
            row.appendChild(box);
            row.appendChild(text);
            options.appendChild(row);
          }
          group.appendChild(options);
          filterGroups.appendChild(group);
        }
      }

      function syncFilterControls() {
        let active = 0;
        for (const group of filterGroups.querySelectorAll('details.filter-group')) {
          const key = group.dataset.key;
          const wanted = filterSelection[key];
          const picked = new Set(Array.isArray(wanted) ? wanted : []);
          let selected = 0;
          for (const box of group.querySelectorAll('input[type="checkbox"]')) {
            const on = picked.has(box.value);
            box.checked = on;
            if (on) selected += 1;
          }
          const summary = group.querySelector('summary');
          if (summary) {
            const base = summary.dataset.label || summary.textContent;
            summary.dataset.label = base;
            summary.textContent = selected ? base + ' (' + selected + ')' : base;
          }
          if (selected && !group.dataset.touched) group.open = true;
          active += selected;
        }
        filterButton.classList.toggle('is-active', active > 0);
        filterStatus.textContent = 'Showing ' + count + ' of ' + totalCount;
        filterClear.disabled = active === 0;
      }

      function readFilterSelection() {
        const selection = {};
        for (const group of filterGroups.querySelectorAll('details.filter-group')) {
          const key = group.dataset.key;
          const values = [];
          for (const box of group.querySelectorAll('input[type="checkbox"]')) {
            if (box.checked) values.push(box.value);
          }
          if (values.length) selection[key] = values;
        }
        return selection;
      }

      function drainRequests() {
        if (orderBusy) return;
        if (pendingFilter !== null) {
          const selection = pendingFilter;
          pendingFilter = null;
          sendFilter(selection);
        } else if (pendingOrder !== null) {
          const request = pendingOrder;
          pendingOrder = null;
          sendOrder(request);
        }
      }

      function requestFilter() {
        if (filterSpec.length === 0) return;
        pendingFilter = readFilterSelection();
        drainRequests();
      }

      function requestOrder(url, payload) {
        pendingOrder = { url, payload };
        drainRequests();
      }

      async function sendFilter(selection) {
        const currentName = hasImage ? names[current] : undefined;
        orderBusy = true;
        filterClear.disabled = true;
        try {
          const data = await postJson('/api/filter', { selection });
          if (data === null) return;
          applyManifest(data, currentName);
        } catch (error) {
          showMessage('Could not apply the filter.');
        } finally {
          orderBusy = false;
          if (pendingFilter === null) syncFilterControls();
          drainRequests();
        }
      }

      function readManifestState(data) {
        listVersion += 1;
        count = data.count;
        totalCount = Number.isInteger(data.total_count) ? data.total_count : data.count;
        names = data.names;
        characters =
          Array.isArray(data.characters) && data.characters.length === data.count
            ? data.characters
            : [];
        filterSelection =
          data.filter_selection && typeof data.filter_selection === 'object'
            ? data.filter_selection
            : {};
        buildFilterControls(data.filters);
        if (pendingFilter === null) syncFilterControls();
        if (data.sort && typeof data.sort.by === 'string') {
          sortState = { by: data.sort.by, reverse: !!data.sort.reverse };
        }
        order = typeof data.order === 'string' ? data.order : 'sort';
        if (Array.isArray(data.sort_options)) buildSortOptions(data.sort_options);
        if (pendingOrder === null) syncSortControls();
        sortSelect.disabled = false;
        reverseCheck.disabled = false;
        shuffleButton.disabled = false;
      }

      function manifestValid(data) {
        return (
          !!data &&
          Number.isInteger(data.count) &&
          data.count >= 0 &&
          Array.isArray(data.names) &&
          data.names.length === data.count
        );
      }

      function applyManifest(data, keepName) {
        if (!manifestValid(data)) throw new Error('Invalid image list');
        const previous = current;
        const previousName = hasImage ? names[previous] : undefined;
        readManifestState(data);
        preloads.clear();
        if (count === 0) {
          current = 0;
          showEmptyState();
          return;
        }
        let nextIndex = typeof keepName === 'string' ? names.indexOf(keepName) : -1;
        if (nextIndex < 0) nextIndex = 0;
        current = nextIndex;
        syncPosition();
        if (hasImage && nextIndex === previous && names[nextIndex] === previousName) {
          preloadNeighbors();
        } else {
          render();
        }
      }

      async function postJson(url, payload) {
        const options = {
          method: 'POST',
          cache: 'no-store',
          credentials: 'same-origin',
          headers: {},
        };
        if (payload !== undefined) {
          options.headers['Content-Type'] = 'application/json';
          options.body = JSON.stringify(payload);
        }
        const response = await fetch(url, options);
        if (response.status === 401) {
          window.location.reload();
          return null;
        }
        if (!response.ok) throw new Error('HTTP ' + response.status);
        return await response.json();
      }

      async function sendOrder(request) {
        orderBusy = true;
        sortSelect.disabled = true;
        reverseCheck.disabled = true;
        shuffleButton.disabled = true;
        const currentName = hasImage ? names[current] : undefined;
        try {
          const data = await postJson(request.url, request.payload);
          if (data === null) return;
          applyManifest(data, currentName);
        } catch (error) {
          syncSortControls();
          showMessage('Could not change the image order.');
        } finally {
          orderBusy = false;
          sortSelect.disabled = false;
          reverseCheck.disabled = false;
          shuffleButton.disabled = false;
          drainRequests();
        }
      }

      sortButton.addEventListener('click', () => {
        setSortPanelOpen(sortPanel.hidden);
      });

      filterButton.addEventListener('click', () => {
        setFilterPanelOpen(filterPanel.hidden);
      });

      filterClear.addEventListener('click', () => {
        for (const box of filterGroups.querySelectorAll('input[type="checkbox"]')) {
          box.checked = false;
        }
        requestFilter();
      });

      sortSelect.addEventListener('change', () => {
        const by = sortSelect.value;
        if (!by || by === 'shuffled') {
          syncSortControls();
          return;
        }
        if (by === 'given') {
          requestOrder('/api/sort', { by: 'given', reverse: false });
          return;
        }
        requestOrder('/api/sort', { by: by, reverse: reverseCheck.checked });
      });

      reverseCheck.addEventListener('change', () => {
        let by = sortSelect.value;
        if (!by || by === 'given' || by === 'shuffled') by = sortState.by;
        requestOrder('/api/sort', { by: by, reverse: reverseCheck.checked });
      });

      shuffleButton.addEventListener('click', () => {
        requestOrder('/api/shuffle');
      });

      document.addEventListener('pointerdown', (event) => {
        if (!sortPanel.hidden) {
          if (!sortPanel.contains(event.target) && !sortButton.contains(event.target)) {
            setSortPanelOpen(false);
          }
        }
        if (!filterPanel.hidden) {
          if (!filterPanel.contains(event.target) && !filterButton.contains(event.target)) {
            setFilterPanelOpen(false);
          }
        }
      });

      function commitPosition() {
        if (count === 0) return;
        const raw = positionInput.value.trim();
        if (!/^\d+$/.test(raw)) {
          restorePosition();
          return;
        }
        const requested = Number(raw);
        const clamped = Math.min(Math.max(requested, 1), count);
        positionInput.value = String(clamped);
        goTo(clamped - 1);
      }

      positionInput.addEventListener('focus', () => {
        window.setTimeout(() => {
          if (document.activeElement === positionInput) positionInput.select();
        }, 0);
      });

      positionInput.addEventListener('input', () => {
        if (count === 0) return;
        const maxDigits = String(count).length;
        const cleaned = positionInput.value.replace(/\D+/g, '').slice(0, maxDigits);
        if (positionInput.value !== cleaned) positionInput.value = cleaned;
      });

      positionInput.addEventListener('keydown', (event) => {
        if (event.key === 'Enter') {
          event.preventDefault();
          commitPosition();
          positionInput.blur();
        } else if (event.key === 'Escape') {
          event.preventDefault();
          restorePosition();
          positionInput.blur();
        }
      });

      positionInput.addEventListener('blur', () => {
        commitPosition();
      });

      prevButton.addEventListener('click', () => step(-1));
      nextButton.addEventListener('click', () => step(1));

      document.addEventListener('keydown', (event) => {
        if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey) return;
        const active = document.activeElement;
        if (
          active &&
          (active.tagName === 'INPUT' || active.tagName === 'SELECT' || active.tagName === 'TEXTAREA')
        ) {
          return;
        }
        if (event.key === 'ArrowLeft') {
          event.preventDefault();
          step(-1);
        } else if (event.key === 'ArrowRight') {
          event.preventDefault();
          step(1);
        }
      });

      document.addEventListener('keydown', (event) => {
        if (event.key !== 'Escape') return;
        if (!sortPanel.hidden) {
          setSortPanelOpen(false);
          sortButton.focus();
        } else if (!filterPanel.hidden) {
          setFilterPanelOpen(false);
          filterButton.focus();
        }
      });

      function finishDrag(event, cancelled) {
        if (!drag || event.pointerId !== drag.id) return;
        const state = drag;
        drag = null;
        try {
          stage.releasePointerCapture(state.id);
        } catch (error) {
          // The pointer may already have been released by the browser.
        }
        if (cancelled || !state.horizontal) {
          resetDragVisual();
          return;
        }
        const dx = event.clientX - state.startX;
        const elapsed = Math.max(1, performance.now() - state.startTime);
        const threshold = Math.min(84, Math.max(48, window.innerWidth * 0.12));
        const flick = Math.abs(dx) > 28 && Math.abs(dx) / elapsed > 0.45;
        resetDragVisual();
        if (dx <= -threshold || (dx < 0 && flick)) {
          step(1);
        } else if (dx >= threshold || (dx > 0 && flick)) {
          step(-1);
        }
      }

      stage.addEventListener('pointerdown', (event) => {
        if (count <= 1) return;
        if (zoomAnimation) return;
        if (stage.classList.contains('is-zoomed')) return;
        if (event.pointerType === 'mouse' && event.button !== 0) return;
        if (event.target.closest('button, input, a')) return;
        if (drag !== null) return;
        drag = {
          id: event.pointerId,
          startX: event.clientX,
          startY: event.clientY,
          startTime: performance.now(),
          horizontal: null,
        };
        try {
          stage.setPointerCapture(event.pointerId);
        } catch (error) {
          // Pointer capture is an enhancement; dragging still works inside the stage.
        }
      });

      stage.addEventListener('pointermove', (event) => {
        if (!drag || event.pointerId !== drag.id) return;
        const dx = event.clientX - drag.startX;
        const dy = event.clientY - drag.startY;
        if (drag.horizontal === null) {
          if (Math.abs(dx) < 9 && Math.abs(dy) < 9) return;
          if (Math.abs(dx) > Math.abs(dy) * 1.15) {
            drag.horizontal = true;
            clearHoverZoom();
            stage.classList.add('is-dragging');
          } else {
            drag = null;
            try {
              stage.releasePointerCapture(event.pointerId);
            } catch (error) {
              // Ignore a pointer that was already released.
            }
            return;
          }
        }
        if (!drag.horizontal) return;
        const limit = Math.max(72, window.innerWidth * 0.38);
        const offset = Math.max(-limit, Math.min(limit, dx));
        img.style.transform = 'translate3d(' + offset + 'px, 0, 0)';
      });

      stage.addEventListener('pointerup', (event) => finishDrag(event, false));
      stage.addEventListener('pointercancel', (event) => finishDrag(event, true));
      stage.addEventListener('lostpointercapture', (event) => {
        if (drag && event.pointerId === drag.id) {
          drag = null;
          resetDragVisual();
        }
      });

      // On larger screens, hovering over the image zooms to 200% around the
      // cursor; moving the cursor pans the zoomed image with it.
      stage.addEventListener('pointermove', updateHoverZoom);
      stage.addEventListener('pointerleave', clearHoverZoom);
      stage.addEventListener('pointercancel', clearHoverZoom);

      // Double-tap toggles the zoom on the fit-width mobile layout.
      stage.addEventListener('pointerdown', (event) => {
        if (zoomAnimation) return;
        if (event.pointerType === 'mouse' && event.button !== 0) return;
        if (event.target.closest('button, input, a')) return;
        tapStart = { id: event.pointerId, x: event.clientX, y: event.clientY, time: performance.now() };
      });

      stage.addEventListener('pointerup', (event) => {
        if (!tapStart || event.pointerId !== tapStart.id) return;
        const start = tapStart;
        tapStart = null;
        const elapsed = performance.now() - start.time;
        const moved = Math.hypot(event.clientX - start.x, event.clientY - start.y);
        if (moved > 12 || elapsed > 400 || !isMobileLayout()) {
          lastTap = null;
          return;
        }
        const now = performance.now();
        if (lastTap && now - lastTap.time < 350 && Math.hypot(start.x - lastTap.x, start.y - lastTap.y) < 40) {
          lastTap = null;
          toggleZoom(start.x, start.y);
        } else {
          lastTap = { time: now, x: start.x, y: start.y };
        }
      });

      stage.addEventListener('pointercancel', () => {
        tapStart = null;
        lastTap = null;
      });

      window.addEventListener('resize', () => {
        clearHoverZoom();
        cancelZoomAnimation();
        placeNameBadge();
      });
      window.addEventListener('blur', clearHoverZoom);

      async function init() {
        try {
          const response = await fetch('/api/manifest', {
            cache: 'no-store',
            credentials: 'same-origin',
          });
          if (response.status === 401) {
            window.location.reload();
            return;
          }
          if (!response.ok) throw new Error('HTTP ' + response.status);
          const data = await response.json();
          if (!manifestValid(data)) {
            throw new Error('Invalid image list');
          }
          readManifestState(data);
          current = 0;
          syncPosition();
          render();
        } catch (error) {
          spinner.hidden = true;
          img.classList.add('is-failed');
          showMessage('Could not load the image list. Reload the page to try again.');
        }
      }

      init();
    })();
    </script>
    </body>
    </html>
    """
).lstrip("\n").encode("utf-8")


# ---------------------------------------------------------------------------
# HTTP server


class ViewerRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "PNGViewer"
    sys_version = ""
    timeout = REQUEST_TIMEOUT_SECONDS

    def _reject_malformed_request(self, requestline: str, message: str) -> bool:
        self.close_connection = True
        self.command = None
        self.request_version = self.protocol_version
        self.requestline = requestline
        # Send the rejection directly instead of via send_error(): send_error()
        # logs a second "code 400, message ..." line for every malformed request.
        self._send_text(
            HTTPStatus.BAD_REQUEST,
            message + "\n",
            {"Connection": "close", "Cache-Control": "no-store"},
        )
        self._linger_after_close()
        return False

    def parse_request(self) -> bool:
        # Keep binary/TLS probes out of the request-line logger, which would
        # otherwise dump the whole ClientHello as escaped hex bytes.
        requestline = self.raw_requestline.rstrip(b"\r\n")
        if requestline.startswith(b"\x16\x03"):
            return self._reject_malformed_request(
                "<HTTPS/TLS request>",
                "HTTPS is not supported; use http:// instead",
            )
        if not requestline.isascii() or any(
            byte < 0x20 or byte == 0x7F for byte in requestline
        ):
            return self._reject_malformed_request(
                "<malformed request>", "Malformed request"
            )
        return super().parse_request()

    def log_message(self, format: str, *args: object) -> None:
        # Browsers often open idle preconnect/keep-alive sockets that never
        # send a request; the handler timeout closes them without an error.
        if (
            format == "Request timed out: %r"
            and args
            and isinstance(args[0], TimeoutError)
        ):
            return
        # Normal requests (especially image preloads) would flood the
        # terminal, but keep errors and failed logins visible.
        if format == '"%s" %s %s' and len(args) >= 2:
            if args[0] == "<HTTPS/TLS request>" and not self.server.should_log_tls_probe(
                self.client_address[0]
            ):
                return
            try:
                status = int(args[1])
            except (TypeError, ValueError):
                status = None
            if status is not None and status < 400:
                return
        super().log_message(format, *args)

    def end_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        # no-referrer makes Chromium send Origin: null on same-origin form
        # submissions, which the login CSRF check would reject.
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        super().end_headers()

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _send_empty(
        self, status: int, headers: dict[str, str] | None = None
    ) -> None:
        self.send_response(status)
        if status not in (HTTPStatus.NO_CONTENT, HTTPStatus.NOT_MODIFIED):
            self.send_header("Content-Length", "0")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()

    def _send_text(
        self, status: int, text: str, headers: dict[str, str] | None = None
    ) -> None:
        self._send_bytes(
            status, text.encode("utf-8"), "text/plain; charset=utf-8", headers
        )

    def _session_token(self) -> str | None:
        raw_cookie = self.headers.get("Cookie")
        if not raw_cookie:
            return None
        cookie = SimpleCookie()
        try:
            cookie.load(raw_cookie)
        except CookieError:
            return None
        morsel = cookie.get(SESSION_COOKIE)
        return morsel.value if morsel is not None else None

    def _host_valid(self) -> bool:
        hosts = self.headers.get_all("Host") or []
        return len(hosts) == 1 and host_header_is_allowed(hosts[0])

    def _origin_valid(self) -> bool:
        origins = self.headers.get_all("Origin") or []
        return not origins or (
            len(origins) == 1 and origin_is_allowed(origins[0])
        )

    def _discard_request_body(self) -> bool:
        """Drain a small request body so closing doesn't reset the response.

        Returns False when the body could not be fully drained (no single
        numeric Content-Length, or larger than MAX_DISCARD_BODY_BYTES); the
        caller should then use _linger_after_close() instead of closing with
        unread bytes still queued.
        """
        raw_lengths = self.headers.get_all("Content-Length") or []
        if not raw_lengths:
            return True
        if len(raw_lengths) != 1:
            return False
        raw_length = raw_lengths[0].strip()
        if not raw_length.isascii() or not raw_length.isdigit():
            return False
        remaining = int(raw_length)
        if remaining > MAX_DISCARD_BODY_BYTES:
            return False
        while remaining > 0:
            chunk = self.rfile.read(min(64 * 1024, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
        return remaining == 0

    def _linger_after_close(self) -> None:
        """Finish a closing response without resetting the connection.

        Closing a socket that still has unread request bytes makes Windows
        send RST instead of FIN, which can discard the error response the
        client has not read yet. Half-close our write side so the response is
        delivered, then briefly read and discard whatever is still in flight.
        """
        try:
            self.wfile.flush()
        except OSError:
            pass
        try:
            self.connection.shutdown(socket.SHUT_WR)
        except OSError:
            return
        deadline = time.monotonic() + LINGER_TIMEOUT_SECONDS
        try:
            self.connection.settimeout(LINGER_POLL_SECONDS)
        except OSError:
            return
        while time.monotonic() < deadline:
            try:
                chunk = self.connection.recv(64 * 1024)
            except socket.timeout:
                continue
            except OSError:
                break
            if not chunk:
                break

    def _reject_request(self, status: int, message: str) -> None:
        drained = self._discard_request_body()
        self.close_connection = True
        self._send_text(
            status,
            message + "\n",
            {"Connection": "close", "Cache-Control": "no-store"},
        )
        if not drained:
            self._linger_after_close()

    def _is_authenticated(self) -> bool:
        return self.server.app.is_authenticated(self._session_token())

    def _require_auth(self) -> bool:
        if self._is_authenticated():
            return True
        self._send_text(
            HTTPStatus.UNAUTHORIZED,
            "Authentication required\n",
            {"Cache-Control": "no-store"},
        )
        return False

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        if not self._host_valid():
            self._reject_request(HTTPStatus.BAD_REQUEST, "Invalid Host header")
            return
        path = urllib.parse.urlsplit(self.path).path
        if path == "/":
            self._handle_index()
        elif path == "/favicon.ico":
            self._send_empty(HTTPStatus.NO_CONTENT)
        elif path == "/api/manifest":
            if not self._require_auth():
                return
            self._send_manifest()
        else:
            match = IMAGE_PATH_RE.fullmatch(path)
            if match is None:
                self._send_text(HTTPStatus.NOT_FOUND, "Not found\n")
                return
            if not self._require_auth():
                return
            self._handle_image(int(match.group(1)))

    def do_POST(self) -> None:
        if not self._host_valid():
            self._reject_request(HTTPStatus.BAD_REQUEST, "Invalid Host header")
            return
        if not self._origin_valid():
            self._reject_request(
                HTTPStatus.FORBIDDEN, "Cross-origin request rejected"
            )
            return
        path = urllib.parse.urlsplit(self.path).path
        if path == "/login":
            self._handle_login()
        elif path == "/api/sort":
            self._handle_sort()
        elif path == "/api/shuffle":
            self._handle_shuffle()
        elif path == "/api/filter":
            self._handle_filter()
        else:
            self._reject_request(HTTPStatus.NOT_FOUND, "Not found")

    def _send_manifest(self) -> None:
        self._send_bytes(
            HTTPStatus.OK,
            self.server.app.manifest,
            "application/json; charset=utf-8",
            {"Cache-Control": "no-store"},
        )

    def _read_api_body(self, limit: int) -> bytes | None:
        """Read a small POST body, or answer 400 and close on a bad length."""
        raw_lengths = self.headers.get_all("Content-Length") or []
        length = -1
        if len(raw_lengths) == 1:
            raw_length = raw_lengths[0].strip()
            if raw_length.isascii() and raw_length.isdigit():
                length = int(raw_length)
        if length < 0 or length > limit:
            drained = self._discard_request_body()
            self.close_connection = True
            self._send_text(
                HTTPStatus.BAD_REQUEST,
                "Invalid request\n",
                {"Cache-Control": "no-store", "Connection": "close"},
            )
            if not drained:
                self._linger_after_close()
            return None
        body = self.rfile.read(length) if length else b""
        if len(body) != length:
            self.close_connection = True
            self._send_text(
                HTTPStatus.BAD_REQUEST,
                "Invalid request\n",
                {"Cache-Control": "no-store", "Connection": "close"},
            )
            return None
        return body

    def _handle_sort(self) -> None:
        body = self._read_api_body(MAX_SORT_BODY_BYTES)
        if body is None:
            return
        if not self._is_authenticated():
            self._send_text(
                HTTPStatus.UNAUTHORIZED,
                "Authentication required\n",
                {"Cache-Control": "no-store"},
            )
            return
        try:
            payload = json.loads(body.decode("utf-8")) if body else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = None
        sort_by = payload.get("by") if isinstance(payload, dict) else None
        reverse = payload.get("reverse", False) if isinstance(payload, dict) else None
        if not isinstance(sort_by, str) or not isinstance(reverse, bool):
            self._send_text(
                HTTPStatus.BAD_REQUEST,
                "Invalid sort request\n",
                {"Cache-Control": "no-store"},
            )
            return
        try:
            self.server.app.set_sort(sort_by, reverse)
        except ValueError as exc:
            self._send_text(
                HTTPStatus.BAD_REQUEST,
                f"{exc}\n",
                {"Cache-Control": "no-store"},
            )
            return
        self._send_manifest()

    def _handle_shuffle(self) -> None:
        if not self._is_authenticated():
            self._discard_request_body()
            self._send_text(
                HTTPStatus.UNAUTHORIZED,
                "Authentication required\n",
                {"Cache-Control": "no-store"},
            )
            return
        self._discard_request_body()
        self.server.app.shuffle()
        self._send_manifest()

    def _handle_filter(self) -> None:
        body = self._read_api_body(MAX_FILTER_BODY_BYTES)
        if body is None:
            return
        if not self._is_authenticated():
            self._send_text(
                HTTPStatus.UNAUTHORIZED,
                "Authentication required\n",
                {"Cache-Control": "no-store"},
            )
            return
        try:
            payload = json.loads(body.decode("utf-8")) if body else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = None
        selection = payload.get("selection") if isinstance(payload, dict) else None
        if not isinstance(selection, dict):
            self._send_text(
                HTTPStatus.BAD_REQUEST,
                "Invalid filter request\n",
                {"Cache-Control": "no-store"},
            )
            return
        try:
            self.server.app.set_filter(selection)
        except ValueError as exc:
            self._send_text(
                HTTPStatus.BAD_REQUEST,
                f"{exc}\n",
                {"Cache-Control": "no-store"},
            )
            return
        self._send_manifest()

    def _handle_index(self) -> None:
        if self._is_authenticated():
            body = VIEWER_PAGE
        else:
            body = login_page()
        self._send_bytes(
            HTTPStatus.OK,
            body,
            "text/html; charset=utf-8",
            {"Cache-Control": "no-store"},
        )

    def _handle_login(self) -> None:
        raw_lengths = self.headers.get_all("Content-Length") or []
        length = -1
        if len(raw_lengths) == 1:
            raw_length = raw_lengths[0].strip()
            if raw_length.isascii() and raw_length.isdigit():
                length = int(raw_length)
        if length < 0 or length > MAX_LOGIN_BODY_BYTES:
            drained = self._discard_request_body()
            self.close_connection = True
            self._send_bytes(
                HTTPStatus.BAD_REQUEST,
                login_page("Invalid request."),
                "text/html; charset=utf-8",
                {"Cache-Control": "no-store", "Connection": "close"},
            )
            if not drained:
                self._linger_after_close()
            return

        body = self.rfile.read(length) if length else b""
        if len(body) != length:
            self.close_connection = True
            self._send_bytes(
                HTTPStatus.BAD_REQUEST,
                login_page("Invalid request."),
                "text/html; charset=utf-8",
                {"Cache-Control": "no-store", "Connection": "close"},
            )
            return
        try:
            fields = urllib.parse.parse_qs(
                body.decode("utf-8"), keep_blank_values=True
            )
        except UnicodeDecodeError:
            fields = {}
        pin = fields.get("pin", [""])[0]
        result = self.server.app.attempt_login(self.client_address[0], pin)

        if result.ok and result.token is not None:
            # The session cookie is intentionally not marked Secure: the viewer
            # uses plain HTTP on the local network.
            cookie = (
                f"{SESSION_COOKIE}={result.token}; Path=/; HttpOnly; SameSite=Strict"
            )
            self._send_empty(
                HTTPStatus.SEE_OTHER,
                {
                    "Location": "/",
                    "Set-Cookie": cookie,
                    "Cache-Control": "no-store",
                },
            )
        elif result.throttled:
            unit = "second" if result.retry_after == 1 else "seconds"
            error = f"Too many attempts. Try again in {result.retry_after} {unit}."
            self._send_bytes(
                HTTPStatus.TOO_MANY_REQUESTS,
                login_page(error),
                "text/html; charset=utf-8",
                {
                    "Cache-Control": "no-store",
                    "Retry-After": str(result.retry_after),
                },
            )
        else:
            self._send_bytes(
                HTTPStatus.UNAUTHORIZED,
                login_page("Incorrect PIN. Try again."),
                "text/html; charset=utf-8",
                {"Cache-Control": "no-store"},
            )

    def _handle_image(self, index: int) -> None:
        paths = self.server.app.paths
        if index < 0 or index >= len(paths):
            self._send_text(HTTPStatus.NOT_FOUND, "Image not found\n")
            return

        try:
            file = paths[index].open("rb")
        except OSError:
            self._send_text(HTTPStatus.NOT_FOUND, "Image could not be read\n")
            return
        try:
            info = os.fstat(file.fileno())
        except OSError:
            file.close()
            self._send_text(HTTPStatus.NOT_FOUND, "Image could not be read\n")
            return

        with file:
            etag = f'"{info.st_size:x}-{info.st_mtime_ns:x}"'
            if self.headers.get("If-None-Match", "").strip() == etag:
                # Close the handle before sending: the `with` block only exits
                # after the response is on the wire, and until then Windows
                # keeps the file locked (which races with deleting the image).
                file.close()
                self._send_empty(
                    HTTPStatus.NOT_MODIFIED,
                    {"ETag": etag, "Cache-Control": "private, no-cache"},
                )
                return

            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(info.st_size))
            self.send_header("Cache-Control", "private, no-cache")
            self.send_header("ETag", etag)
            self.end_headers()
            if self.command == "HEAD":
                return
            remaining = info.st_size
            try:
                while remaining > 0:
                    chunk = file.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True
            if remaining > 0:
                # The file shrank after fstat(); closing avoids leaving a
                # Content-Length mismatch on a reusable HTTP/1.1 connection.
                self.close_connection = True


class WebViewerServer(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR can let two servers bind the same port, which
    # would defeat detecting that the saved port is already in use.
    allow_reuse_address = os.name != "nt"

    def __init__(
        self,
        server_address: tuple[str, int],
        app: ViewerApp,
        handler: type[BaseHTTPRequestHandler] = ViewerRequestHandler,
    ) -> None:
        self.app = app
        self._tls_log_lock = threading.Lock()
        self._tls_log_last: dict[str, float] = {}
        super().__init__(server_address, handler)

    def should_log_tls_probe(self, client_address: str) -> bool:
        """Rate-limit HTTPS probes, which browsers retry in bursts."""
        now = time.monotonic()
        with self._tls_log_lock:
            last = self._tls_log_last.get(client_address)
            if last is not None and now - last < TLS_LOG_INTERVAL_SECONDS:
                return False
            if len(self._tls_log_last) >= 256:
                oldest = min(self._tls_log_last, key=self._tls_log_last.get)
                del self._tls_log_last[oldest]
            self._tls_log_last[client_address] = now
            return True

    def handle_error(self, request: object, client_address: object) -> None:
        # Browsers and phones routinely drop connections mid-request (closing
        # the page, navigating between images, or a Wi-Fi hiccup). Those show
        # up as ConnectionError subclasses such as ConnectionResetError
        # (WinError 10054) and are not server failures, so don't dump a
        # traceback for them.
        if isinstance(sys.exc_info()[1], ConnectionError):
            return
        super().handle_error(request, client_address)


@dataclass(frozen=True)
class BindResult:
    server: WebViewerServer
    port: int
    reused: bool
    state_saved: bool


def bind_viewer_server(
    app: ViewerApp,
    host: str = DEFAULT_HOST,
    preferred_port: int | None = None,
    state_file: Path | None = None,
) -> BindResult:
    """Reuse preferred_port when possible, otherwise bind a fresh free port."""
    server: WebViewerServer | None = None
    reused = False
    if preferred_port is not None and MIN_PORT <= preferred_port <= MAX_PORT:
        try:
            server = WebViewerServer((host, preferred_port), app)
            reused = True
        except OSError:
            server = None

    if server is None:
        server = WebViewerServer((host, 0), app)

    port = server.server_address[1]
    state_saved = False
    if not reused and state_file is not None:
        state_saved = save_saved_port(state_file, port)
    return BindResult(server, port, reused, state_saved)


# ---------------------------------------------------------------------------
# Startup


def is_usable_lan_ipv4(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return (
        ip.version == 4
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_unspecified
        and not ip.is_multicast
    )


def lan_ipv4_addresses() -> list[str]:
    """Return non-loopback IPv4 addresses that may be reachable from a phone."""
    found: list[str] = []

    def add(address: str) -> None:
        if is_usable_lan_ipv4(address) and address not in found:
            found.append(address)

    # Connecting a UDP socket sends no packets, but asks the OS which local
    # address it would use for the default route.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("10.255.255.255", 1))
            add(probe.getsockname()[0])
    except OSError:
        pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            add(info[4][0])
    except OSError:
        pass
    return found


def startup_message(port: int, pin_setup: PinSetup, config_file: Path) -> str:
    lines = [f"Web viewer is running on port {port}:", f"  This computer: http://127.0.0.1:{port}/"]
    addresses = lan_ipv4_addresses()
    if addresses:
        for address in addresses:
            lines.append(f"  Phone / Wi-Fi:  http://{address}:{port}/")
    else:
        lines.append(
            f"  Phone / Wi-Fi:  http://<this-computer's-Wi-Fi-IP>:{port}/ (no LAN address detected)"
        )
    lines.append(f"  PIN: configured as web.pin in {config_file}")
    if pin_setup.generated:
        if pin_setup.persisted:
            lines.append("  A new PIN was generated and saved to config.yaml.")
        else:
            lines.append(f"  A new PIN was generated for this run: {pin_setup.pin}")
            lines.append(
                f"  Could not save it; add web.pin: \"{pin_setup.pin}\" to {config_file}."
            )
    lines.append("Press Ctrl+C to stop.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="View PNG images in a web browser on this computer and your local network."
    )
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
        "--no-browser",
        action="store_true",
        help="do not open the local viewer URL in the default browser",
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
            paths, _index = collect_folder_images(input_paths[0], sort_by, reverse)
            initial_sorted = True
        else:
            paths = collect_image_files(input_paths)
            initial_sorted = False
    except ViewerError as exc:
        parser.error(str(exc))

    pin_setup = ensure_web_pin(
        config, config_file, allow_save=config_can_be_saved
    )
    filters_file = filter_config_path()
    filters = load_filters(filters_file)
    app = ViewerApp(
        paths,
        pin_setup.pin,
        sort_by=sort_by,
        reverse=reverse,
        initial_sorted=initial_sorted,
        config_file=config_file,
        config=config,
        allow_config_save=config_can_be_saved,
        filters=filters,
    )

    state_file = state_path()
    saved_port = load_saved_port(state_file)
    try:
        result = bind_viewer_server(app, DEFAULT_HOST, saved_port, state_file)
    except OSError as exc:
        print(f"web_viewer.py: cannot start server: {exc}", file=sys.stderr)
        return 1

    server = result.server
    if result.reused:
        print(f"web_viewer.py: using saved port {result.port}.", flush=True)
    elif saved_port is None:
        suffix = "and saved it for next time." if result.state_saved else "for this run."
        print(
            f"web_viewer.py: selected random port {result.port} {suffix}",
            flush=True,
        )
    else:
        suffix = "and saved it." if result.state_saved else "(could not save the new port)."
        print(
            f"web_viewer.py: saved port {saved_port} is unavailable; "
            f"switched to {result.port} {suffix}",
            flush=True,
        )

    print(startup_message(result.port, pin_setup, config_file), flush=True)
    if filters_file is not None:
        print(
            f"Filters: {len(filters)} categor{'y' if len(filters) == 1 else 'ies'} "
            f"from {filters_file.name}",
            flush=True,
        )
    if not args.no_browser:
        try:
            webbrowser.open(f"http://127.0.0.1:{result.port}/")
        except Exception as exc:  # pragma: no cover - browser integration is best effort
            print(f"web_viewer.py: cannot open browser: {exc}", file=sys.stderr)

    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\nStopped.", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
