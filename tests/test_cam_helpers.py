"""Tests for bridge_lib/cam_helpers.py (pure helpers, no Fusion needed)."""

import base64
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "Bridge"))

from bridge_lib.cam_helpers import (
    cm_to_mm,
    inline_html,
    inline_html_file,
    list_post_files,
    normalize_setup_selectors,
    normalize_units,
    parse_post_id,
    parse_tool_json,
    pick_setup_sheet_html,
    prune_old_dirs,
    resolve_local_ref,
    resolve_post_file,
    resolve_registered_path,
    safe_name,
    to_jsonable,
    tool_length_to_mm,
    validate_program_number,
)
from bridge_lib.messages import BridgeError, error_payload, request_id_of

PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name).resolve()

    def tearDown(self):
        self._tmp.cleanup()


class TestPayloadShaping(unittest.TestCase):
    def test_error_payload(self):
        self.assertEqual(
            error_payload("r1", "NO_CAM", "msg"),
            {"requestId": "r1", "error": "msg", "code": "NO_CAM"},
        )
        self.assertEqual(error_payload(None, "X", "m", {"a": 1})["details"], {"a": 1})

    def test_request_id(self):
        self.assertEqual(request_id_of({"requestId": "abc"}), "abc")
        self.assertEqual(request_id_of({"requestId": 5}), "5")
        self.assertIsNone(request_id_of({}))
        self.assertIsNone(request_id_of("str"))
        self.assertIsNone(request_id_of({"requestId": {"x": 1}}))

    def test_to_jsonable(self):
        self.assertEqual(to_jsonable(1.5), 1.5)
        self.assertTrue(to_jsonable(True))
        self.assertIsNone(to_jsonable(float("nan")))
        self.assertIsNone(to_jsonable(object()))
        self.assertIsNone(to_jsonable([1, 2]))

    def test_cm_to_mm(self):
        self.assertEqual(cm_to_mm(1.27), 12.7)
        self.assertIsNone(cm_to_mm("1"))
        self.assertIsNone(cm_to_mm(True))

    def test_safe_name(self):
        self.assertEqual(safe_name("Setup 1 / Op10"), "Setup_1_Op10")
        self.assertEqual(safe_name("../../etc"), "etc")
        self.assertEqual(safe_name(""), "file")
        self.assertNotIn("/", safe_name("a/b\\c"))

    def test_program_number(self):
        self.assertEqual(validate_program_number(" 1001 "), "1001")
        self.assertEqual(validate_program_number(1001), "1001")
        self.assertEqual(validate_program_number("O1001_A"), "O1001_A")
        self.assertIsNone(validate_program_number("../x"))
        self.assertIsNone(validate_program_number("a/b"))
        self.assertIsNone(validate_program_number(""))
        self.assertIsNone(validate_program_number("x" * 65))

    def test_units(self):
        self.assertEqual(normalize_units(None), "document")
        self.assertEqual(normalize_units("MM"), "mm")
        self.assertEqual(normalize_units("inches"), "inch")
        with self.assertRaises(BridgeError) as ctx:
            normalize_units("furlongs")
        self.assertEqual(ctx.exception.code, "INVALID_UNITS")

    def test_setup_selectors(self):
        self.assertEqual(normalize_setup_selectors("Setup1"), [{"name": "Setup1", "id": None}])
        sel = normalize_setup_selectors([{"id": "tok", "programNumber": "2001"}])
        self.assertEqual(sel[0]["id"], "tok")
        self.assertEqual(sel[0]["programNumber"], "2001")
        self.assertEqual(normalize_setup_selectors(None), [])
        with self.assertRaises(BridgeError):
            normalize_setup_selectors([{}])
        with self.assertRaises(BridgeError):
            normalize_setup_selectors(5)

    def test_parse_post_id(self):
        self.assertEqual(parse_post_id("file:/a/b.cps"), ("file", "/a/b.cps"))
        self.assertEqual(
            parse_post_id("url:systemlibraryroot://Samples/haas.cps"),
            ("url", "systemlibraryroot://Samples/haas.cps"),
        )
        for bad in (None, "", "haas.cps", "ftp:x", "file:"):
            with self.assertRaises(BridgeError):
                parse_post_id(bad)


class TestToolJson(unittest.TestCase):
    def test_full(self):
        text = json.dumps(
            {
                "type": "flat end mill",
                "description": "1/2 3FL EM",
                "unit": "inches",
                "geometry": {"DC": 0.5, "NOF": 3, "OAL": 3.0, "LCF": 1.0},
                "holder": {"description": "CAT40 ER32"},
                "post-process": {"number": 7, "comment": "rough"},
                "vendor": "Harvey",
                "product-id": "123",
            }
        )
        tj = parse_tool_json(text)
        self.assertEqual(tj["number"], 7)
        self.assertEqual(tj["holderDescription"], "CAT40 ER32")
        self.assertEqual(tj["fluteCount"], 3)
        self.assertEqual(tool_length_to_mm(tj["diameter"], tj["unit"]), 12.7)

    def test_garbage(self):
        for value in (None, "", "{not json", "[1,2]", 42):
            tj = parse_tool_json(value)
            self.assertIsNone(tj["number"])
            self.assertIsNone(tj["holderDescription"])

    def test_partial(self):
        tj = parse_tool_json('{"geometry": "x", "holder": null, "description": "D"}')
        self.assertEqual(tj["description"], "D")
        self.assertIsNone(tj["diameter"])

    def test_length_units(self):
        self.assertEqual(tool_length_to_mm(6, "millimeters"), 6.0)
        self.assertIsNone(tool_length_to_mm(6, None))
        self.assertIsNone(tool_length_to_mm("6", "millimeters"))


class TestPosts(TempDirCase):
    def test_list_and_resolve(self):
        (self.dir / "haas.cps").write_text("x")
        (self.dir / "readme.txt").write_text("x")
        sub = self.dir / "custom"
        sub.mkdir()
        (sub / "fanuc.CPS").write_text("x")
        posts = list_post_files(self.dir, "genericFolder")
        names = sorted(p["name"] for p in posts)
        self.assertEqual(names, ["fanuc", "haas"])
        self.assertTrue(all(p["id"].startswith("file:") for p in posts))

        ok = resolve_post_file(str(self.dir / "haas.cps"), [None, self.dir])
        self.assertEqual(ok, (self.dir / "haas.cps").resolve())
        self.assertIsNone(resolve_post_file(str(self.dir / "readme.txt"), [self.dir]))
        self.assertIsNone(resolve_post_file(str(self.dir / "missing.cps"), [self.dir]))
        outside = Path(tempfile.mkdtemp()) / "evil.cps"
        outside.write_text("x")
        self.assertIsNone(resolve_post_file(str(outside), [self.dir]))
        self.assertIsNone(resolve_post_file(str(self.dir / ".." / "x.cps"), [self.dir]))

    def test_missing_folder(self):
        self.assertEqual(list_post_files(None, "x"), [])
        self.assertEqual(list_post_files(self.dir / "nope", "x"), [])


class TestTempFiles(TempDirCase):
    def test_prune(self):
        old = self.dir / "old"
        new = self.dir / "new"
        old.mkdir()
        new.mkdir()
        past = time.time() - 10_000
        os.utime(old, (past, past))
        self.assertEqual(prune_old_dirs(self.dir, 3600), 1)
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())

    def test_pick_html(self):
        self.assertIsNone(pick_setup_sheet_html(self.dir))
        (self.dir / "small.html").write_text("<p>a</p>")
        (self.dir / "big.html").write_text("<p>" + "a" * 500 + "</p>")
        self.assertEqual(pick_setup_sheet_html(self.dir).name, "big.html")

    def test_registered_path(self):
        root = self.dir / "cam"
        root.mkdir()
        f = root / "1001.nc"
        f.write_text("G0")
        registry = {str(f.resolve())}

        def is_reg(p):
            return p in registry

        self.assertEqual(resolve_registered_path(str(f), root, is_reg), f.resolve())
        other = root / "other.nc"
        other.write_text("x")
        self.assertIsNone(resolve_registered_path(str(other), root, is_reg))
        self.assertIsNone(
            resolve_registered_path(str(root / ".." / "cam" / "1001.nc"), root, is_reg)
        )
        self.assertIsNone(resolve_registered_path("/etc/hosts", root, lambda p: True))
        self.assertIsNone(resolve_registered_path(None, root, is_reg))
        self.assertIsNone(resolve_registered_path(str(root), root, lambda p: True))
        link = root / "link.nc"
        os.symlink(f, link)
        self.assertIsNone(resolve_registered_path(str(link), root, lambda p: True))


class TestInlineHtml(TempDirCase):
    def setUp(self):
        super().setUp()
        img_dir = self.dir / "images"
        img_dir.mkdir()
        (img_dir / "tool 1.png").write_bytes(PNG_BYTES)
        (img_dir / "bg.png").write_bytes(PNG_BYTES)
        (self.dir / "logo.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
        css_dir = self.dir / "css"
        css_dir.mkdir()
        (css_dir / "sheet.css").write_text("body { background: url('../images/bg.png'); }")
        (self.dir / "script.js").write_text("alert(1)")

    def test_inlines_everything_local(self):
        abs_png = (self.dir / "images" / "bg.png").as_uri()
        text = (
            "<html><head><meta charset='windows-1252'>"
            "<link rel='stylesheet' href='css/sheet.css'>"
            "<link rel='icon' href='logo.svg'>"
            "<style>.h { background-image: url(images/bg.png) }</style></head><body>"
            '<img alt="t" src="images/tool%201.png" width=10>'
            f'<img src="{abs_png}">'
            "<img src=logo.svg>"
            '<div style="background: url(&quot;images/bg.png&quot;)"></div>'
            '<img src="https://example.com/x.png">'
            '<img src="data:image/png;base64,AAAA">'
            '<img src="images/missing.png">'
            '<script src="script.js"></script>'
            "</body></html>"
        )
        src = self.dir / "sheet.html"
        src.write_text(text, encoding="utf-8")
        out = self.dir / "out.html"
        stats = inline_html_file(src, out)
        result = out.read_text(encoding="utf-8")

        self.assertNotIn("images/tool%201.png", result)
        self.assertNotIn(abs_png, result)
        self.assertNotIn("css/sheet.css", result)
        self.assertNotIn("url(images/bg.png)", result)
        self.assertNotIn("../images/bg.png", result)
        self.assertIn("data:image/svg+xml;base64,", result)
        self.assertIn("<style>", result)
        self.assertIn("https://example.com/x.png", result)
        self.assertIn("data:image/png;base64,AAAA", result)
        self.assertIn('src="script.js"', result)  # The add-in does not inline scripts.
        self.assertIn("charset='utf-8'", result)
        self.assertEqual(stats["missing"], ["images/missing.png"])
        self.assertGreaterEqual(stats["inlined"], 6)
        data_uri = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode()
        self.assertIn(data_uri, result)

    def test_network_paths_are_not_opened(self):
        refs = [
            "file://server/share/x.png",
            "file:////server/share/x.png",
            "//server/share/x.png",
            "\\\\server\\share\\x.png",
        ]
        for ref in refs:
            with mock.patch.object(Path, "is_file") as is_file:
                self.assertIsNone(resolve_local_ref(ref, self.dir), ref)
                is_file.assert_not_called()

    def test_style_attribute_quotes_stay_valid(self):
        html_text = "<div style=\"background:url('images/bg.png')\">x</div>"
        out, _ = inline_html(html_text, self.dir)
        self.assertTrue(out.startswith('<div style="background:url(&quot;data:image/png'))
        self.assertTrue(out.endswith('&quot;)">x</div>'))

    def test_size_cap_skips(self):
        out, stats = inline_html('<img src="images/bg.png">', self.dir, max_bytes=10)
        self.assertIn('src="images/bg.png"', out)
        self.assertEqual(stats["skipped"], ["images/bg.png"])

    def test_non_image_not_inlined(self):
        out, stats = inline_html('<img src="script.js">', self.dir)
        self.assertIn('src="script.js"', out)
        self.assertEqual(stats["skipped"], ["script.js"])

    def test_css_import(self):
        (self.dir / "css" / "base.css").write_text("@import 'sheet.css';\n.a{}")
        out, _ = inline_html('<link href="css/base.css" rel="stylesheet">', self.dir)
        self.assertNotIn("@import", out)
        self.assertIn("data:image/png;base64,", out)

    def test_cp1252_source(self):
        src = self.dir / "w.html"
        src.write_bytes('<p>Ø 12 – caf\xe9</p><img src="images/bg.png">'.encode("cp1252"))
        out = self.dir / "w_out.html"
        inline_html_file(src, out)
        result = out.read_text(encoding="utf-8")
        self.assertIn("café", result)
        self.assertIn("Ø", result)


if __name__ == "__main__":
    unittest.main()
