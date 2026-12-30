from __future__ import annotations

import http.client
import io
import json
import socket
import tempfile
import threading
import time
import unittest
import urllib.parse
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image, PngImagePlugin

from viewer import (
    default_config,
    load_config,
    load_config_with_status,
    save_config,
)
from web_viewer import (
    LOGIN_WINDOW_SECONDS,
    MAX_LOGIN_FAILURES,
    MAX_SESSIONS,
    REQUEST_TIMEOUT_SECONDS,
    SESSION_COOKIE,
    SESSION_IDLE_TIMEOUT_SECONDS,
    ViewerApp,
    ViewerRequestHandler,
    WebViewerServer,
    bind_viewer_server,
    ensure_web_pin,
    generate_web_pin,
    load_saved_port,
    login_page,
    read_character_name,
    save_saved_port,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class ServerTestCase(unittest.TestCase):
    PIN = "246810"

    def make_paths(self, names: tuple[str, ...] = ("one.png", "two.png", "three.png")) -> list[Path]:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        folder = Path(directory.name)
        paths: list[Path] = []
        for index, name in enumerate(names):
            path = folder / name
            path.write_bytes(f"png-bytes-{index}".encode("ascii"))
            paths.append(path.resolve())
        return paths

    def start_server(
        self,
        paths: list[Path] | None = None,
        pin: str | None = None,
        clock: FakeClock | None = None,
    ) -> tuple[WebViewerServer, ViewerApp]:
        if paths is None:
            paths = self.make_paths()
        self.app = ViewerApp(paths, pin or self.PIN, clock or time.monotonic)
        self.server = WebViewerServer(("127.0.0.1", 0), self.app)
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.port = self.server.server_address[1]
        return self.server, self.app

    def stop_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(
        self,
        method: str,
        path: str,
        body: bytes | str | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, http.client.HTTPMessage, bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            data = response.read()
            return response.status, response.headers, data
        finally:
            connection.close()

    def login(self, pin: str | None = None) -> tuple[int, http.client.HTTPMessage, str]:
        body = urllib.parse.urlencode({"pin": self.PIN if pin is None else pin})
        status, headers, _data = self.request(
            "POST",
            "/login",
            body=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        set_cookie = headers.get("Set-Cookie", "")
        cookie = set_cookie.split(";", 1)[0] if set_cookie else ""
        return status, headers, cookie


class AuthenticationTests(ServerTestCase):
    def test_unauthenticated_index_shows_pin_form_without_filenames(self) -> None:
        self.start_server(self.make_paths(("private-photo.png",)))

        status, headers, body = self.request("GET", "/")

        self.assertEqual(status, 200)
        self.assertIn(b'<form action="/login" method="post">', body)
        self.assertIn(b'type="password"', body)
        self.assertNotIn(b"private-photo.png", body)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(headers.get("Referrer-Policy"), "same-origin")
        self.assertEqual(headers.get("X-Frame-Options"), "DENY")
        self.assertIn("default-src 'none'", headers.get("Content-Security-Policy", ""))

    def test_manifest_and_images_require_login(self) -> None:
        self.start_server()

        for path in ("/api/manifest", "/image/0", "/image/999"):
            with self.subTest(path=path):
                status, _headers, body = self.request("GET", path)
                self.assertEqual(status, 401)
                self.assertNotIn(b"png-bytes", body)

    def test_wrong_pin_is_rejected_without_cookie(self) -> None:
        self.start_server()

        status, headers, cookie = self.login("000000")

        self.assertEqual(status, 401)
        self.assertIsNone(headers.get("Set-Cookie"))
        self.assertEqual(cookie, "")

    def test_correct_pin_unlocks_manifest_and_images(self) -> None:
        self.start_server(self.make_paths(("zeta.png", "alpha.png")))

        status, headers, cookie = self.login()

        self.assertEqual(status, 303)
        self.assertEqual(headers.get("Location"), "/")
        self.assertIn(f"{SESSION_COOKIE}=", cookie)
        set_cookie = headers.get("Set-Cookie", "")
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Strict", set_cookie)
        self.assertIn("Path=/", set_cookie)
        self.assertNotIn("Secure", set_cookie)

        auth = {"Cookie": cookie}
        status, _headers, body = self.request("GET", "/api/manifest", headers=auth)
        self.assertEqual(status, 200)
        manifest = json.loads(body)
        self.assertEqual(manifest["count"], 2)
        self.assertEqual(manifest["names"], ["zeta.png", "alpha.png"])
        self.assertEqual(manifest["characters"], [None, None])
        self.assertEqual(manifest["order"], "sort")
        self.assertEqual(manifest["sort"], {"by": "name", "reverse": False})
        self.assertEqual(
            [option["value"] for option in manifest["sort_options"]],
            ["name", "created", "modified", "size"],
        )

        status, headers, body = self.request("GET", "/image/1", headers=auth)
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "image/png")
        self.assertEqual(body, b"png-bytes-1")

        status, _headers, _body = self.request("GET", "/image/2", headers=auth)
        self.assertEqual(status, 404)

    def test_authenticated_index_serves_the_viewer(self) -> None:
        self.start_server()
        _status, _headers, cookie = self.login()

        status, _headers, body = self.request("GET", "/", headers={"Cookie": cookie})

        self.assertEqual(status, 200)
        self.assertIn(b'id="position"', body)
        self.assertIn(b'id="prev"', body)
        self.assertIn(b'id="next"', body)
        self.assertIn(b"pointerdown", body)
        self.assertIn(b"is-hover-zoomed", body)
        self.assertIn(b"function updateHoverZoom(event)", body)
        self.assertIn(b"async function sessionExpired()", body)
        self.assertIn(b"const expired = await sessionExpired();", body)
        self.assertNotIn(b'<form action="/login"', body)

    def test_mobile_zoom_animation_is_served(self) -> None:
        self.start_server()
        _status, _headers, cookie = self.login()

        status, _headers, body = self.request("GET", "/", headers={"Cookie": cookie})

        self.assertEqual(status, 200)
        self.assertIn(b"function startZoomAnimation", body)
        self.assertIn(b"function cancelZoomAnimation", body)
        self.assertIn(b"img.animate(", body)
        self.assertIn(b"prefers-reduced-motion: reduce", body)
        self.assertIn(b"width: 225%", body)

    def test_head_requests_return_headers_without_a_body(self) -> None:
        self.start_server(self.make_paths(("one.png",)))
        _status, _headers, cookie = self.login()
        auth = {"Cookie": cookie}

        for path in ("/", "/api/manifest", "/image/0", "/missing"):
            with self.subTest(path=path):
                get_status, get_headers, get_body = self.request(
                    "GET", path, headers=auth
                )
                head_status, head_headers, head_body = self.request(
                    "HEAD", path, headers=auth
                )
                self.assertEqual(head_status, get_status)
                self.assertEqual(head_body, b"")
                self.assertEqual(
                    head_headers.get("Content-Length"), str(len(get_body))
                )
                self.assertEqual(
                    head_headers.get("Content-Type"), get_headers.get("Content-Type")
                )
                if path == "/image/0":
                    self.assertEqual(head_headers.get("ETag"), get_headers.get("ETag"))

        status, headers, body = self.request("HEAD", "/favicon.ico", headers=auth)
        self.assertEqual(status, 204)
        self.assertEqual(body, b"")
        self.assertIsNone(headers.get("Content-Length"))

    def test_unknown_session_cookie_is_rejected(self) -> None:
        self.start_server()

        status, _headers, _body = self.request(
            "GET", "/api/manifest", headers={"Cookie": f"{SESSION_COOKIE}=not-a-session"}
        )

        self.assertEqual(status, 401)

    def test_login_is_rate_limited_per_client_and_recovers(self) -> None:
        clock = FakeClock()
        self.start_server(clock=clock)

        for attempt in range(1, MAX_LOGIN_FAILURES):
            with self.subTest(attempt=attempt):
                status, _headers, _cookie = self.login("000000")
                self.assertEqual(status, 401)

        status, headers, _cookie = self.login("000000")
        self.assertEqual(status, 429)
        self.assertEqual(headers.get("Retry-After"), "60")

        status, headers, _cookie = self.login()
        self.assertEqual(status, 429)
        self.assertEqual(headers.get("Retry-After"), "60")

        clock.advance(59)
        status, headers, _cookie = self.login()
        self.assertEqual(status, 429)
        self.assertEqual(headers.get("Retry-After"), "1")

        clock.advance(2)
        status, _headers, cookie = self.login()
        self.assertEqual(status, 303)
        self.assertTrue(cookie.startswith(f"{SESSION_COOKIE}="))

    def test_images_revalidate_with_etag_and_report_missing_files(self) -> None:
        paths = self.make_paths(("one.png",))
        self.start_server(paths)
        _status, _headers, cookie = self.login()
        auth = {"Cookie": cookie}

        status, headers, body = self.request("GET", "/image/0", headers=auth)
        self.assertEqual(status, 200)
        self.assertEqual(body, b"png-bytes-0")
        etag = headers.get("ETag")
        self.assertTrue(etag)

        status, _headers, body = self.request(
            "GET", "/image/0", headers={**auth, "If-None-Match": etag}
        )
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")

        paths[0].unlink()
        status, _headers, _body = self.request("GET", "/image/0", headers=auth)
        self.assertEqual(status, 404)

    def test_only_listed_indices_are_served(self) -> None:
        self.start_server()
        _status, _headers, cookie = self.login()
        auth = {"Cookie": cookie}

        for path in (
            "/image/../config.yaml",
            "/image/0/extra",
            "/image/-1",
            "/config.yaml",
            "/api/manifest/extra",
        ):
            with self.subTest(path=path):
                status, _headers, _body = self.request("GET", path, headers=auth)
                self.assertEqual(status, 404)

    def test_login_error_text_is_escaped(self) -> None:
        page = login_page("<script>alert(1)</script>")

        self.assertIn(b"&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertNotIn(b"<script>alert(1)</script>", page)

    def test_oversized_image_index_is_not_found(self) -> None:
        self.start_server()
        _status, _headers, cookie = self.login()
        auth = {"Cookie": cookie}

        for digits in ("9" * 10, "9" * 5000):
            with self.subTest(digits=len(digits)):
                with redirect_stderr(io.StringIO()):
                    status, _headers, _body = self.request(
                        "GET", "/image/" + digits, headers=auth
                    )
                self.assertEqual(status, 404)

    def test_oversized_login_body_is_rejected_and_closes_connection(self) -> None:
        self.start_server()
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request(
                "POST",
                "/login",
                body="pin=246810&pad=" + "x" * 2000,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            response = connection.getresponse()
            response.read()
            self.assertEqual(response.status, 400)
            self.assertTrue(response.will_close)
        finally:
            connection.close()

    def test_malformed_content_length_is_rejected(self) -> None:
        self.start_server()
        status, headers, _body = self.request(
            "POST",
            "/login",
            body=b"pin=246810",
            headers={
                "Content-Length": "1_0",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(status, 400)
        self.assertEqual(headers.get("Connection"), "close")

    def test_malformed_content_length_error_survives_a_late_body(self) -> None:
        # A body arriving after the headers must not turn the 400 into a
        # connection reset when the server closes the socket.
        self.start_server()
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(
                (
                    "POST /login HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{self.port}\r\n"
                    "Content-Type: application/x-www-form-urlencoded\r\n"
                    "Content-Length: 1_0\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii")
            )
            time.sleep(0.05)
            sock.sendall(b"pin=246810")
            chunks = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
        response = b"".join(chunks)
        self.assertTrue(response.startswith(b"HTTP/1.1 400"), response[:80])

    def test_oversized_login_body_keeps_the_error_response_readable(self) -> None:
        self.start_server()
        body = b"pin=246810&pad=" + b"x" * (70 * 1024)
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(
                (
                    "POST /login HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{self.port}\r\n"
                    "Content-Type: application/x-www-form-urlencoded\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii")
                + body
            )
            chunks = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
        response = b"".join(chunks)
        self.assertTrue(response.startswith(b"HTTP/1.1 400"), response[:80])

    def test_unknown_post_closes_connection_with_body(self) -> None:
        self.start_server()
        status, headers, _body = self.request(
            "POST", "/unknown", body=b"unread-body"
        )
        self.assertEqual(status, 404)
        self.assertEqual(headers.get("Connection"), "close")

    def test_rejected_post_with_body_returns_its_error_response(self) -> None:
        self.start_server()
        status, headers, body = self.request(
            "POST",
            "/login",
            body=b"pin=246810",
            headers={
                "Host": "evil.example",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(status, 400)
        self.assertEqual(headers.get("Connection"), "close")
        self.assertIn(b"Invalid Host header", body)

    def test_short_image_read_closes_connection(self) -> None:
        paths = self.make_paths(("one.png",))
        self.start_server(paths)
        _status, _headers, cookie = self.login()
        fake_info = SimpleNamespace(st_size=111, st_mtime_ns=1)
        with patch("web_viewer.os.fstat", return_value=fake_info):
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
                sock.sendall(
                    (
                        "GET /image/0 HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{self.port}\r\n"
                        f"Cookie: {cookie}\r\n"
                        "Connection: keep-alive\r\n"
                        "\r\n"
                    ).encode("ascii")
                )
                chunks = []
                while True:
                    data = sock.recv(4096)
                    if not data:
                        break
                    chunks.append(data)
        response = b"".join(chunks)
        self.assertTrue(response.startswith(b"HTTP/1.1 200"))
        self.assertIn(b"Content-Length: 111", response)
        self.assertTrue(response.endswith(b"png-bytes-0"))


class CharacterNameTests(ServerTestCase):
    def _write_png(self, path: Path, chunk: tuple[str, str, str] | None = None) -> Path:
        """Write a small PNG, optionally with one text chunk (kind, key, value)."""
        image = Image.new("RGB", (4, 4), (10, 20, 30))
        if chunk is None:
            image.save(path)
            return path
        kind, key, value = chunk
        info = PngImagePlugin.PngInfo()
        if kind == "itxt":
            info.add_itxt(key, value)
        elif kind == "ztxt":
            info.add_text(key, value, zip=True)
        else:
            info.add_text(key, value)
        image.save(path, pnginfo=info)
        return path

    def test_manifest_reports_names_and_nulls(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        folder = Path(directory.name)
        named = self._write_png(folder / "alpha.png", ("itxt", "character", "Augustina"))
        unnamed = self._write_png(folder / "beta.png")
        broken = folder / "gamma.png"
        broken.write_bytes(b"not a png at all")
        self.start_server([named.resolve(), unnamed.resolve(), broken.resolve()])
        _status, _headers, cookie = self.login()

        status, _headers, body = self.request(
            "GET", "/api/manifest", headers={"Cookie": cookie}
        )

        self.assertEqual(status, 200)
        manifest = json.loads(body)
        self.assertEqual(manifest["names"], ["alpha.png", "beta.png", "gamma.png"])
        self.assertEqual(manifest["characters"], ["Augustina", None, None])

    def test_read_character_name_handles_chunk_variants(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        folder = Path(directory.name)
        cases = {
            "text.png": ("text", "character", "Tessa"),
            "itxt.png": ("itxt", "character", "Zo\u00eb"),
            "ztxt.png": ("ztxt", "character", "Mina"),
            "upper.png": ("text", "Character", "Nora"),
        }
        paths = {name: self._write_png(folder / name, spec) for name, spec in cases.items()}
        blank = self._write_png(folder / "blank.png", ("text", "character", "   "))
        other_key = self._write_png(folder / "other.png", ("text", "name", "Not the key"))
        truncated = folder / "truncated.png"
        truncated.write_bytes(paths["text.png"].read_bytes()[:40])

        self.assertEqual(read_character_name(paths["text.png"]), "Tessa")
        self.assertEqual(read_character_name(paths["itxt.png"]), "Zo\u00eb")
        self.assertEqual(read_character_name(paths["ztxt.png"]), "Mina")
        self.assertEqual(read_character_name(paths["upper.png"]), "Nora")
        self.assertIsNone(read_character_name(blank))
        self.assertIsNone(read_character_name(other_key))
        self.assertIsNone(read_character_name(truncated))
        self.assertIsNone(read_character_name(folder / "missing.png"))

    def test_oversized_or_multiline_names_are_normalised_or_dropped(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        folder = Path(directory.name)
        multiline = self._write_png(folder / "multi.png", ("text", "character", "  Ana\n Maria  "))
        too_long = self._write_png(folder / "long.png", ("text", "character", "x" * 81))

        self.assertEqual(read_character_name(multiline), "Ana Maria")
        self.assertIsNone(read_character_name(too_long))

    def test_viewer_page_has_name_badge(self) -> None:
        self.start_server()
        _status, _headers, cookie = self.login()

        status, _headers, body = self.request("GET", "/", headers={"Cookie": cookie})

        self.assertEqual(status, 200)
        self.assertIn(b'id="nameBadge"', body)
        self.assertIn(b"function updateNameBadge()", body)
        self.assertIn(b"function placeNameBadge()", body)


class OrderingTests(ServerTestCase):
    """Sorting and session shuffle for the web viewer."""

    def make_sized_paths(self) -> list[Path]:
        """Three PNG-named files in explicit order b, a, c with sizes 30, 10, 20."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        folder = Path(directory.name)
        paths: list[Path] = []
        for name, size in (("b.png", 30), ("a.png", 10), ("c.png", 20)):
            path = folder / name
            path.write_bytes(b"x" * size)
            paths.append(path.resolve())
        return paths

    def sort_headers(self, cookie: str) -> dict[str, str]:
        return {"Cookie": cookie, "Content-Type": "application/json"}

    def test_manifest_reports_sort_state_and_options(self) -> None:
        self.start_server()
        _status, _headers, cookie = self.login()

        status, _headers, body = self.request(
            "GET", "/api/manifest", headers={"Cookie": cookie}
        )

        self.assertEqual(status, 200)
        manifest = json.loads(body)
        self.assertEqual(manifest["order"], "sort")
        self.assertEqual(manifest["sort"], {"by": "name", "reverse": False})
        self.assertEqual(
            manifest["sort_options"],
            [
                {"value": "name", "label": "Name"},
                {"value": "created", "label": "Date created/changed"},
                {"value": "modified", "label": "Date modified"},
                {"value": "size", "label": "Size"},
            ],
        )

    def test_sort_and_shuffle_require_login(self) -> None:
        self.start_server()

        for path in ("/api/sort", "/api/shuffle"):
            status, _headers, _body = self.request(
                "POST",
                path,
                body=b"{}",
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(status, 401, path)

    def test_sort_endpoint_reorders_images_and_serves_them_in_new_order(self) -> None:
        self.start_server(self.make_sized_paths())
        _status, _headers, cookie = self.login()
        headers = self.sort_headers(cookie)

        status, _headers, body = self.request(
            "POST", "/api/sort", body=json.dumps({"by": "size"}), headers=headers
        )

        self.assertEqual(status, 200)
        manifest = json.loads(body)
        self.assertEqual(manifest["names"], ["a.png", "c.png", "b.png"])
        self.assertEqual(manifest["order"], "sort")
        self.assertEqual(manifest["sort"], {"by": "size", "reverse": False})

        _status, _headers, body = self.request(
            "GET", "/image/0", headers={"Cookie": cookie}
        )
        self.assertEqual(body, b"x" * 10)
        _status, _headers, body = self.request(
            "GET", "/image/2", headers={"Cookie": cookie}
        )
        self.assertEqual(body, b"x" * 30)

        _status, _headers, body = self.request(
            "GET", "/api/manifest", headers={"Cookie": cookie}
        )
        self.assertEqual(json.loads(body)["names"], ["a.png", "c.png", "b.png"])

        status, _headers, body = self.request(
            "POST",
            "/api/sort",
            body=json.dumps({"by": "size", "reverse": True}),
            headers=headers,
        )
        self.assertEqual(status, 200)
        manifest = json.loads(body)
        self.assertEqual(manifest["names"], ["b.png", "c.png", "a.png"])
        self.assertEqual(manifest["sort"], {"by": "size", "reverse": True})

    def test_sort_endpoint_rejects_bad_requests_without_changing_order(self) -> None:
        self.start_server()
        _status, _headers, cookie = self.login()
        headers = self.sort_headers(cookie)

        for body in (
            b"",
            b"not json",
            b"[]",
            b'{"by": 5}',
            b'{"by": "size", "reverse": "yes"}',
            b'{"by": "colour"}',
            b'{"by": "given"}',
        ):
            status, _headers, _body = self.request(
                "POST", "/api/sort", body=body, headers=headers
            )
            self.assertEqual(status, 400, body)

        status, _headers, _body = self.request(
            "POST", "/api/sort", body=b"x" * 2000, headers=headers
        )
        self.assertEqual(status, 400)

        status, _headers, body = self.request(
            "GET", "/api/manifest", headers={"Cookie": cookie}
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["names"], ["one.png", "two.png", "three.png"])

    def test_sort_endpoint_rejects_cross_origin_requests(self) -> None:
        self.start_server()
        _status, _headers, cookie = self.login()
        headers = self.sort_headers(cookie)
        headers["Origin"] = "http://evil.example"

        status, _headers, _body = self.request(
            "POST", "/api/sort", body=b'{"by": "size"}', headers=headers
        )

        self.assertEqual(status, 403)

    def test_shuffle_endpoint_reorders_for_the_session_only(self) -> None:
        self.start_server(self.make_sized_paths())
        _status, _headers, cookie = self.login()
        headers = self.sort_headers(cookie)

        with patch("web_viewer.random.shuffle", side_effect=lambda items: items.reverse()):
            status, _headers, body = self.request(
                "POST", "/api/shuffle", headers=headers
            )

        self.assertEqual(status, 200)
        manifest = json.loads(body)
        self.assertEqual(manifest["names"], ["c.png", "a.png", "b.png"])
        self.assertEqual(manifest["order"], "shuffled")
        self.assertEqual(manifest["sort"], {"by": "name", "reverse": False})

        _status, _headers, body = self.request(
            "GET", "/image/0", headers={"Cookie": cookie}
        )
        self.assertEqual(body, b"x" * 20)

        status, _headers, body = self.request(
            "POST", "/api/sort", body=b'{"by": "name"}', headers=headers
        )
        self.assertEqual(status, 200)
        manifest = json.loads(body)
        self.assertEqual(manifest["names"], ["a.png", "b.png", "c.png"])
        self.assertEqual(manifest["order"], "sort")

    def test_shuffle_always_changes_the_order(self) -> None:
        self.start_server(self.make_sized_paths())

        with patch("web_viewer.random.shuffle", side_effect=lambda items: None):
            status, _headers, body = self.request(
                "POST",
                "/api/shuffle",
                headers=self.sort_headers(self.login()[2]),
            )

        self.assertEqual(status, 200)
        manifest = json.loads(body)
        self.assertEqual(manifest["order"], "shuffled")
        self.assertEqual(manifest["names"], ["a.png", "c.png", "b.png"])

    def test_sort_saves_config_when_saving_is_allowed(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        config_file = Path(directory.name) / "config.yaml"
        config = default_config()
        config["custom"] = "kept"
        app = ViewerApp(
            self.make_sized_paths(),
            self.PIN,
            sort_by="name",
            config_file=config_file,
            config=config,
            allow_config_save=True,
        )

        app.set_sort("modified", True)

        saved = load_config(config_file)
        self.assertEqual(saved["sort"], {"by": "modified", "reverse": True})
        self.assertEqual(saved["custom"], "kept")

        app.shuffle()
        self.assertEqual(load_config(config_file)["sort"]["by"], "modified")

    def test_sort_does_not_save_config_when_saving_is_disabled(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        config_file = Path(directory.name) / "config.yaml"
        config = default_config()
        app = ViewerApp(
            self.make_sized_paths(),
            self.PIN,
            config_file=config_file,
            config=config,
            allow_config_save=False,
        )

        app.set_sort("size", False)

        self.assertFalse(config_file.exists())
        self.assertEqual([path.name for path in app.paths], ["a.png", "c.png", "b.png"])

    def test_explicit_file_lists_offer_and_restore_given_order(self) -> None:
        paths = self.make_sized_paths()
        app = ViewerApp(paths, self.PIN, initial_sorted=False)

        manifest = json.loads(app.manifest)
        self.assertEqual(manifest["order"], "given")
        self.assertEqual(manifest["names"], ["b.png", "a.png", "c.png"])
        self.assertEqual(
            [option["value"] for option in manifest["sort_options"]],
            ["given", "name", "created", "modified", "size"],
        )

        app.set_sort("name", False)
        self.assertEqual([path.name for path in app.paths], ["a.png", "b.png", "c.png"])
        self.assertEqual(json.loads(app.manifest)["order"], "sort")

        app.set_sort("given", False)
        self.assertEqual([path.name for path in app.paths], ["b.png", "a.png", "c.png"])
        self.assertEqual(json.loads(app.manifest)["order"], "given")

        with self.assertRaises(ValueError):
            app.set_sort("bogus", False)

    def test_sorted_apps_reject_given_order(self) -> None:
        app = ViewerApp(self.make_sized_paths(), self.PIN)

        with self.assertRaises(ValueError):
            app.set_sort("given", False)

    def test_given_order_ignores_reverse(self) -> None:
        paths = self.make_sized_paths()
        app = ViewerApp(paths, self.PIN, initial_sorted=False)

        app.set_sort("given", True)

        manifest = json.loads(app.manifest)
        self.assertEqual(manifest["order"], "given")
        self.assertEqual(manifest["sort"], {"by": "name", "reverse": False})
        self.assertEqual(manifest["names"], ["b.png", "a.png", "c.png"])

    def test_viewer_page_has_sort_controls(self) -> None:
        self.start_server()
        _status, _headers, cookie = self.login()

        status, _headers, body = self.request("GET", "/", headers={"Cookie": cookie})

        self.assertEqual(status, 200)
        for marker in (
            b'id="sortButton"',
            b'id="sortSelect"',
            b'id="reverseOrder"',
            b'id="shuffleButton"',
            b"function applyManifest",
            b"/api/sort",
            b"/api/shuffle",
            b"element.textContent = 'Shuffled'",
            b"let pendingFilter = null;",
            b"let pendingOrder = null;",
            b"function drainRequests()",
        ):
            self.assertIn(marker, body)


class RequestValidationTests(ServerTestCase):
    def test_foreign_host_header_is_rejected(self) -> None:
        self.start_server()

        status, headers, body = self.request(
            "GET", "/", headers={"Host": "evil.example"}
        )

        self.assertEqual(status, 400)
        self.assertEqual(headers.get("Connection"), "close")
        self.assertIn(b"Invalid Host header", body)

    def test_local_and_ip_host_headers_are_accepted(self) -> None:
        self.start_server()

        for host in (
            "127.0.0.1",
            f"127.0.0.1:{self.port}",
            "localhost",
            f"localhost:{self.port}",
            "my-pc.local",
            f"my-pc.local:{self.port}",
            "viewer.localhost",
            f"viewer.localhost:{self.port}",
        ):
            with self.subTest(host=host):
                status, _headers, _body = self.request(
                    "GET", "/", headers={"Host": host}
                )
                self.assertEqual(status, 200)

    def test_cross_origin_login_is_rejected(self) -> None:
        self.start_server()
        body = urllib.parse.urlencode({"pin": self.PIN})

        for origin in ("http://evil.example", "null"):
            with self.subTest(origin=origin):
                status, headers, _body = self.request(
                    "POST",
                    "/login",
                    body=body,
                    headers={
                        "Content-Type": "application/x-www-form-urlencoded",
                        "Origin": origin,
                    },
                )
                self.assertEqual(status, 403)
                self.assertIsNone(headers.get("Set-Cookie"))

        status, headers, _body = self.request(
            "POST",
            "/login",
            body=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": f"http://127.0.0.1:{self.port}",
            },
        )
        self.assertEqual(status, 303)
        self.assertIn(f"{SESSION_COOKIE}=", headers.get("Set-Cookie", ""))

    def test_handler_has_request_timeout(self) -> None:
        self.assertEqual(ViewerRequestHandler.timeout, REQUEST_TIMEOUT_SECONDS)

    def test_tls_and_binary_requests_are_logged_without_hex_dumps(self) -> None:
        self.start_server()
        cases = (
            (b"\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03" + b"\xff" * 32, "HTTPS/TLS"),
            (b"\x00\x01\x02\x03\xff\xfe\r\n\r\n", "malformed request"),
        )
        for payload, expected in cases:
            with self.subTest(expected=expected):
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    chunks = []
                    with socket.create_connection(
                        ("127.0.0.1", self.port), timeout=5
                    ) as sock:
                        sock.sendall(payload)
                        sock.shutdown(socket.SHUT_WR)
                        while True:
                            data = sock.recv(4096)
                            if not data:
                                break
                            chunks.append(data)
                    for _ in range(50):
                        if expected in stderr.getvalue():
                            break
                        time.sleep(0.02)
                response = b"".join(chunks)
                output = stderr.getvalue()
                self.assertTrue(response.startswith(b"HTTP/1.1 400"))
                self.assertIn(expected, output)
                self.assertNotIn("code 400", output)
                self.assertNotIn("\\x16", output)
                self.assertNotIn("Bad request syntax", output)
                self.assertNotIn("Traceback", output)

    def send_tls_probe(self) -> bytes:
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(b"\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03" + b"\xff" * 32)
            sock.shutdown(socket.SHUT_WR)
            chunks = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
        return b"".join(chunks)

    def test_repeated_tls_probes_are_logged_once_per_window(self) -> None:
        self.start_server()
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            for _ in range(4):
                response = self.send_tls_probe()
                self.assertTrue(response.startswith(b"HTTP/1.1 400"))
        output = stderr.getvalue()
        self.assertEqual(output.count("<HTTPS/TLS request>"), 1)
        self.assertNotIn("code 400", output)

    def test_tls_probe_is_logged_again_after_window(self) -> None:
        self.start_server()
        with patch("web_viewer.TLS_LOG_INTERVAL_SECONDS", 0.0):
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                for _ in range(2):
                    response = self.send_tls_probe()
                    self.assertTrue(response.startswith(b"HTTP/1.1 400"))
        self.assertEqual(stderr.getvalue().count("<HTTPS/TLS request>"), 2)


class ViewerStateTests(unittest.TestCase):
    def test_idle_sessions_expire_and_are_pruned(self) -> None:
        clock = FakeClock()
        app = ViewerApp([Path("one.png")], "123456", clock)
        result = app.attempt_login("192.0.2.1", "123456")
        self.assertTrue(result.ok)
        token = result.token
        self.assertIsNotNone(token)
        self.assertTrue(app.is_authenticated(token))

        clock.advance(SESSION_IDLE_TIMEOUT_SECONDS - 1)
        self.assertTrue(app.is_authenticated(token))
        clock.advance(SESSION_IDLE_TIMEOUT_SECONDS + 1)
        self.assertFalse(app.is_authenticated(token))
        self.assertEqual(len(app._sessions), 0)

    def test_stale_login_failures_are_pruned_for_other_clients(self) -> None:
        clock = FakeClock()
        app = ViewerApp([Path("one.png")], "123456", clock)
        app.attempt_login("192.0.2.1", "000000")
        self.assertIn("192.0.2.1", app._login_failures)

        clock.advance(LOGIN_WINDOW_SECONDS + 1)
        app.attempt_login("192.0.2.2", "000000")
        self.assertNotIn("192.0.2.1", app._login_failures)

    def test_session_count_is_capped(self) -> None:
        app = ViewerApp([Path("one.png")], "123456")
        tokens = []
        for _ in range(200):
            result = app.attempt_login("192.0.2.1", "123456")
            self.assertTrue(result.ok)
            tokens.append(result.token)

        self.assertLessEqual(len(app._sessions), MAX_SESSIONS)
        self.assertFalse(app.is_authenticated(tokens[0]))
        self.assertTrue(app.is_authenticated(tokens[-1]))


class ConnectionErrorReportingTests(ServerTestCase):
    def test_idle_connection_timeouts_are_not_logged(self) -> None:
        with patch.object(ViewerRequestHandler, "timeout", 0.05):
            self.start_server()
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                with socket.create_connection(
                    ("127.0.0.1", self.port), timeout=5
                ) as sock:
                    time.sleep(0.2)
                    try:
                        sock.recv(1)
                    except ConnectionError:
                        pass
                time.sleep(0.05)
            self.assertEqual(stderr.getvalue(), "")

    def test_dropped_client_connections_are_not_logged(self) -> None:
        server, _app = self.start_server()

        for error_type in (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            with self.subTest(error=error_type.__name__):
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    try:
                        raise error_type(10054, "connection dropped")
                    except ConnectionError:
                        server.handle_error(None, ("127.0.0.1", 12345))
                self.assertEqual(stderr.getvalue(), "")

    def test_other_server_errors_are_still_logged(self) -> None:
        server, _app = self.start_server()

        stderr = io.StringIO()
        with redirect_stderr(stderr):
            try:
                raise RuntimeError("boom")
            except RuntimeError:
                server.handle_error(None, ("127.0.0.1", 12345))

        self.assertIn("RuntimeError: boom", stderr.getvalue())

    def test_successful_requests_are_not_logged_but_errors_are(self) -> None:
        self.start_server(self.make_paths(("one.png",)))
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            status, _headers, _body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertEqual(stderr.getvalue(), "")

        with redirect_stderr(stderr):
            status, _headers, _body = self.request("GET", "/missing")
        self.assertEqual(status, 404)
        self.assertIn("GET /missing", stderr.getvalue())


class PinSetupTests(unittest.TestCase):
    def test_existing_pin_is_used_without_saving(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config_file = Path(directory) / "config.yaml"
            config = default_config()
            config["web"]["pin"] = "012345"
            save_config(config_file, config)
            before = config_file.read_text(encoding="utf-8")

            with patch("web_viewer.save_config") as save:
                setup = ensure_web_pin(config, config_file)

            self.assertEqual(setup.pin, "012345")
            self.assertFalse(setup.generated)
            self.assertTrue(setup.persisted)
            save.assert_not_called()
            self.assertEqual(config_file.read_text(encoding="utf-8"), before)

    def test_missing_pin_is_generated_and_saved_preserving_other_settings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config_file = Path(directory) / "config.yaml"
            config = default_config()
            config["future"] = {"enabled": True}
            config_file.write_text("future:\n  enabled: true\n", encoding="utf-8")
            loaded = load_config(config_file)

            setup = ensure_web_pin(loaded, config_file)

            self.assertTrue(setup.generated)
            self.assertTrue(setup.persisted)
            self.assertRegex(setup.pin, r"^[1-9][0-9]{5}$")
            reloaded = load_config(config_file)
            self.assertEqual(reloaded["web"]["pin"], setup.pin)
            self.assertEqual(reloaded["future"], {"enabled": True})

    def test_generated_pin_is_returned_even_when_saving_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config_file = Path(directory) / "config.yaml"
            config = default_config()

            with patch("web_viewer.save_config", return_value=False):
                setup = ensure_web_pin(config, config_file)

            self.assertTrue(setup.generated)
            self.assertFalse(setup.persisted)
            self.assertRegex(setup.pin, r"^[1-9][0-9]{5}$")
            self.assertEqual(config["web"]["pin"], setup.pin)

    def test_generated_pins_are_six_digits_without_a_leading_zero(self) -> None:
        for _ in range(20):
            self.assertRegex(generate_web_pin(), r"^[1-9][0-9]{5}$")

    def test_malformed_config_is_not_overwritten_when_generating_pin(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config_file = Path(directory) / "config.yaml"
            original = "web: [unclosed\n"
            config_file.write_text(original, encoding="utf-8")
            with redirect_stderr(io.StringIO()):
                config, can_save = load_config_with_status(config_file)

            self.assertFalse(can_save)
            setup = ensure_web_pin(config, config_file, allow_save=can_save)

            self.assertTrue(setup.generated)
            self.assertFalse(setup.persisted)
            self.assertEqual(config_file.read_text(encoding="utf-8"), original)


class PortStateTests(unittest.TestCase):
    def test_missing_state_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(load_saved_port(Path(directory) / "missing.json"))

    def test_save_and_load_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "web_viewer.json"

            self.assertTrue(save_saved_port(path, 54321))

            self.assertEqual(load_saved_port(path), 54321)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"port": 54321})
            self.assertFalse(path.with_name(path.name + ".tmp").exists())

    def test_corrupt_or_invalid_state_is_ignored(self) -> None:
        cases = (
            "{not json",
            "[]",
            '{"port": true}',
            '{"port": "54321"}',
            '{"port": 80}',
            '{"port": 70000}',
            "{}",
        )
        for text in cases:
            with self.subTest(text=text), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "web_viewer.json"
                path.write_text(text, encoding="utf-8")
                stderr = io.StringIO()

                with redirect_stderr(stderr):
                    port = load_saved_port(path)

                self.assertIsNone(port)
                self.assertIn("web_viewer.py:", stderr.getvalue())

    def test_save_error_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "web_viewer.json"
            stderr = io.StringIO()

            with patch("web_viewer.Path.write_text", side_effect=OSError("disk full")):
                with redirect_stderr(stderr):
                    saved = save_saved_port(path, 54321)

            self.assertFalse(saved)
            self.assertIn("cannot save port state", stderr.getvalue())
            self.assertFalse(path.exists())


class BindTests(unittest.TestCase):
    def make_app(self) -> ViewerApp:
        return ViewerApp([Path("one.png")], "123456")

    def test_first_bind_picks_and_saves_a_free_port(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_file = Path(directory) / "web_viewer.json"
            result = bind_viewer_server(self.make_app(), "127.0.0.1", None, state_file)
            self.addCleanup(result.server.server_close)

            self.assertFalse(result.reused)
            self.assertTrue(result.state_saved)
            self.assertGreaterEqual(result.port, 1024)
            self.assertEqual(load_saved_port(state_file), result.port)
            self.assertEqual(result.server.server_address[1], result.port)

    def test_saved_port_is_reused_when_available(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_file = Path(directory) / "web_viewer.json"
            first = bind_viewer_server(self.make_app(), "127.0.0.1", None, state_file)
            port = first.port
            first.server.server_close()

            second = bind_viewer_server(self.make_app(), "127.0.0.1", port, state_file)
            self.addCleanup(second.server.server_close)

            self.assertTrue(second.reused)
            self.assertEqual(second.port, port)
            self.assertFalse(second.state_saved)
            self.assertEqual(load_saved_port(state_file), port)

    def test_occupied_saved_port_falls_back_and_updates_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_file = Path(directory) / "web_viewer.json"
            blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.addCleanup(blocker.close)
            blocker.bind(("127.0.0.1", 0))
            blocker.listen(1)
            blocked_port = blocker.getsockname()[1]

            result = bind_viewer_server(
                self.make_app(), "127.0.0.1", blocked_port, state_file
            )
            self.addCleanup(result.server.server_close)

            self.assertFalse(result.reused)
            self.assertNotEqual(result.port, blocked_port)
            self.assertTrue(result.state_saved)
            self.assertEqual(load_saved_port(state_file), result.port)


if __name__ == "__main__":
    unittest.main()
