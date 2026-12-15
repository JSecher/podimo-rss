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
from podimo.client import PodimoClient  # noqa: E402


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


# Podimo's real answer to the anonymous pre-register query, captured 2026-12-15.
PREREGISTER_FAILS = FakeResponse(200, {
    "data": None,
    "errors": [{
        "message": "Guest sign-in is disabled",
        "locations": [{"line": 1, "column": 139}],
        "path": ["tokenWithPreregisterUser"],
        "extensions": {"exception": {"code": "guest_signin_disabled",
                                     "message": "Guest sign-in is disabled"}},
    }],
})


def make_client():
    return PodimoClient("someone@example.com", "pw", "dk", "da-DK")


class PostErrorReporting(unittest.IsolatedAsyncioTestCase):
    async def test_graphql_errors_are_included_in_the_exception(self):
        scraper = FakeScraper({"AuthorizationPreregisterUser": PREREGISTER_FAILS})
        with self.assertRaises(RuntimeError) as ctx:
            await make_client().getPreregisterToken(scraper)
        msg = str(ctx.exception)
        self.assertIn("no valid data", msg)
        self.assertIn("AuthorizationPreregisterUser", msg)
        self.assertIn("Guest sign-in is disabled", msg)
        self.assertIn("guest_signin_disabled", msg)

    async def test_non_200_includes_a_body_snippet(self):
        resp = FakeResponse(403, None, text="<html>Just a moment...</html>")
        scraper = FakeScraper({"AuthorizationPreregisterUser": resp})
        with self.assertRaises(RuntimeError) as ctx:
            await make_client().getPreregisterToken(scraper)
        self.assertIn("403", str(ctx.exception))
        self.assertIn("Just a moment", str(ctx.exception))

    async def test_non_json_200_is_reported_not_raised_as_valueerror(self):
        resp = FakeResponse(200, None, text="<html>maintenance</html>")
        scraper = FakeScraper({"AuthorizationPreregisterUser": resp})
        with self.assertRaises(RuntimeError) as ctx:
            await make_client().getPreregisterToken(scraper)
        self.assertIn("maintenance", str(ctx.exception))

    async def test_long_bodies_are_truncated(self):
        resp = FakeResponse(500, None, text="x" * 5000)
        scraper = FakeScraper({"AuthorizationPreregisterUser": resp})
        with self.assertRaises(RuntimeError) as ctx:
            await make_client().getPreregisterToken(scraper)
        self.assertLess(len(str(ctx.exception)), 600)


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

    async def test_podimo_failing_before_credentials_is_503_not_401(self):
        # The pre-register / onboarding steps never see the user's password, so
        # a failure there can't be a credentials problem.
        resp = await self.get_feed(FakeScraper({"AuthorizationPreregisterUser": PREREGISTER_FAILS}))
        self.assertEqual(resp.status_code, 503)
        self.assertIn("Retry-After", resp.headers)
        self.assertNotIn("correct credentials", (await resp.get_data(as_text=True)))

    async def test_onboarding_failure_is_also_503(self):
        ok = FakeResponse(200, {"data": {"tokenWithPreregisterUser": {"token": "t"}}})
        bad = FakeResponse(200, {"data": None, "errors": [{"message": "boom"}]})
        resp = await self.get_feed(FakeScraper({
            "AuthorizationPreregisterUser": ok, "OnboardingQuery": bad}))
        self.assertEqual(resp.status_code, 503)

    async def test_rejected_credentials_still_401(self):
        ok = FakeResponse(200, {"data": {"tokenWithPreregisterUser": {"token": "t"}}})
        onboarding = FakeResponse(200, {"data": {"userOnboardingFlow": {"id": "o"}}})
        rejected = FakeResponse(200, {"data": {"tokenWithCredentials": None}})
        resp = await self.get_feed(FakeScraper({
            "AuthorizationPreregisterUser": ok,
            "OnboardingQuery": onboarding,
            "AuthorizationAuthorize": rejected}))
        self.assertEqual(resp.status_code, 401)

    async def test_audio_route_also_answers_503(self):
        client = main.app.test_client()
        with patched_scraper(FakeScraper({"AuthorizationPreregisterUser": PREREGISTER_FAILS})):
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
        scraper = FakeScraper({
            "AuthorizationPreregisterUser": FakeResponse(200, {"data": {"tokenWithPreregisterUser": {"token": "t"}}}),
            "OnboardingQuery": FakeResponse(200, {"data": {"userOnboardingFlow": {"id": "o"}}}),
            "AuthorizationAuthorize": FakeResponse(200, {"data": {"tokenWithCredentials": {"token": "secret-token"}}}),
        })
        with self.assertLogs(level="INFO") as logs:
            client = await main.check_auth("someone@example.com", "pw", "dk", "da-DK", scraper)
        self.assertIsNotNone(client)
        joined = "\n".join(logs.output)
        self.assertIn("login succeeded", joined.lower())
        self.assertNotIn("someone@example.com", joined)
        self.assertNotIn("secret-token", joined)


if __name__ == "__main__":
    unittest.main()
