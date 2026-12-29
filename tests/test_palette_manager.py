"""Tests for the palette contract v2 in bridge_lib/palette_manager.py, with fake Fusion objects.

Real-world path: the Bridge web app sends palette messages (export, upload,
open-file, cam-post, get-replies, set-document-link, open-url) while the user
works in Fusion, hides the palette, or switches documents.
Failure it prevents: a reply that is lost while the palette is hidden, an
export or post from the wrong document, two Fusion actions at the same time,
a message box that blocks Fusion, and failed export formats that nobody sees.

These tests prove our control flow and payload shapes only. Real Fusion API
behavior still needs the manual check in Fusion.
"""

import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "Bridge"))

from tests.fake_fusion_app import App, Document, HtmlArgs, Log, ensure_fake_adsk  # noqa: E402

ensure_fake_adsk()

import adsk  # noqa: E402
import adsk.core  # noqa: E402
import bridge_config as config  # noqa: E402
from bridge_lib import cam_manager as cm  # noqa: E402
from bridge_lib import palette_manager as pm  # noqa: E402

KEY = "bracket-creation-id"
S3 = "https://bucket.s3.amazonaws.com"


class FakeExporter:
    """Stands in for ExportManager. Formats in `fail` write no file."""

    def __init__(self):
        self.fail = set()
        self.calls = []

    def _make(self, fmt):
        def export(filepath, component=None):
            self.calls.append(fmt)
            if fmt in self.fail:
                return False
            Path(filepath).write_text(f"{fmt} data")
            return True

        return export

    def __getattr__(self, name):
        mapping = {
            "export_fusion_archive": "f3d",
            "export_step": "step",
            "export_stl": "stl",
            "export_iges": "igs",
        }
        if name in mapping:
            return self._make(mapping[name])
        raise AttributeError(name)


class FakeClient:
    def __init__(self, ok=True):
        self.ok = ok
        self.puts = []

    def upload_to_s3(self, url, path, content_type):
        self.puts.append((url, path))
        return self.ok(url) if callable(self.ok) else self.ok


class PaletteCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.doc = Document(KEY, "Bracket v7")
        self.plate = Document("plate-creation-id", "Plate v3")
        self.app = App(self.doc, theme=2, others=(self.plate,))
        self.exporter = FakeExporter()
        self.client = FakeClient()
        auth = types.SimpleNamespace(client=self.client, session_key="k")

        patches = [
            mock.patch.object(adsk.core.Application, "get", lambda: self.app),
            mock.patch.object(pm, "BridgeLogger", types.SimpleNamespace(instance=lambda: Log())),
            mock.patch.object(cm, "BridgeLogger", types.SimpleNamespace(instance=lambda: Log())),
            mock.patch.object(pm, "ExportManager", self.exporter),
            mock.patch.object(pm, "AuthManager", types.SimpleNamespace(instance=lambda: auth)),
            mock.patch.object(config, "TEMP_EXPORT_DIR", self.root / "exports"),
            mock.patch.object(config, "CAM_TEMP_DIR", self.root / "exports" / "cam"),
            mock.patch.object(cm.CamManager, "_instance", cm.CamManager()),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self._tmp.cleanup)
        self.pm = pm.PaletteManager()
        self.downloads = []

        def fake_download(url, path, timeout):
            self.downloads.append(url)
            Path(path).write_text("model")

        self.pm._download = fake_download
        self.opened_urls = []
        self.pm._open_browser = self.opened_urls.append

    @property
    def palette(self):
        return self.app.palette

    def send(self, action, data):
        self.pm.handle_html_event(HtmlArgs(action, data))

    def one(self, event):
        events = self.palette.events(event)
        self.assertEqual(len(events), 1, f"{event}: {self.palette.sent}")
        return events[0]


class TestOutbox(PaletteCase):
    def test_reply_made_while_hidden_comes_back_on_get_replies_and_goes_on_ack(self):
        cam = cm.CamManager.instance()
        cam.list_nc_programs = lambda data: {"ncPrograms": [{"name": "OP10 main"}]}

        self.palette.isVisible = False
        self.send("cam-list-nc-programs", {"requestId": "r-1"})
        self.assertEqual(self.palette.sent, [])

        self.palette.isVisible = True
        self.send("get-replies", {"requestId": "q-1", "requestIds": ["r-1", "r-9"]})
        status = self.one("replies-status")
        self.assertEqual(status["requestId"], "q-1")
        self.assertEqual(status["held"], ["r-1"])
        self.assertEqual(status["unknown"], ["r-9"])
        reply = self.one("cam-list-nc-programs-complete")
        self.assertEqual(reply["requestId"], "r-1")
        self.assertEqual(reply["ncPrograms"], [{"name": "OP10 main"}])

        self.send("ack-replies", {"requestIds": ["r-1"]})
        self.palette.sent.clear()
        self.send("get-replies", {"requestId": "q-2", "requestIds": ["r-1"]})
        self.assertEqual(self.one("replies-status")["unknown"], ["r-1"])
        self.assertEqual(self.palette.events("cam-list-nc-programs-complete"), [])


class TestDocumentGuard(PaletteCase):
    def test_export_refuses_when_another_document_is_active(self):
        self.app.activeDocument = self.plate
        self.send("export", {"requestId": "e-1", "formats": ["f3d"], "expectedDocumentKey": KEY})
        error = self.one("export-error")
        self.assertEqual(error["code"], "DOCUMENT_CHANGED")
        self.assertEqual(error["details"]["activeDocument"]["name"], "Plate v3")
        self.assertEqual(error["details"]["expectedDocument"]["name"], "Bracket v7")
        self.assertEqual(self.exporter.calls, [])
        self.assertEqual(self.palette.events("export-complete"), [])

    def test_cam_post_refuses_when_another_document_is_active(self):
        cam = cm.CamManager.instance()
        posted = []
        cam.post = lambda data, progress: posted.append(data) or {"files": []}
        self.app.activeDocument = self.plate
        self.send("cam-post", {"requestId": "p-1", "setups": ["OP10"], "expectedDocumentKey": KEY})
        self.assertEqual(self.one("cam-post-error")["code"], "DOCUMENT_CHANGED")
        self.assertEqual(posted, [])

    def test_cam_post_runs_when_the_expected_document_is_active(self):
        cam = cm.CamManager.instance()
        cam.post = lambda data, progress: {"files": [{"fileName": "1001.nc"}]}
        self.send("cam-post", {"requestId": "p-2", "setups": ["OP10"], "expectedDocumentKey": KEY})
        self.assertEqual(self.one("cam-post-complete")["files"], [{"fileName": "1001.nc"}])


class TestCamErrorNames(PaletteCase):
    def test_post_error_names_the_setup(self):
        cam = cm.CamManager.instance()

        def post(data, progress):
            cam._current = {"setupName": "OP20"}
            raise cm.BridgeError("POST_FAILED", "Fusion could not post process this setup")

        cam.post = post
        self.send("cam-post", {"requestId": "p-1", "setups": ["OP20"]})
        error = self.one("cam-post-error")
        self.assertEqual(error["code"], "POST_FAILED")
        self.assertEqual(error["details"], {"setupName": "OP20"})


class TestBusyLock(PaletteCase):
    def test_open_file_during_cam_post_is_refused_with_busy(self):
        cam = cm.CamManager.instance()

        def post(data, progress):
            # Fusion handles palette messages during toolpath generation (adsk.doEvents).
            self.send(
                "open-file",
                {"requestId": "o-1", "url": f"{S3}/x.f3d", "filename": "x.f3d"},
            )
            return {"files": []}

        cam.post = post
        self.send("cam-post", {"requestId": "p-1", "setups": ["OP10"]})
        error = self.one("open-file-error")
        self.assertEqual(error["code"], "BUSY")
        self.assertEqual(error["details"]["runningAction"], "cam-post")
        self.assertEqual(error["details"]["runningRequestId"], "p-1")
        self.assertEqual(self.downloads, [])
        self.one("cam-post-complete")

        # The released lock sends a context without "busy", so the busy line clears.
        self.assertIsNone(self.palette.events("bridge-context")[-1]["busy"])

        # The lock is free again after the post.
        self.send("open-file", {"requestId": "o-2", "url": f"{S3}/x.f3d", "filename": "x.f3d"})
        self.one("open-file-complete")

    def test_unexpected_error_before_a_cam_action_releases_the_lock(self):
        cam = cm.CamManager.instance()

        def broken_begin():
            raise RuntimeError("boom")

        cam.begin = broken_begin
        self.send("cam-post", {"requestId": "p-1", "setups": ["OP10"]})
        self.assertEqual(self.one("cam-post-error")["code"], "INTERNAL")
        self.send("open-file", {"requestId": "o-1", "url": f"{S3}/x.f3d", "filename": "x.f3d"})
        self.one("open-file-complete")

    def test_set_document_link_during_cam_post_is_refused_with_busy(self):
        cam = cm.CamManager.instance()
        link = {"tenantId": 1, "partDefinitionId": 2}

        def post(data, progress):
            self.send("set-document-link", {"requestId": "l-1", "link": link})
            return {"files": []}

        cam.post = post
        self.send("cam-post", {"requestId": "p-1", "setups": ["OP10"]})
        self.assertEqual(self.one("set-document-link-error")["code"], "BUSY")
        self.assertIsNone(self.palette.events("bridge-context")[-1]["document"]["link"])

    def test_sign_out_during_cam_post_reloads_the_palette_after_the_post(self):
        cam = cm.CamManager.instance()
        events = []
        pm.AuthManager.instance().sign_out = lambda: events.append("signed-out")
        self.pm._reload_palette = lambda: events.append("reloaded")

        def post(data, progress):
            self.send("sign-out", {})
            events.append("post-done")
            return {"files": []}

        cam.post = post
        self.send("cam-post", {"requestId": "p-1", "setups": ["OP10"]})
        self.assertEqual(events, ["signed-out", "post-done", "reloaded"])


class TestOpenFile(PaletteCase):
    def test_errors_never_show_a_message_box(self):
        self.send("open-file", {"requestId": "o-1", "url": "http://s3/x.f3d", "filename": "x.f3d"})
        self.assertEqual(self.palette.events("open-file-error")[-1]["code"], "INVALID_REQUEST")

        def broken_download(url, path, timeout):
            raise OSError("network down")

        self.pm._download = broken_download
        self.send("open-file", {"requestId": "o-2", "url": f"{S3}/x.f3d", "filename": "x.f3d"})
        self.assertEqual(self.palette.events("open-file-error")[-1]["code"], "DOWNLOAD_FAILED")

        self.pm._download = lambda url, path, timeout: Path(path).write_text("m")
        self.app.importManager.fail = True
        self.send("open-file", {"requestId": "o-3", "url": f"{S3}/x.f3d", "filename": "x.f3d"})
        self.assertEqual(self.palette.events("open-file-error")[-1]["code"], "IMPORT_FAILED")

        self.assertEqual(self.app.message_boxes, [])
        self.assertEqual(len(self.palette.events("open-file-error")), 3)

    def test_link_is_written_on_the_new_document(self):
        link = {"tenantId": 12, "partDefinitionId": 101, "lineItemId": 201}
        self.send(
            "open-file",
            {
                "requestId": "o-1",
                "url": f"{S3}/Bracket.f3d",
                "filename": "Bracket.f3d",
                "link": link,
            },
        )
        stages = [p["stage"] for p in self.palette.events("open-file-progress")]
        self.assertEqual(stages, ["downloading", "opening"])
        reply = self.one("open-file-complete")
        self.assertEqual(reply["document"]["key"], "new-doc-key")
        self.assertEqual(
            reply["document"]["link"],
            {**link, "documentRevisionId": None},
        )


class TestDownload(unittest.TestCase):
    def test_download_stops_at_the_size_limit(self):
        response = mock.MagicMock()
        response.__enter__.return_value.read.side_effect = [b"x" * 8, b"x" * 8, b""]
        opener = types.SimpleNamespace(open=lambda url, timeout: response)
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "m.f3d")
            with mock.patch.object(pm, "_download_opener", opener):
                with mock.patch.object(config, "MAX_DOWNLOAD_BYTES", 10):
                    with self.assertRaises(ValueError):
                        pm._download(f"{S3}/m.f3d", path, 5)

    def test_redirect_to_http_is_refused(self):
        handler = pm._HttpsOnlyRedirects()
        with self.assertRaises(pm.urllib.error.URLError):
            handler.redirect_request(None, None, 302, "Found", {}, "http://example.com/m.f3d")


class TestExport(PaletteCase):
    def test_one_failed_format_is_listed_in_failed(self):
        self.exporter.fail = {"step"}
        self.send(
            "export",
            {"requestId": "e-1", "formats": ["f3d", "step"], "expectedDocumentKey": KEY},
        )
        reply = self.one("export-complete")
        self.assertEqual([f["format"] for f in reply["files"]], ["f3d"])
        self.assertEqual(reply["failed"][0]["format"], "step")
        self.assertEqual(reply["failed"][0]["code"], "EXPORT_FAILED")
        self.assertEqual(reply["document"]["key"], KEY)
        progress = self.palette.events("export-progress")
        self.assertEqual(
            [(p["format"], p["completed"]) for p in progress], [("f3d", 0), ("step", 1)]
        )

    def test_zero_files_is_export_failed(self):
        self.exporter.fail = {"f3d", "step"}
        self.send("export", {"requestId": "e-1", "formats": ["f3d", "step"]})
        error = self.one("export-error")
        self.assertEqual(error["code"], "EXPORT_FAILED")
        self.assertEqual([f["format"] for f in error["details"]["failed"]], ["f3d", "step"])
        self.assertEqual(self.palette.events("export-complete"), [])

    def test_export_stops_when_the_user_opens_another_document(self):
        def switch_document():
            if self.exporter.calls:
                self.app.activeDocument = self.plate

        with mock.patch.object(adsk, "doEvents", switch_document, create=True):
            self.send(
                "export",
                {"requestId": "e-1", "formats": ["f3d", "step"], "expectedDocumentKey": KEY},
            )
        self.assertEqual(self.one("export-error")["code"], "DOCUMENT_CHANGED")
        self.assertEqual(self.exporter.calls, ["f3d"])
        self.assertEqual(self.palette.events("export-complete"), [])


class TestUpload(PaletteCase):
    def test_every_file_gets_a_result_and_failed_exports_stay_for_retry(self):
        self.send("export", {"requestId": "e-1", "formats": ["f3d", "step"]})
        export_id = self.one("export-complete")["exportId"]
        self.client.ok = lambda url: "step" not in url
        self.send(
            "upload",
            {
                "requestId": "u-1",
                "exportId": export_id,
                "files": [
                    {"filename": "Bracket_v7.f3d", "presignedUrl": f"{S3}/f3d", "uuid": "a"},
                    {"filename": "Bracket_v7.step", "presignedUrl": f"{S3}/step", "uuid": "b"},
                    {"filename": "Bracket_v7.stl", "presignedUrl": f"{S3}/stl", "uuid": "c"},
                ],
            },
        )
        results = self.one("upload-complete")["results"]
        self.assertEqual([r["uuid"] for r in results], ["a", "b", "c"])
        self.assertEqual([r["success"] for r in results], [True, False, False])
        self.assertEqual(results[1]["code"], "UPLOAD_FAILED")
        self.assertEqual(results[2]["code"], "NOT_UPLOADABLE")

        # Retry of the failed STEP file uses the kept export file.
        self.client.ok = True
        self.send(
            "upload",
            {
                "requestId": "u-2",
                "exportId": export_id,
                "files": [
                    {"filename": "Bracket_v7.step", "presignedUrl": f"{S3}/step2", "uuid": "b"}
                ],
            },
        )
        retry = self.palette.events("upload-complete")[-1]["results"]
        self.assertEqual(retry[0]["success"], True)

    def test_upload_to_a_host_that_is_not_s3_is_refused(self):
        self.send("export", {"requestId": "e-1", "formats": ["f3d"]})
        export_id = self.one("export-complete")["exportId"]
        files = [
            {"filename": "Bracket_v7.f3d", "presignedUrl": "https://example.com/f3d", "uuid": "a"}
        ]
        self.send("upload", {"requestId": "u-1", "exportId": export_id, "files": files})
        result = self.one("upload-complete")["results"][0]
        self.assertEqual(result["code"], "INVALID_REQUEST")
        self.assertEqual(self.client.puts, [])

    def test_cam_file_folder_is_deleted_after_upload(self):
        folder = config.CAM_TEMP_DIR / "post_abc" / "01_setup"
        folder.mkdir(parents=True)
        path = folder / "1001.nc"
        path.write_text("G0")
        cam = cm.CamManager.instance()
        cam._register(path, {"fileName": "1001.nc"})
        files = [
            {
                "localPath": str(path),
                "presignedUrl": f"{S3}/nc",
                "uuid": "a",
                "deleteAfterUpload": True,
            }
        ]
        self.send("upload", {"requestId": "u-1", "files": files})
        self.assertTrue(self.one("upload-complete")["results"][0]["success"])
        self.assertFalse((config.CAM_TEMP_DIR / "post_abc").exists())
        self.assertTrue(config.CAM_TEMP_DIR.exists())


class TestContextAndLinks(PaletteCase):
    def test_get_context_reports_document_theme_and_protocol(self):
        self.send("get-context", {"requestId": "c-1"})
        context = self.one("bridge-context")
        self.assertEqual(context["requestId"], "c-1")
        self.assertEqual(context["reason"], "requested")
        self.assertEqual(context["protocol"], 2)
        self.assertEqual(context["theme"], "dark")
        self.assertEqual(context["busy"], None)
        self.assertEqual(context["document"]["key"], KEY)

    def test_set_document_link_writes_and_clears_the_attribute(self):
        link = {"tenantId": 12, "partDefinitionId": 5, "lineItemId": None, "documentRevisionId": 7}
        self.send("set-document-link", {"requestId": "l-1", "link": link})
        self.assertEqual(self.one("set-document-link-complete")["document"]["link"], link)
        self.assertEqual(self.palette.events("bridge-context")[-1]["document"]["link"], link)

        self.send("set-document-link", {"requestId": "l-2", "link": None})
        self.assertIsNone(self.palette.events("set-document-link-complete")[-1]["document"]["link"])

        self.app.activeDocument = None
        self.send("set-document-link", {"requestId": "l-3", "link": link})
        self.assertEqual(self.one("set-document-link-error")["code"], "NO_DOCUMENT")

    def test_open_url_opens_only_allowed_hosts(self):
        self.send("open-url", {"requestId": "u-1", "url": "https://evil.example/x"})
        self.assertEqual(self.one("open-url-error")["code"], "INVALID_REQUEST")
        self.send("open-url", {"requestId": "u-2", "url": "https://console.infab.app/parts/1"})
        self.one("open-url-complete")
        self.assertEqual(self.opened_urls, ["https://console.infab.app/parts/1"])


if __name__ == "__main__":
    unittest.main()
