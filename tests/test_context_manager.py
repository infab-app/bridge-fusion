"""Tests for bridge_lib/context_manager.py (bridge-context payload and the link attribute).

Real-world path: the user switches documents or themes in Fusion. The add-in
sends `bridge-context`, and the web app shows the document and its Infab link
in the context bar and follows the Fusion theme.
Failure it prevents: Bridge in the wrong color scheme next to Fusion, a link
attribute with bad data that links a document to the wrong part, and a
document without a key.
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "Bridge"))

from tests.fake_fusion_app import App, Document, ensure_fake_adsk  # noqa: E402

ensure_fake_adsk()

from bridge_lib import context_manager as ctx  # noqa: E402
from bridge_lib.messages import BridgeError  # noqa: E402


class TestTheme(unittest.TestCase):
    def test_fusion_theme_values_map_to_light_and_dark(self):
        self.assertEqual(ctx.theme_name(1), "light")
        self.assertEqual(ctx.theme_name(2), "dark")
        # DeviceUserInterfaceTheme follows the OS. The add-in cannot read it.
        self.assertIsNone(ctx.theme_name(4))
        self.assertIsNone(ctx.theme_name(None))
        self.assertIsNone(ctx.theme_name(True))

    def test_context_carries_the_theme_of_the_app(self):
        app = App(Document("k", "Bracket v7"), theme=1)
        context = ctx.build_context(
            "activated", None, ctx.active_document(app), ctx.read_theme(app), None, "0.2.0"
        )
        self.assertEqual(context["theme"], "light")
        self.assertEqual(context["reason"], "activated")
        self.assertEqual(context["protocol"], 2)
        self.assertEqual(context["addInVersion"], "0.2.0")


class TestLink(unittest.TestCase):
    def test_parse_link_accepts_only_whole_positive_ids(self):
        good = {"tenantId": 12, "partDefinitionId": 5, "lineItemId": None}
        self.assertEqual(
            ctx.parse_link(json.dumps(good)),
            {"tenantId": 12, "partDefinitionId": 5, "lineItemId": None, "documentRevisionId": None},
        )
        self.assertIsNone(ctx.parse_link({"tenantId": 12}))
        self.assertIsNone(ctx.parse_link({"tenantId": "12", "partDefinitionId": 5}))
        self.assertIsNone(ctx.parse_link({"tenantId": 12, "partDefinitionId": 5, "lineItemId": 0}))
        self.assertIsNone(ctx.parse_link("not json"))

    def test_document_info_reads_key_and_link(self):
        doc = Document("creation-1", "Bracket v7", modified=True)
        ctx.write_link(doc, {"tenantId": 1, "partDefinitionId": 2})
        info = ctx.document_info(doc)
        self.assertEqual(info["key"], "creation-1")
        self.assertTrue(info["isModified"])
        self.assertEqual(info["link"]["partDefinitionId"], 2)
        unsaved = ctx.document_info(Document("creation-2", "Untitled", saved=False))
        self.assertIsNone(unsaved["dataFileId"])
        self.assertIsNone(unsaved["link"])


class TestExpectedDocument(unittest.TestCase):
    def test_no_active_document_is_document_changed_with_null_active(self):
        app = App(None, others=(Document("k1", "Bracket v7"),))
        with self.assertRaises(BridgeError) as caught:
            ctx.check_expected_document(app, {"expectedDocumentKey": "k1"})
        self.assertEqual(caught.exception.code, "DOCUMENT_CHANGED")
        self.assertIsNone(caught.exception.details["activeDocument"])

    def test_request_without_key_passes(self):
        ctx.check_expected_document(App(None), {})


if __name__ == "__main__":
    unittest.main()
