"""Regression tests for the feed, audio proxy, caching and logging bugs (issue #6).

Run with:  python -m unittest discover -s tests -v
"""
import asyncio
import logging
import os
import runpy
import unittest
from contextlib import contextmanager
from unittest import mock
from xml.etree import ElementTree

# Importing this first also points the caches at a temporary directory.
from test_login_errors import (FakeResponse, FakeScraper, basic_auth, login_ok,
                               make_client, patched_scraper)

import aiohttp
from dotenv import dotenv_values

import main
import podimo.client
import podimo.config
from podimo import cache

EMAIL = "someone@example.com"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def episode(episode_id="ep1", url="https://cdn.example/a.mp3", title="An episode", description="About it"):
    return {"id": episode_id, "title": title, "description": description,
            "publishDatetime": "2026-01-01T00:00:00Z", "datetime": None,
            "imageUrl": "https://cdn.example/i.webp", "artist": "Artist", "podcastName": "Show",
            "audio": {"url": url, "duration": 60}, "streamMedia": None}


def listing(episodes, **podcast):
    return {"episodes": episodes, "podcast": {
        "title": "Show", "description": "About", "webAddress": None, "authorName": "Artist",
        "language": "da", "images": {"coverImageUrl": "https://cdn.example/c.jpg"}, **podcast}}


class HeadSession:
    """Stands in for aiohttp.ClientSession: every HEAD gets the same outcome."""

    def __init__(self, status=200, headers=None, error=None):
        self.status = status
        self.headers = {"content-length": "123"} if headers is None else headers
        self.error = error
        self.calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def head(self, url, **kwargs):
        self.calls += 1
        if self.error:
            raise self.error
        return self


@contextmanager
def captured_debug_log():
    """Collects everything logged at DEBUG and up. Unlike assertLogs, it does not
    fail when nothing is logged."""
    lines = []

    class Collect(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage())

    root = logging.getLogger()
    handler, level = Collect(), root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        yield lines
    finally:
        root.removeHandler(handler)
        root.setLevel(level)


class Clean(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for store in (cache.TOKENS, cache.cookie_jars, cache.head_cache, cache.podcast_cache):
            store.clear()
        patcher = mock.patch.object(main, "LOCAL_CREDENTIALS", False)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def build_feed(self, data, session=None):
        with mock.patch.object(main, "ClientSession", lambda: session or HeadSession()):
            xml = await main.podcastsToRss("abc-123", data, "da-DK", EMAIL, "pw", "dk")
        return ElementTree.fromstring(xml).find("channel")


class SecretsInLogs(Clean):
    async def test_web_form_does_not_log_the_password(self):
        with captured_debug_log() as lines:
            resp = await main.app.test_client().post("/", form={
                "email": EMAIL, "password": "hunter2", "podcast_id": "abc-123",
                "region": "dk", "locale": "da-DK"})
        self.assertIn("hunter2", await resp.get_data(as_text=True))  # the page still shows the URL
        self.assertNotIn("hunter2", "\n".join(lines))
        self.assertNotIn("someone", "\n".join(lines))

    async def test_login_does_not_log_the_email(self):
        with captured_debug_log() as lines:
            await make_client().podimoLogin(FakeScraper({"AuthorizationAuthorize": login_ok()}))
        self.assertNotIn(EMAIL, "\n".join(lines))

    async def test_password_in_a_requested_path_is_not_logged(self):
        for path in (f"/audio/{EMAIL}/hunter2/abc-123/ep1.mp3", f"/feed/{EMAIL}/hunter2/abc-123.xml"):
            with captured_debug_log() as lines:
                resp = await main.app.test_client().get(path)
            self.assertEqual(resp.status_code, 404)
            self.assertIn("<redacted>", "\n".join(lines))
            self.assertNotIn("hunter2", "\n".join(lines))

    async def test_api_keys_are_removed_from_request_errors(self):
        for name in ("SCRAPER_API", "ZENROWS_API"):
            scraper = mock.Mock()
            scraper.post.side_effect = ConnectionError("Max retries exceeded with url: /?apikey=key-123&url=x")
            # ZenRows replaces the scraper with its own client.
            with mock.patch.object(podimo.client, name, "key-123"), \
                    mock.patch.object(podimo.client, "ZenRowsClient", lambda key: scraper, create=True), \
                    self.assertRaises(RuntimeError) as ctx:
                await make_client().podimoLogin(scraper)
            self.assertIn("Max retries exceeded", str(ctx.exception))
            self.assertNotIn("key-123", str(ctx.exception))
            self.assertNotIn("key-123", str(ctx.exception.__cause__))

    async def test_urllib3_does_not_log_request_urls(self):
        with captured_debug_log():
            self.assertFalse(logging.getLogger("urllib3.connectionpool").isEnabledFor(logging.DEBUG))

    def test_example_config_does_not_turn_debug_on(self):
        self.assertNotIn("DEBUG", dotenv_values(os.path.join(ROOT, ".env.example")))


class StartupLog(unittest.TestCase):
    def test_configuration_dump_has_no_secrets(self):
        with mock.patch.multiple(podimo.config, DEBUG=True, PODIMO_EMAIL=EMAIL,
                                 ZENROWS_API="zenrows-secret", SCRAPER_API="scraper-secret",
                                 HTTP_PROXY="http://user:proxy-secret@proxy.invalid"), \
                mock.patch("hypercorn.asyncio.serve", new=mock.AsyncMock()), \
                captured_debug_log() as lines:
            runpy.run_path(os.path.join(ROOT, "main.py"), run_name="__main__")
        joined = "\n".join(lines)
        self.assertIn("SCRAPER_API: set", joined)
        self.assertIn("HTTP_PROXY", joined)
        for secret in (EMAIL, "zenrows-secret", "scraper-secret", "proxy-secret"):
            self.assertNotIn(secret, joined)


class BadEpisodes(Clean):
    async def test_control_characters_are_stripped(self):
        channel = await self.build_feed(listing(
            [episode(title="Bad\x0btitle", description="line one\nline\x00 two\ud800 æ 🎧")],
            title="Sh\x0bow", authorName="Art\x1fist"))
        self.assertEqual(channel.findtext("title"), "Show")
        self.assertEqual(channel.findtext("item/title"), "Badtitle")
        self.assertEqual(channel.findtext("item/description"), "line one\nline two æ 🎧")

    async def test_episode_without_title_or_description(self):
        channel = await self.build_feed(listing([episode(title=None, description=None), episode("ep2")]))
        self.assertEqual(len(channel.findall("item")), 2)

    async def assert_listed_without_size(self, session):
        channel = await self.build_feed(listing([episode()]), session)
        enclosure = channel.find("item/enclosure")
        self.assertEqual(enclosure.get("url"), "https://cdn.example/a.mp3")
        self.assertEqual(enclosure.get("length"), "0")
        self.assertEqual(enclosure.get("type"), "audio/mpeg")
        self.assertIsNone(cache.getHeadEntry("ep1"))

    async def test_head_connection_error(self):
        await self.assert_listed_without_size(HeadSession(error=aiohttp.ClientConnectionError("reset")))

    async def test_head_timeout_after_all_retries(self):
        session = HeadSession(error=asyncio.TimeoutError())
        with mock.patch.object(main.asyncio, "sleep", new=mock.AsyncMock()):
            await self.assert_listed_without_size(session)
        self.assertEqual(session.calls, 3)

    async def test_failed_head_response_is_not_the_file_size(self):
        await self.assert_listed_without_size(HeadSession(403, {"content-length": "243"}))

    async def test_guessed_content_type_is_kept(self):
        session = HeadSession(headers={"content-length": "9", "content-type": "application/octet-stream"})
        info = await main.urlHeadInfo(session, "wav", "https://cdn.example/a.wav", "da-DK")
        self.assertEqual(info, ("9", "audio/x-wav"))

    async def test_content_type_header_is_used_when_the_url_says_nothing(self):
        session = HeadSession(headers={"content-length": "9", "content-type": "audio/mp4"})
        info = await main.urlHeadInfo(session, "signed", "https://cdn.example/a?sig=1", "da-DK")
        self.assertEqual(info, ("9", "audio/mp4"))


class EmptyShow(Clean):
    async def test_show_without_episodes(self):
        channel = await self.build_feed(listing([]))
        self.assertEqual(channel.findtext("title"), "Show")
        self.assertEqual(channel.findall("item"), [])

    async def test_show_without_episodes_or_metadata(self):
        channel = await self.build_feed(listing(
            [], title=None, description=None, authorName=None, language=None,
            images={"coverImageUrl": None}))
        self.assertEqual(channel.findtext("title"), "abc-123")
        self.assertEqual(channel.findtext("language"), "da-DK")


class OldHlsLinks(Clean):
    async def test_hls_media_url_is_not_rewritten(self):
        url = "https://hls-media.podimo.com/abc/main.m3u8"
        self.assertEqual(main.extract_audio_url(episode(url=url))[0], url)
        channel = await self.build_feed(listing([episode(url=url)]))
        # Any file type: this is about going through the proxy at all.
        self.assertRegex(channel.find("item/enclosure").get("url"),
                         r"/audio/abc-123/ep1\.\w+\?region=dk&locale=da-DK")


class AudioRegionAndLocale(Clean):
    async def used_by_proxy(self, username, query=""):
        check_auth = mock.AsyncMock(return_value=None)
        with mock.patch.object(main, "check_auth", check_auth):
            await main.app.test_client().get(f"/audio/abc-123/ep1.mp3{query}",
                                             headers=basic_auth(username, "pw"))
        return check_auth.call_args.args[:4]

    async def test_query_string_is_used_with_an_email_username(self):
        self.assertEqual(await self.used_by_proxy(EMAIL, "?region=dk&locale=da-DK"),
                         (EMAIL, "pw", "dk", "da-DK"))

    async def test_username_suffix_still_works(self):
        self.assertEqual(await self.used_by_proxy(f"{EMAIL},dk,da-DK"), (EMAIL, "pw", "dk", "da-DK"))

    async def test_default_without_either(self):
        self.assertEqual(await self.used_by_proxy(EMAIL), (EMAIL, "pw", "nl", "nl-NL"))


class CacheHeaders(Clean):
    async def test_errors_are_not_cacheable(self):
        client = main.app.test_client()
        for path, status in (("/feed/abc-123.xml", 401), ("/nothing", 404)):
            resp = await client.get(path)
            self.assertEqual(resp.status_code, status)
            self.assertEqual(resp.headers["Cache-Control"], "no-store")

    async def test_server_errors_are_not_cacheable(self):
        with patched_scraper(FakeScraper({"AuthorizationAuthorize": FakeResponse(500, text="down")})):
            resp = await main.app.test_client().get("/feed/abc-123.xml", headers=basic_auth(EMAIL, "pw"))
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.headers["Cache-Control"], "no-store")

    async def test_success_is_still_cacheable(self):
        resp = await main.app.test_client().get("/")
        self.assertEqual(resp.headers["Cache-Control"], "max-age=900")


def episodes_reply(url):
    return FakeResponse(200, {"data": listing([episode(url=url)])})


class PodcastCache(Clean):
    async def fetch(self, username, locale, url):
        client = podimo.client.PodimoClient(username, "pw", "dk", locale)
        data = await client.getPodcasts("abc-123", FakeScraper({"ChannelEpisodesQuery": episodes_reply(url)}))
        return data["episodes"][0]["audio"]["url"]

    async def test_listing_is_not_shared_between_accounts_or_locales(self):
        self.assertEqual(await self.fetch("a@example.com", "da-DK", "a"), "a")
        self.assertEqual(await self.fetch("b@example.com", "da-DK", "b"), "b")
        self.assertEqual(await self.fetch("a@example.com", "nl-NL", "a-nl"), "a-nl")
        # Same account and locale: served from the cache.
        self.assertEqual(await self.fetch("a@example.com", "da-DK", "new"), "a")

    async def test_audio_proxy_refresh_drops_the_cached_listing(self):
        scraper = FakeScraper({"AuthorizationAuthorize": login_ok(),
                               "ChannelEpisodesQuery": episodes_reply("https://cdn.example/old.m3u8")})
        refreshed = []

        async def transcode(url, locale, resolve_url):
            scraper.replies["ChannelEpisodesQuery"] = episodes_reply("https://cdn.example/new.m3u8")
            refreshed.append((await resolve_url(force_refresh=True))[0])
            yield b"audio"

        with patched_scraper(scraper), mock.patch.object(main, "stream_hls_episode_as_mp3", transcode):
            resp = await main.app.test_client().get(
                "/audio/abc-123/ep1.mp3?region=dk&locale=da-DK", headers=basic_auth(EMAIL, "pw"))
            self.assertEqual(await resp.get_data(), b"audio")
        self.assertEqual(refreshed, ["https://cdn.example/new.m3u8"])


if __name__ == "__main__":
    unittest.main()
