"""Tests for .m4a episodes: HLS repackaged without re-encoding.

Needs ffmpeg. The HLS is generated here and served from localhost; only the
Podimo API is stubbed.

Run with:  python -m unittest discover -s tests -v
"""
import asyncio
import base64
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import time
from unittest import mock

# Must be set before podimo.config / podimo.cache are imported: the caches are
# created at import time.
os.environ["CACHE_DIR"] = tempfile.mkdtemp(prefix="podimo-test-cache-")
os.environ["STORE_TOKENS_ON_DISK"] = "false"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main  # noqa: E402
from podimo import cache, m4a  # noqa: E402
from podimo.client import PodimoClient  # noqa: E402

AUTH = {"Authorization": "Basic " + base64.b64encode(b"someone@example.com,dk,da-DK:pw").decode()}
QUERY = "?region=dk&locale=da-DK"
M4A = f"/audio/abc-123/ep1.m4a{QUERY}"
MP3 = f"/audio/abc-123/ep1.mp3{QUERY}"


class CDN(BaseHTTPRequestHandler):
    """Serves the generated HLS, and can be told to misbehave."""

    def do_GET(self):
        path, _, query = self.path.partition("?")
        CDN.requests.append(path)
        if path == "/master.m3u8" and CDN.valid_signature not in (None, query):
            return self.send_error(403)
        if path == CDN.missing:
            return self.send_error(404)
        if path.endswith(".ts"):
            CDN.gate.wait(10)
        data = (CDN.root / path.lstrip("/")).read_bytes()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data[: len(data) // 2] if path == CDN.truncated else data)

    def log_message(self, *args):
        pass


def ffmpeg(*args):
    return subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", *args], check=True, capture_output=True).stdout


def audio_md5(path):
    return ffmpeg("-i", str(path), "-map", "0:a", "-c", "copy", "-bsf:a", "aac_adtstoasc",
                  "-f", "streamhash", "-hash", "md5", "-")


def top_level_boxes(data):
    boxes = []
    while data:
        size = int.from_bytes(data[:4], "big")
        boxes.append(data[4:8].decode())
        data = data[size:]
    return boxes


def setUpModule():
    if not shutil.which("ffmpeg"):
        raise unittest.SkipTest("ffmpeg is not installed")
    CDN.root = Path(tempfile.mkdtemp(prefix="podimo-test-hls-"))
    master = "#EXTM3U\n"
    # The lowest bitrate comes first, which is the one ffmpeg would pick itself
    for name, bitrate in (("low", 64), ("high", 128)):
        (CDN.root / name).mkdir()
        ffmpeg("-f", "lavfi", "-i", "anoisesrc=r=44100:d=25:seed=1", "-c:a", "aac", "-b:a", f"{bitrate}k",
               "-f", "hls", "-hls_time", "5", "-hls_playlist_type", "vod",
               "-hls_segment_filename", str(CDN.root / name / "seg%d.ts"), str(CDN.root / name / "index.m3u8"))
        master += f"#EXT-X-STREAM-INF:BANDWIDTH={bitrate * 1100}\n{name}/index.m3u8\n"
    (CDN.root / "master.m3u8").write_text(master)
    CDN.server = ThreadingHTTPServer(("127.0.0.1", 0), CDN)
    threading.Thread(target=CDN.server.serve_forever, daemon=True).start()


def tearDownModule():
    CDN.server.shutdown()
    CDN.server.server_close()
    shutil.rmtree(CDN.root)


class M4a(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for store in (cache.TOKENS, cache.cookie_jars, cache.podcast_cache):
            store.clear()
        CDN.requests, CDN.valid_signature, CDN.missing, CDN.truncated = [], None, None, None
        CDN.gate = threading.Event()
        CDN.gate.set()
        self.listings = 0
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.files = Path(directory.name)
        test = self

        async def post(client, headers, query, variables, scraper):
            if "tokenWithCredentials" in query:
                return {"tokenWithCredentials": {"token": "token"}}
            test.listings += 1
            url = f"http://127.0.0.1:{CDN.server.server_port}/master.m3u8?sig={test.listings}"
            episode = {"id": "ep1", "title": "One", "description": "d", "artist": "a", "podcastName": "p",
                       "imageUrl": "https://example.com/i.jpg", "datetime": "2026-01-01T00:00:00Z",
                       "publishDatetime": "2026-01-01T00:00:00Z", "audio": None,
                       "streamMedia": {"url": url, "duration": 25}}
            return {"episodes": [episode], "podcast": {
                "title": "T", "description": "D", "authorName": "a", "language": "da",
                "images": {"coverImageUrl": "https://example.com/c.jpg"}}}

        for patcher in (mock.patch.object(PodimoClient, "post", post),
                        mock.patch.object(m4a, "EPISODE_DIR", self.files)):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def request(self, url=M4A, method="GET", **headers):
        """Status, headers and body as the app returns them. (Quart's test client
        rebuilds the response from the body, which hides the real Content-Length.)"""
        async with main.app.test_request_context(url, method=method, headers={**AUTH, **headers}):
            response = await main.app.full_dispatch_request()
            sent = response.headers.copy()
            return response.status_code, sent, await response.get_data()

    def segment_requests(self):
        return sorted(path for path in CDN.requests if path.endswith(".ts"))

    async def test_feed_links_to_the_configured_format(self):
        for stream_format, mimetype in (("m4a", "audio/x-m4a"), ("mp3", "audio/mpeg")):
            with mock.patch.object(main, "STREAM_FORMAT", stream_format):
                status, _, body = await self.request("/feed/abc-123.xml" + QUERY)
            feed = body.decode()
            self.assertEqual(status, 200, feed)
            self.assertIn(f'/audio/abc-123/ep1.{stream_format}?region=dk', feed)
            self.assertIn(f'type="{mimetype}"', feed)
            self.assertIn('<guid isPermaLink="false">ep1</guid>', feed)

    async def test_copies_the_best_variant_into_a_seekable_file(self):
        status, headers, body = await self.request()
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "audio/x-m4a")
        self.assertEqual(int(headers["Content-Length"]), len(body))
        self.assertEqual(headers["Accept-Ranges"], "bytes")
        boxes = top_level_boxes(body)
        self.assertLess(boxes.index("moov"), boxes.index("mdat"))
        self.assertNotIn("moof", boxes)
        self.assertFalse([path for path in CDN.requests if path.startswith("/low/")])
        [file] = self.files.iterdir()
        # The same AAC packets, so copied rather than re-encoded
        self.assertEqual(audio_md5(file), audio_md5(CDN.root / "high" / "index.m3u8"))

    async def test_range_requests(self):
        _, _, full = await self.request()
        size = len(full)
        for wanted, start, stop in (("0-99", 0, 100), ("100-", 100, size), ("-100", size - 100, size),
                                    (f"{size - 10}-{size + 10}", size - 10, size)):
            status, headers, body = await self.request(Range=f"bytes={wanted}")
            self.assertEqual(status, 206, wanted)
            self.assertEqual(headers["Content-Range"], f"bytes {start}-{stop - 1}/{size}")
            self.assertEqual(int(headers["Content-Length"]), stop - start)
            self.assertEqual(body, full[start:stop])
        status, headers, _ = await self.request(Range=f"bytes={size}-")
        self.assertEqual((status, headers["Content-Range"]), (416, f"bytes */{size}"))
        status, _, body = await self.request(Range="bytes=0-9", **{"If-Range": '"another file"'})
        self.assertEqual((status, body), (200, full))

    async def test_head_does_not_fetch_the_episode(self):
        for url, mimetype in ((M4A, "audio/x-m4a"), (MP3, "audio/mpeg")):
            status, headers, _ = await self.request(url, method="HEAD")
            self.assertEqual((status, headers["Content-Type"]), (200, mimetype))
            self.assertNotIn("Content-Length", headers)
        self.assertEqual(CDN.requests, [])
        _, _, full = await self.request()
        _, headers, body = await self.request(method="HEAD")
        self.assertEqual((int(headers["Content-Length"]), body), (len(full), b""))

    async def test_concurrent_requests_share_one_preparation(self):
        replies = await asyncio.gather(*[self.request() for _ in range(3)])
        self.assertEqual([status for status, _, _ in replies], [200] * 3)
        self.assertEqual(len({body for _, _, body in replies}), 1)
        self.assertEqual(self.segment_requests(), sorted(set(self.segment_requests())))

    async def test_preparation_carries_on_when_the_client_leaves(self):
        CDN.gate.clear()
        client = asyncio.ensure_future(self.request())
        while not self.segment_requests():
            await asyncio.sleep(0.01)
        client.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await client
        CDN.gate.set()
        status, _, _ = await self.request()
        self.assertEqual(status, 200)
        self.assertEqual(self.segment_requests(), sorted(set(self.segment_requests())))

    async def test_expired_url_is_resolved_again(self):
        CDN.valid_signature = "sig=2"
        status, _, _ = await self.request()
        self.assertEqual(status, 200)
        self.assertEqual(self.listings, 2)

    async def test_incomplete_episode_is_not_served_or_kept(self):
        for fault in ("missing", "truncated"):
            setattr(CDN, fault, "/high/seg2.ts")
            status, _, _ = await self.request()
            self.assertEqual(status, 500, fault)
            self.assertEqual(list(self.files.iterdir()), [], fault)
            setattr(CDN, fault, None)
        status, _, _ = await self.request()
        self.assertEqual(status, 200)

    async def test_same_checks_as_mp3(self):
        response = await main.app.test_client().get(M4A)
        self.assertEqual(response.status_code, 401)
        with mock.patch.object(main, "BLOCKED", {"abc-123"}):
            status, _, _ = await self.request()
        self.assertEqual(status, 410)
        self.assertEqual(CDN.requests, [])

    def test_cache_is_bounded_by_age_and_size(self):
        def add(name, age):
            path = self.files / name
            path.write_bytes(bytes(600 * 1024))
            os.utime(path, (time() - age, time() - age))

        for name, age in (("new.m4a", 0), ("older.m4a", 60), ("expired.m4a", 7200)):
            add(name, age)
        with mock.patch.object(m4a, "EPISODE_CACHE_TIME", 3600):
            m4a.prune()
            self.assertEqual(sorted(p.name for p in self.files.iterdir()), ["new.m4a", "older.m4a"])
            with mock.patch.object(m4a, "EPISODE_CACHE_SIZE_MB", 1):
                m4a.prune()
        self.assertEqual([p.name for p in self.files.iterdir()], ["new.m4a"])


if __name__ == "__main__":
    unittest.main()
