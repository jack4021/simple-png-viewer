from __future__ import annotations

import http.client
import io
import json
import tempfile
import threading
import unittest
import urllib.parse
from contextlib import redirect_stderr
from pathlib import Path

from PIL import Image, PngImagePlugin

from web_viewer import (
    FilterCategory,
    FilterValue,
    ViewerApp,
    WebViewerServer,
    filter_config_path,
    load_filters,
    parse_filters,
    read_png_text_chunks,
)

PIN = "246810"


def write_png(path: Path, chunks: dict[str, str] | None = None) -> Path:
    """Write a small PNG with the given text chunks (iTXt)."""
    image = Image.new("RGB", (4, 4), (10, 20, 30))
    if not chunks:
        image.save(path)
        return path
    info = PngImagePlugin.PngInfo()
    for key, value in chunks.items():
        info.add_itxt(key, value)
    image.save(path, pnginfo=info)
    return path


def parse_yaml(text: str) -> list[FilterCategory]:
    directory = tempfile.TemporaryDirectory()
    try:
        path = Path(directory.name) / "filters.yaml"
        path.write_text(text, encoding="utf-8")
        return load_filters(path)
    finally:
        directory.cleanup()


class FilterConfigTests(unittest.TestCase):
    def test_yaml_file_defines_categories_and_values(self) -> None:
        categories = parse_yaml(
            "filters:\n"
            "  color:\n"
            "    label: Main color\n"
            "    chunk: color\n"
            "  batch:\n"
            "    chunk: batch\n"
            "    values: [b1, b2]\n"
            "  finish:\n"
            "    label: Finish\n"
            "    chunk: comment\n"
            "    values:\n"
            "      matte: matte finish\n"
            "      glossy: glossy finish\n"
        )

        self.assertEqual([c.key for c in categories], ["color", "batch", "finish"])
        self.assertEqual(categories[0].label, "Main color")
        self.assertEqual(categories[0].values, ())
        self.assertEqual(categories[1].label, "batch")
        self.assertEqual(
            categories[1].values,
            (
                FilterValue("b1", "b1", "b1", exact=True),
                FilterValue("b2", "b2", "b2", exact=True),
            ),
        )
        self.assertEqual(
            categories[2].values,
            (
                FilterValue("matte", "matte", "matte finish", exact=False),
                FilterValue("glossy", "glossy", "glossy finish", exact=False),
            ),
        )

    def test_json_file_loads_the_same_categories(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "filters.json"
        path.write_text(
            json.dumps(
                {
                    "filters": {
                        "size": {
                            "label": "Size",
                            "chunk": "size",
                            "values": ["small", "large"],
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        categories = load_filters(path)

        self.assertEqual(len(categories), 1)
        self.assertEqual(categories[0].key, "size")
        self.assertEqual(categories[0].label, "Size")
        self.assertEqual([v.value for v in categories[0].values], ["small", "large"])

    def test_empty_and_missing_files_yield_no_filters(self) -> None:
        self.assertEqual(load_filters(None), [])
        self.assertEqual(parse_yaml(""), [])
        self.assertEqual(parse_yaml("# just a comment\n"), [])
        self.assertEqual(parse_yaml("filters: {}\n"), [])
        self.assertEqual(parse_yaml("filters:\n"), [])
        self.assertEqual(load_filters(Path("does-not-exist.yaml")), [])

    def test_malformed_files_are_reported_and_ignored(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            broken = parse_yaml("filters: [unclosed\n")
            wrong_shape = parse_yaml("- one\n- two\n")
            bad_filters = parse_yaml("filters: [a, b]\n")
        self.assertEqual(broken, [])
        self.assertEqual(wrong_shape, [])
        self.assertEqual(bad_filters, [])
        self.assertIn("ignoring invalid filter file", stderr.getvalue())
        self.assertIn("must be a mapping", stderr.getvalue())

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "filters.json"
        path.write_text("{not json", encoding="utf-8")
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(load_filters(path), [])
        self.assertIn("ignoring invalid filter file", stderr.getvalue())

    def test_bad_entries_are_skipped_without_dropping_good_ones(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            categories = parse_filters(
                {
                    "filters": {
                        "no_chunk": {"label": "Missing chunk"},
                        "blank_chunk": {"chunk": "   "},
                        "not_mapping": ["color"],
                        "bad_label": {"chunk": "color", "label": 5},
                        "bad_values": {"chunk": "color", "values": 5},
                        "bad_value_items": {"chunk": "color", "values": ["ok", 3]},
                        "": {"chunk": "color"},
                        "good": {"chunk": " Color ", "label": "  Main   color "},
                    }
                }
            )

        self.assertEqual([c.key for c in categories], ["good"])
        self.assertEqual(categories[0].label, "Main color")
        self.assertEqual(categories[0].chunk, "Color")
        self.assertIn("skipped", stderr.getvalue())

    def test_duplicate_values_are_removed(self) -> None:
        categories = parse_yaml(
            "filters:\n"
            "  color:\n"
            "    chunk: color\n"
            "    values: [red, red, blue]\n"
        )
        self.assertEqual([v.value for v in categories[0].values], ["red", "blue"])

    def test_filter_config_path_prefers_yaml_then_json(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        folder = Path(directory.name)
        self.assertIsNone(filter_config_path(folder))
        json_file = folder / "filters.json"
        json_file.write_text("{}", encoding="utf-8")
        self.assertEqual(filter_config_path(folder), json_file)
        yaml_file = folder / "filters.yaml"
        yaml_file.write_text("", encoding="utf-8")
        self.assertEqual(filter_config_path(folder), yaml_file)


class FilterAppTestCase(unittest.TestCase):
    FILTERS = (
        FilterCategory("color", "Color", "color", ()),
        FilterCategory(
            "size",
            "Size",
            "size",
            (
                FilterValue("small", "small", "small", exact=True),
                FilterValue("large", "large", "large", exact=True),
            ),
        ),
        FilterCategory(
            "finish",
            "Finish",
            "comment",
            (
                FilterValue("matte", "Matte", "matte finish", exact=False),
                FilterValue("glossy", "Glossy", "glossy finish", exact=False),
            ),
        ),
        FilterCategory(
            "batch",
            "Batch",
            "batch",
            (
                FilterValue("b1", "b1", "b1", exact=True),
                FilterValue("b2", "b2", "b2", exact=True),
                FilterValue("b3", "b3", "b3", exact=True),
            ),
        ),
    )

    def make_folder(self) -> dict[str, Path]:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        folder = Path(directory.name)
        paths = {
            "a": write_png(
                folder / "a.png",
                {
                    "character": "Alice",
                    "color": "red",
                    "size": "small",
                    "comment": "A matte finish sample.",
                    "batch": "b1",
                },
            ),
            "b": write_png(
                folder / "b.png",
                {
                    "color": "blue",
                    "size": "small",
                    "comment": "A glossy finish sample.",
                    "batch": "b2",
                },
            ),
            "c": write_png(
                folder / "c.png",
                {
                    "character": "Cara",
                    "color": "red",
                    "size": "large",
                    "comment": "Plain sample.",
                    "batch": "b2",
                },
            ),
            "d": write_png(folder / "d.png"),
        }
        return {key: path.resolve() for key, path in paths.items()}

    def make_app(self, paths: list[Path], filters=FILTERS) -> ViewerApp:
        return ViewerApp(paths, PIN, filters=list(filters))

    def manifest(self, app: ViewerApp) -> dict:
        return json.loads(app.manifest)


class FilterAppTests(FilterAppTestCase):
    def test_manifest_exposes_categories_with_discovered_values(self) -> None:
        paths = self.make_folder()
        app = self.make_app([paths["a"], paths["b"], paths["c"], paths["d"]])

        manifest = self.manifest(app)

        self.assertEqual(manifest["count"], 4)
        self.assertEqual(manifest["total_count"], 4)
        self.assertEqual(manifest["filter_selection"], {})
        self.assertEqual(
            [category["key"] for category in manifest["filters"]],
            ["color", "size", "finish", "batch"],
        )
        color = manifest["filters"][0]
        self.assertEqual(color["label"], "Color")
        self.assertEqual(
            color["values"],
            [
                {"value": "blue", "label": "blue"},
                {"value": "red", "label": "red"},
            ],
        )
        self.assertEqual(
            [option["value"] for option in manifest["filters"][2]["values"]],
            ["matte", "glossy"],
        )

    def test_exact_filter_narrows_paths_and_manifest(self) -> None:
        paths = self.make_folder()
        app = self.make_app([paths["a"], paths["b"], paths["c"], paths["d"]])

        app.set_filter({"color": ["red"]})

        self.assertEqual(app.paths, [paths["a"], paths["c"]])
        manifest = self.manifest(app)
        self.assertEqual(manifest["count"], 2)
        self.assertEqual(manifest["total_count"], 4)
        self.assertEqual(manifest["names"], ["a.png", "c.png"])
        self.assertEqual(manifest["characters"], ["Alice", "Cara"])
        self.assertEqual(manifest["filter_selection"], {"color": ["red"]})

    def test_values_within_a_category_are_combined_with_or(self) -> None:
        paths = self.make_folder()
        app = self.make_app([paths["a"], paths["b"], paths["c"], paths["d"]])

        app.set_filter({"size": ["small", "large"]})

        self.assertEqual(app.paths, [paths["a"], paths["b"], paths["c"]])

    def test_categories_are_combined_with_and(self) -> None:
        paths = self.make_folder()
        app = self.make_app([paths["a"], paths["b"], paths["c"], paths["d"]])

        app.set_filter({"color": ["red"], "size": ["large"]})

        self.assertEqual(app.paths, [paths["c"]])

    def test_mapping_values_match_chunk_text(self) -> None:
        paths = self.make_folder()
        app = self.make_app([paths["a"], paths["b"], paths["c"], paths["d"]])

        app.set_filter({"finish": ["matte"]})
        self.assertEqual(app.paths, [paths["a"]])

        app.set_filter({"finish": ["glossy"]})
        self.assertEqual(app.paths, [paths["b"]])

        app.set_filter({"finish": ["matte", "glossy"]})
        self.assertEqual(app.paths, [paths["a"], paths["b"]])

    def test_images_missing_the_chunk_never_match(self) -> None:
        paths = self.make_folder()
        app = self.make_app([paths["a"], paths["b"], paths["c"], paths["d"]])

        app.set_filter({"size": ["small"]})

        self.assertNotIn(paths["d"], app.paths)
        self.assertNotIn(paths["c"], app.paths)

    def test_no_matches_yields_empty_manifest_and_clear_restores(self) -> None:
        paths = self.make_folder()
        app = self.make_app([paths["a"], paths["b"], paths["c"], paths["d"]])

        app.set_filter({"batch": ["b3"]})

        self.assertEqual(app.paths, [])
        manifest = self.manifest(app)
        self.assertEqual(manifest["count"], 0)
        self.assertEqual(manifest["names"], [])
        self.assertEqual(manifest["total_count"], 4)

        app.set_filter({})

        self.assertEqual(app.paths, [paths["a"], paths["b"], paths["c"], paths["d"]])
        self.assertEqual(self.manifest(app)["count"], 4)

    def test_unknown_categories_and_values_are_rejected(self) -> None:
        paths = self.make_folder()
        app = self.make_app([paths["a"], paths["b"], paths["c"], paths["d"]])
        app.set_filter({"color": ["blue"]})

        bad_selections = [
            {"nope": ["x"]},
            {"color": ["green"]},
            {"color": "blue"},
            {"color": [1]},
            ["color"],
            "color",
        ]
        for selection in bad_selections:
            with self.subTest(selection=selection):
                with self.assertRaises(ValueError):
                    app.set_filter(selection)
                self.assertEqual(app.paths, [paths["b"]])
                self.assertEqual(
                    self.manifest(app)["filter_selection"], {"color": ["blue"]}
                )

    def test_duplicate_selected_values_are_collapsed(self) -> None:
        paths = self.make_folder()
        app = self.make_app([paths["a"], paths["b"], paths["c"], paths["d"]])

        app.set_filter({"color": ["blue", "blue"]})

        self.assertEqual(self.manifest(app)["filter_selection"], {"color": ["blue"]})
        self.assertEqual(app.paths, [paths["b"]])

    def test_sorting_applies_to_the_full_list_and_keeps_the_filter(self) -> None:
        paths = self.make_folder()
        app = self.make_app([paths["a"], paths["b"], paths["c"], paths["d"]])
        app.set_filter({"color": ["red"]})

        app.set_sort("name", reverse=True)

        self.assertEqual(app.paths, [paths["c"], paths["a"]])
        app.set_filter({})
        self.assertEqual(app.paths, [paths["d"], paths["c"], paths["b"], paths["a"]])

    def test_given_order_is_restored_under_a_filter(self) -> None:
        paths = self.make_folder()
        given = [paths["c"], paths["d"], paths["b"], paths["a"]]
        app = ViewerApp(given, PIN, initial_sorted=False, filters=list(self.FILTERS))
        app.set_filter({"color": ["red"]})
        self.assertEqual(app.paths, [paths["c"], paths["a"]])

        app.set_sort("name")
        self.assertEqual(app.paths, [paths["a"], paths["c"]])

        app.set_sort("given")
        self.assertEqual(app.paths, [paths["c"], paths["a"]])

    def test_shuffle_keeps_only_matching_images(self) -> None:
        paths = self.make_folder()
        app = self.make_app([paths["a"], paths["b"], paths["c"], paths["d"]])
        app.set_filter({"color": ["red"]})

        app.shuffle()

        self.assertEqual(sorted(app.paths), sorted([paths["a"], paths["c"]]))
        self.assertEqual(self.manifest(app)["order"], "shuffled")

    def test_without_filters_manifest_has_no_categories(self) -> None:
        paths = self.make_folder()
        app = self.make_app([paths["a"], paths["b"]], filters=())

        manifest = self.manifest(app)

        self.assertEqual(manifest["filters"], [])
        self.assertEqual(manifest["filter_selection"], {})
        with self.assertRaises(ValueError):
            app.set_filter({"color": ["blue"]})

    def test_read_png_text_chunks_reads_several_keys_at_once(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = write_png(
            Path(directory.name) / "multi.png",
            {"character": "Alice", "color": "red", "batch": "b1"},
        )

        chunks = read_png_text_chunks(path, ["character", "Color", "size", "batch"])

        self.assertEqual(
            chunks,
            {"character": "Alice", "color": "red", "batch": "b1"},
        )
        self.assertEqual(read_png_text_chunks(path, ["missing"]), {})
        self.assertEqual(
            read_png_text_chunks(Path(directory.name) / "nope.png", ["color"]), {}
        )


class FilterHttpTests(FilterAppTestCase):
    def setUp(self) -> None:
        self.paths = self.make_folder()
        self.ordered = [
            self.paths["a"],
            self.paths["b"],
            self.paths["c"],
            self.paths["d"],
        ]
        self.app = ViewerApp(self.ordered, PIN, filters=list(self.FILTERS))
        self.server = WebViewerServer(("127.0.0.1", 0), self.app)
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.port = self.server.server_address[1]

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
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    def login(self) -> str:
        status, headers, _body = self.request(
            "POST",
            "/login",
            body=urllib.parse.urlencode({"pin": PIN}),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(status, 303)
        return headers.get("Set-Cookie", "").split(";", 1)[0]

    def post_filter(self, cookie: str, selection: object) -> tuple[int, bytes]:
        status, _headers, body = self.request(
            "POST",
            "/api/filter",
            body=json.dumps({"selection": selection}),
            headers={"Cookie": cookie, "Content-Type": "application/json"},
        )
        return status, body

    def test_filter_endpoint_requires_login(self) -> None:
        status, _headers, _body = self.request(
            "POST",
            "/api/filter",
            body=json.dumps({"selection": {}}),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 401)

    def test_filter_endpoint_filters_manifest_and_served_images(self) -> None:
        cookie = self.login()

        status, body = self.post_filter(cookie, {"color": ["red"]})

        self.assertEqual(status, 200)
        manifest = json.loads(body)
        self.assertEqual(manifest["names"], ["a.png", "c.png"])
        self.assertEqual(manifest["count"], 2)
        self.assertEqual(manifest["total_count"], 4)
        self.assertEqual(manifest["filter_selection"], {"color": ["red"]})

        status, _headers, data = self.request(
            "GET", "/image/0", headers={"Cookie": cookie}
        )
        self.assertEqual(status, 200)
        self.assertEqual(data, self.paths["a"].read_bytes())
        status, _headers, data = self.request(
            "GET", "/image/1", headers={"Cookie": cookie}
        )
        self.assertEqual(data, self.paths["c"].read_bytes())
        status, _headers, _body = self.request(
            "GET", "/image/2", headers={"Cookie": cookie}
        )
        self.assertEqual(status, 404)

    def test_filter_endpoint_reports_zero_matches_and_can_clear(self) -> None:
        cookie = self.login()

        status, body = self.post_filter(cookie, {"batch": ["b3"]})
        self.assertEqual(status, 200)
        manifest = json.loads(body)
        self.assertEqual(manifest["count"], 0)
        self.assertEqual(manifest["names"], [])

        status, body = self.post_filter(cookie, {})
        self.assertEqual(status, 200)
        manifest = json.loads(body)
        self.assertEqual(manifest["count"], 4)
        self.assertEqual(manifest["filter_selection"], {})

    def test_filter_endpoint_rejects_bad_requests_without_changing_state(self) -> None:
        cookie = self.login()
        self.post_filter(cookie, {"color": ["blue"]})

        for selection in ({"nope": ["x"]}, {"color": ["green"]}, {"color": "blue"}):
            with self.subTest(selection=selection):
                status, _body = self.post_filter(cookie, selection)
                self.assertEqual(status, 400)
                self.assertEqual(self.app.paths, [self.paths["b"]])

        headers = {"Cookie": cookie, "Content-Type": "application/json"}
        for raw in (b"", b"not json", b"{}", b'{"selection": []}', b"\xff\xfe"):
            with self.subTest(raw=raw):
                status, _headers, _body = self.request(
                    "POST", "/api/filter", body=raw, headers=headers
                )
                self.assertEqual(status, 400)
                self.assertEqual(self.app.paths, [self.paths["b"]])

        status, _headers, _body = self.request(
            "POST",
            "/api/filter",
            body=b"x" * (8 * 1024 + 1),
            headers=headers,
        )
        self.assertEqual(status, 400)

    def test_filter_endpoint_rejects_cross_origin_requests(self) -> None:
        cookie = self.login()
        status, _headers, _body = self.request(
            "POST",
            "/api/filter",
            body=json.dumps({"selection": {"color": ["blue"]}}),
            headers={
                "Cookie": cookie,
                "Content-Type": "application/json",
                "Origin": "http://evil.example",
            },
        )
        self.assertEqual(status, 403)
        self.assertEqual(len(self.app.paths), 4)

    def test_viewer_page_has_filter_controls(self) -> None:
        cookie = self.login()
        status, _headers, body = self.request("GET", "/", headers={"Cookie": cookie})

        self.assertEqual(status, 200)
        for marker in (
            b'id="filterButton"',
            b'id="filterPanel"',
            b'id="filterGroups"',
            b'id="filterClear"',
            b"function requestFilter",
            b"/api/filter",
        ):
            self.assertIn(marker, body)

    def test_filter_panel_scrolls_as_one_area(self) -> None:
        # Long value lists must scroll inside the panel; nested
        # max-height boxes or squeezed grid rows clipped the bottom options.
        cookie = self.login()
        status, _headers, body = self.request("GET", "/", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        page = body.decode("utf-8")
        self.assertIn("grid-auto-rows: max-content", page)
        self.assertIn("overflow-y: auto; overscroll-behavior: contain", page)
        self.assertIn("max-height: calc(100dvh - var(--bar-height)", page)
        self.assertNotIn("max-height: 12rem", page)

    def test_image_urls_are_versioned_per_manifest(self) -> None:
        # A filter/sort can put a different file behind the same /image/<n>
        # index; versioning the URL forces the browser to load the new picture.
        cookie = self.login()
        status, _headers, body = self.request("GET", "/", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        self.assertIn(b"let listVersion = 0;", body)
        self.assertIn(b"listVersion += 1;", body)
        self.assertIn(b"'/image/' + index + '?v=' + listVersion", body)

        status, _headers, data = self.request(
            "GET", "/image/0?v=7", headers={"Cookie": cookie}
        )
        self.assertEqual(status, 200)
        self.assertEqual(data, self.paths["a"].read_bytes())

        status, _headers, _body = self.request(
            "GET", "/image/9?v=7", headers={"Cookie": cookie}
        )
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
