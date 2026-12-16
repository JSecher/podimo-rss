# Copyright 2022 Thijs Raymakers
#
# Licensed under the EUPL, Version 1.2 or – as soon they
# will be approved by the European Commission - subsequent
# versions of the EUPL (the "Licence");
# You may not use this work except in compliance with the
# Licence.
# You may obtain a copy of the Licence at:
#
# https://joinup.ec.europa.eu/software/page/eupl
#
# Unless required by applicable law or agreed to in
# writing, software distributed under the Licence is
# distributed on an "AS IS" basis,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either
# express or implied.
# See the Licence for the specific language governing
# permissions and limitations under the Licence.

from email.utils import parseaddr
from random import choice
from hashlib import sha256
from urllib.parse import urlparse
import asyncio
import re
from functools import wraps, partial

def randomHexId(length: int):
    string = []
    hex_chars = list("1234567890abcdef")
    for _ in range(length):
        string.append(choice(hex_chars))
    return "".join(string)


def token_key(username, password):
    key = sha256(
        b"~".join([username.encode("utf-8"), password.encode("utf-8")])
    ).hexdigest()
    return key

# Verify if it is actually an email address
def is_correct_email_address(username):
    return "@" in parseaddr(username)[1]


def generateHeaders(authorization, locale):
    headers = {
        'user-os': 'android',
        'user-agent': 'Podimo/2.45.1 build 566/Android 33',
        'user-version': '2.45.1',
        'user-locale': locale,
        "user-unique-id": randomHexId(16)
    }
    if authorization:
        headers["authorization"] = authorization
    return headers

# feedgen's itunes:image validation only accepts URLs ending in ".jpg" or
# ".png" and raises ValueError otherwise, but Podimo's CDN now serves cover
# art as WebP (see https://github.com/ThijsRay/podimo/issues/52). Podcast
# apps render WebP artwork fine in practice, so store the URL directly
# instead of dropping episode artwork or failing the whole feed.
def set_itunes_image(extension, url):
    try:
        extension.itunes_image(url)
    except ValueError:
        mangled_attr = f"_{type(extension).__name__}__itunes_image"
        setattr(extension, mangled_attr, url)


# Some Podimo episodes resolve to an HLS manifest instead of a direct audio
# file. Podcast apps that fetch the enclosure and pipe it straight into
# ffmpeg (e.g. AudiobookShelf) can't auto-detect HLS from a raw byte stream
# with no extension/mime hint, so those downloads fail. Query strings (e.g.
# signed-URL auth params) are stripped before checking the extension.
def is_hls_url(url):
    if not url:
        return False
    return urlparse(url).path.lower().endswith(".m3u8")


# Anything outside what XML 1.0 allows, mostly control characters. A single one
# in a title or description makes lxml reject the whole feed.
XML_ILLEGAL_CHARS = re.compile(r"[^\t\n\r\x20-\uD7FF\uE000-\uFFFD\U00010000-\U0010FFFF]")

def strip_xml_illegal_chars(value):
    """Return a copy of a (nested) API response without those characters."""
    if isinstance(value, str):
        return XML_ILLEGAL_CHARS.sub("", value)
    if isinstance(value, dict):
        return {k: strip_xml_illegal_chars(v) for k, v in value.items()}
    if isinstance(value, list):
        return [strip_xml_illegal_chars(v) for v in value]
    return value


def async_wrap(func):
    @wraps(func)
    async def run(*args, loop=None, executor=None, **kwargs):
        if loop is None:
            loop = asyncio.get_event_loop()
        pfunc = partial(func, *args, **kwargs)
        return await loop.run_in_executor(executor, pfunc)
    return run
