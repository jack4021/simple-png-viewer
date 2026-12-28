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
from unittest.mock import patch

from viewer import default_config, load_config, save_config
from web_viewer import (
    MAX_LOGIN_FAILURES,
    SESSION_COOKIE,
    ViewerApp,
    WebViewerServer,
    bind_viewer_server,
    ensure_web_pin,
    generate_web_pin,
    load_saved_port,
    login_page,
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
        self.assertEqual(json.loads(body), {"count": 2, "names": ["zeta.png", "alpha.png"]})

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
        self.assertNotIn(b'<form action="/login"', body)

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
