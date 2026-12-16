"""Regression tests for how Podimo login failures are reported.

Run with:  python -m unittest discover -s tests -v
"""
import base64
import os
import sys
import tempfile
import unittest
from contextlib import contextmanager
from unittest import mock

# Must be set before podimo.config / podimo.cache are imported: the caches are
# created at import time.
os.environ["CACHE_DIR"] = tempfile.mkdtemp(prefix="podimo-test-cache-")
os.environ["STORE_TOKENS_ON_DISK"] = "false"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main  # noqa: E402
from podimo import cache  # noqa: E402
from podimo.client import PodimoClient, PodimoUnavailableError  # noqa: E402


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text is not None else str(payload)

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class FakeScraper:
    """Answers each GraphQL operation from a dict keyed by operation name."""

    def __init__(self, replies):
        self.replies = replies
        self.seen = []

    def post(self, url, headers=None, cookies=None, json=None, timeout=None):
        query = json["query"]
        for name, reply in self.replies.items():
            if name in query:
                self.seen.append(name)
                return reply
        raise AssertionError(f"unexpected query: {query[:60]}")


def graphql_error(message, code):
    """A failed reply in the shape Podimo uses (seen for guest_signin_disabled)."""
    return FakeResponse(200, {
        "data": None,
        "errors": [{"message": message, "extensions": {"exception": {"code": code}}}],
    })


def login_ok(token="secret-token"):
    return FakeResponse(200, {"data": {"tokenWithCredentials": {"token": token}}})


def make_client():
    return PodimoClient("someone@example.com", "pw", "dk", "da-DK")


class PostErrorReporting(unittest.IsolatedAsyncioTestCase):
    async def login_error(self, response):
        scraper = FakeScraper({"AuthorizationAuthorize": response})
        with self.assertRaises(PodimoUnavailableError) as ctx:
            await make_client().podimoLogin(scraper)
        return str(ctx.exception)

    async def test_graphql_errors_are_included_in_the_exception(self):
        msg = await self.login_error(graphql_error("Argument Validation Error", "bad_request"))
        self.assertIn("no valid data", msg)
        self.assertIn("AuthorizationAuthorize", msg)
        self.assertIn("Argument Validation Error", msg)
        self.assertIn("bad_request", msg)

    async def test_non_200_includes_a_body_snippet(self):
        msg = await self.login_error(FakeResponse(403, None, text="<html>Just a moment...</html>"))
        self.assertIn("403", msg)
        self.assertIn("Just a moment", msg)

    async def test_non_json_200_is_reported_not_raised_as_valueerror(self):
        msg = await self.login_error(FakeResponse(200, None, text="<html>maintenance</html>"))
        self.assertIn("maintenance", msg)

    async def test_long_bodies_are_truncated(self):
        msg = await self.login_error(FakeResponse(500, None, text="x" * 5000))
        self.assertLess(len(msg), 600)


class LoginRequest(unittest.IsolatedAsyncioTestCase):
    async def test_login_is_one_direct_request_without_guest_token(self):
        scraper = mock.Mock()
        scraper.post.return_value = login_ok()
        await make_client().podimoLogin(scraper)
        scraper.post.assert_called_once()
        kwargs = scraper.post.call_args.kwargs
        self.assertNotIn("authorization", kwargs["headers"])
        self.assertEqual(kwargs["json"]["variables"],
                         {"email": "someone@example.com", "password": "pw", "locale": "da-DK"})


class StaleToken(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        cache.TOKENS.clear()
        cache.podcast_cache.clear()

    async def fetch_with_error(self, code):
        client = make_client()
        client.token = "old"
        cache.insertIntoTokenCache(client.key, client.token)
        scraper = FakeScraper({"ChannelEpisodesQuery": graphql_error("nope", code)})
        with self.assertRaises(RuntimeError):
            await client.getPodcasts("abc-123", scraper)
        return client.key in cache.TOKENS

    async def test_unauthorized_evicts_the_cached_token(self):
        self.assertFalse(await self.fetch_with_error("unauthorized"))

    async def test_other_errors_keep_the_cached_token(self):
        self.assertTrue(await self.fetch_with_error("internal_error"))


@contextmanager
def patched_scraper(scraper):
    class Ctx:
        def __enter__(self_inner):
            return scraper

        def __exit__(self_inner, *a):
            return False

    with mock.patch.object(main.cloudscraper, "create_scraper", lambda: Ctx()):
        yield


def basic_auth(user, pw):
    token = base64.b64encode(f"{user}:{pw}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


class FeedStatusCodes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        cache.TOKENS.clear()
        cache.cookie_jars.clear()

    async def get_feed(self, scraper):
        client = main.app.test_client()
        with patched_scraper(scraper):
            return await client.get(
                "/feed/abc-123.xml",
                headers=basic_auth("someone@example.com,dk,da-DK", "pw"),
            )

    async def test_unrecognised_login_error_is_503_not_401(self):
        resp = await self.get_feed(FakeScraper({
            "AuthorizationAuthorize": graphql_error("boom", "something_new")}))
        self.assertEqual(resp.status_code, 503)
        self.assertIn("Retry-After", resp.headers)
        self.assertNotIn("correct credentials", (await resp.get_data(as_text=True)))

    async def test_rejected_credentials_still_401(self):
        resp = await self.get_feed(FakeScraper({
            "AuthorizationAuthorize": graphql_error("Invalid password", "invalid_password")}))
        self.assertEqual(resp.status_code, 401)

    async def test_missing_token_is_401(self):
        resp = await self.get_feed(FakeScraper({
            "AuthorizationAuthorize": FakeResponse(200, {"data": {"tokenWithCredentials": None}})}))
        self.assertEqual(resp.status_code, 401)

    async def test_audio_route_also_answers_503(self):
        client = main.app.test_client()
        with patched_scraper(FakeScraper({"AuthorizationAuthorize": FakeResponse(503, None, text="down")})):
            resp = await client.get(
                "/audio/abc-123/ep1.mp3?region=dk&locale=da-DK",
                headers=basic_auth("someone@example.com", "pw"),
            )
        self.assertEqual(resp.status_code, 503)

    async def test_missing_basic_auth_is_401(self):
        resp = await main.app.test_client().get("/feed/abc-123.xml")
        self.assertEqual(resp.status_code, 401)


class LoginLogging(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        cache.TOKENS.clear()

    async def test_successful_login_is_logged_at_info_without_the_email(self):
        scraper = FakeScraper({"AuthorizationAuthorize": login_ok()})
        with self.assertLogs(level="INFO") as logs:
            client = await main.check_auth("someone@example.com", "pw", "dk", "da-DK", scraper)
        self.assertIsNotNone(client)
        joined = "\n".join(logs.output)
        self.assertIn("login succeeded", joined.lower())
        self.assertNotIn("someone@example.com", joined)
        self.assertNotIn("secret-token", joined)


if __name__ == "__main__":
    unittest.main()
