import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "codegraph"))
import sync_prebuilt_graph as spg


class _FakeResponse:
    def __init__(self, payload: bytes):
        self._stream = io.BytesIO(payload)

    def read(self, size: int = -1) -> bytes:
        return self._stream.read(size)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _FakeOpener:
    def __init__(self, responses):
        self.requests = []
        self._responses = list(responses)

    def open(self, req, timeout=None):
        self.requests.append((req, timeout))
        return self._responses.pop(0)


def _sample_tar_gz() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = b'{"ok":true}\n'
        info = tarfile.TarInfo(".gitnexus/meta.json")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class TestSyncPrebuiltGraphSignedUrl(unittest.TestCase):
    def test_mint_signed_url_posts_bearer_and_validates_returned_url(self):
        signed = "https://mopuajjsubzzoetunfjg.supabase.co/storage/v1/object/sign/codegraph-prebuilt/katailyst2.tar.gz?token=abc"
        opener = _FakeOpener([_FakeResponse(json.dumps({"ok": True, "url": signed}).encode("utf-8"))])

        url = spg.mint_signed_url(
            "katailyst2",
            "download",
            mcp_token="k2_live_secret",
            endpoint="https://katailyst.com/api/internal/codegraph-prebuilt-url",
            opener=opener,
        )
        self.assertEqual(url, signed)
        req, _timeout = opener.requests[0]
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.get_header("Authorization"), "Bearer k2_live_secret")
        self.assertEqual(json.loads(req.data.decode("utf-8")), {"slug": "katailyst2", "mode": "download"})

    def test_mint_signed_url_rejects_bad_slug_mode_and_insecure_response(self):
        with self.assertRaisesRegex(ValueError, "unsafe repository slug"):
            spg.mint_signed_url("../evil", "download", mcp_token="tok")

        with self.assertRaisesRegex(ValueError, "mode"):
            spg.mint_signed_url("katailyst2", "delete", mcp_token="tok")

        bad_opener = _FakeOpener([_FakeResponse(json.dumps({"url": "http://evil.example/a.tar.gz"}).encode("utf-8"))])
        with self.assertRaisesRegex(ValueError, "invalid signed URL"):
            spg.mint_signed_url("katailyst2", "download", mcp_token="tok", opener=bad_opener)

    def test_main_uses_katailyst_signed_url_when_no_template_is_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "katailyst2"
            dest.mkdir()
            minted = []
            downloaded = []

            def fake_mint(slug, mode, *, mcp_token, endpoint):
                minted.append((slug, mode, mcp_token, endpoint))
                return "https://mopuajjsubzzoetunfjg.supabase.co/storage/v1/object/sign/codegraph-prebuilt/katailyst2.tar.gz?token=sig"

            def fake_download(slug, dest_repo, url_template, *, token=None, max_mb=512):
                downloaded.append((slug, dest_repo, url_template, token, max_mb))
                return spg.extract_safe_gitnexus_tarball(_sample_tar_gz(), dest_repo)

            env_patch = {
                "CODEGRAPH_PREBUILT_GRAPH_URL_TEMPLATE": "",
                "CODEGRAPH_PREBUILT_GRAPH_TOKEN": "",
                "KATAILYST2_MCP_TOKEN": "k2_test_token",
            }
            with mock.patch.dict(os.environ, env_patch, clear=False), \
                 mock.patch.object(spg, "mint_signed_url", fake_mint), \
                 mock.patch.object(spg, "download_and_install", fake_download):
                rc = spg.main(["--slug", "katailyst2", "--dest", str(dest)])

            self.assertEqual(rc, 0)
            self.assertEqual((dest / ".gitnexus" / "meta.json").read_text(), '{"ok":true}\n')
            self.assertEqual(minted[0][:3], ("katailyst2", "download", "k2_test_token"))
            # Signed storage URL must never receive KATAILYST2_MCP_TOKEN as Authorization header.
            self.assertIsNone(downloaded[0][3])


if __name__ == "__main__":
    unittest.main()
