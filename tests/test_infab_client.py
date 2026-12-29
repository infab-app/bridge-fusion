"""Tests for bridge_lib/infab_client.py: which requests carry the Infab session.

Real-world path: the web app asks the add-in to upload a CAM output (or an
export) to an S3 presigned URL. The add-in sends a PUT to that URL.
Failure it prevents: the Infab session cookie leaks to S3 (or to any host
that is not the Infab API), or follows a redirect to another host.
"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "Bridge"))

from bridge_lib import infab_client  # noqa: E402
from bridge_lib.infab_client import InfabClient  # noqa: E402

API_URL = "https://api.infab.app"
S3_URL = "https://example-bucket.s3.amazonaws.com/abc?X-Amz-Signature=x"


class FakeResponse:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return b'{"result": {"data": {"ok": true}}}'


def all_headers(req):
    """Every header of the request, the redirected and the unredirected ones."""
    return {k.lower(): v for k, v in req.header_items()}


class TestSessionHeaders(unittest.TestCase):
    def setUp(self):
        self.sent = []

        def fake_urlopen(req, timeout=None):
            self.sent.append(req)
            return FakeResponse()

        patcher = mock.patch.object(infab_client.urllib.request, "urlopen", fake_urlopen)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = InfabClient(API_URL, session_key="secret-session")

    def test_api_request_sends_cookie_not_on_redirect(self):
        self.client.trpc_query("auth.authenticate")
        req = self.sent[-1]
        self.assertEqual(all_headers(req).get("cookie"), "infab_bridgeAuth=secret-session")
        # Headers in req.headers are copied to a redirect target. The cookie
        # must not be there.
        self.assertNotIn("cookie", {k.lower() for k in req.headers})

    def test_s3_upload_sends_no_cookie(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "1001.nc"
            path.write_bytes(b"%\nO1001\nM30\n%\n")
            ok = self.client.upload_to_s3(S3_URL, str(path), "text/plain")
        self.assertTrue(ok)
        req = self.sent[-1]
        headers = all_headers(req)
        self.assertEqual(req.get_method(), "PUT")
        self.assertNotIn("cookie", headers)
        self.assertNotIn("authorization", headers)
        self.assertEqual(headers.get("content-type"), "text/plain")

    def test_upload_to_api_host_url_sends_no_cookie(self):
        # A presigned URL on the API host (a storage proxy) is still an upload
        # URL. upload_to_s3 never sends the session.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sheet.html"
            path.write_bytes(b"<html></html>")
            self.client.upload_to_s3(f"{API_URL}/files/abc?sig=x", str(path), "text/html")
        self.assertNotIn("cookie", all_headers(self.sent[-1]))

    def test_other_host_gets_no_cookie_or_auth_header(self):
        self.client._request(
            "GET",
            "https://api.infab.app.evil.example/x",
            headers={"Cookie": "infab_bridgeAuth=leak", "Authorization": "Bearer leak"},
        )
        headers = all_headers(self.sent[-1])
        self.assertNotIn("cookie", headers)
        self.assertNotIn("authorization", headers)

    def test_same_host_other_scheme_gets_no_cookie(self):
        self.client._request("GET", "http://api.infab.app/bridge/trpc/x")
        self.assertNotIn("cookie", all_headers(self.sent[-1]))


if __name__ == "__main__":
    unittest.main()
