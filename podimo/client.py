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

from podimo.config import GRAPHQL_URL, SCRAPER_API, ZENROWS_API
from podimo.utils import (is_correct_email_address, token_key,
                          generateHeaders as gHdrs,
                          async_wrap)
from podimo.cache import insertIntoPodcastCache, getCacheEntry, podcast_cache, TOKENS
from time import time
import logging
import re
if ZENROWS_API is not None:
    from zenrows import ZenRowsClient

# How much of a Podimo response body / error list ends up in a log line.
MAX_DIAGNOSTIC_CHARS = 300


# Login error codes that Podimo's own web player treats as a problem with the
# account or password. Any other failure is not reported as bad credentials.
CREDENTIAL_ERROR_CODES = {"invalid_password", "social_only", "leaked_credentials"}


class PodimoUnavailableError(RuntimeError):
    """The login failed for a reason other than rejected credentials, so
    callers should not report it as a wrong password."""


class PodimoGraphQLError(RuntimeError):
    """Podimo answered with GraphQL errors and no usable data."""

    def __init__(self, message, codes):
        super().__init__(message)
        self.codes = codes


def operation_name(query: str) -> str:
    match = re.match(r"\s*(?:query|mutation)\s+(\w+)", query)
    return match.group(1) if match else query.strip()[:30]


def body_snippet(response) -> str:
    """A short, single-line excerpt of a response body for log messages."""
    try:
        text = response.text or ""
    except Exception:
        return ""
    return " ".join(text.split())[:MAX_DIAGNOSTIC_CHARS]


def error_code(error: dict):
    # Podimo nests the code as extensions.exception.code; other GraphQL
    # servers use extensions.code.
    extensions = error.get("extensions") or {}
    return extensions.get("code") or (extensions.get("exception") or {}).get("code")


def graphql_error_codes(payload) -> set:
    errors = payload.get("errors") if isinstance(payload, dict) else None
    return {error_code(e) for e in errors or [] if isinstance(e, dict)} - {None}


def describe_graphql_errors(payload) -> str:
    """Summarise the `errors` array of a GraphQL response ("" if there is none)."""
    errors = payload.get("errors") if isinstance(payload, dict) else None
    if not errors:
        return ""
    parts = []
    for error in errors if isinstance(errors, list) else [errors]:
        if isinstance(error, dict):
            message = str(error.get("message", error))
            code = error_code(error)
            parts.append(f"{message} [{code}]" if code else message)
        else:
            parts.append(str(error))
    return "; ".join(parts)[:MAX_DIAGNOSTIC_CHARS]


class PodimoClient:
    def __init__(self, username: str, password: str, region: str, locale: str):
        self.username = username
        self.password = password
        self.region = region
        self.locale = locale
        self.cookie_jar = None

        if len(self.username) == 0 or len(self.password) == 0:
            raise ValueError("Empty username or password")
        if len(self.username) > 256 or len(self.password) > 256:
            raise ValueError("Username or password are too long")
        if not is_correct_email_address(username):
            return ValueError("Email is not in the correct format")

        self.key = token_key(username, password)
        self.token = None

    def generateHeaders(self, authorization):
        return gHdrs(authorization, self.locale)

    async def post(self, headers, query, variables, scraper):
        if SCRAPER_API is not None:
            POST_URL = f"https://api.scraperapi.com?api_key={SCRAPER_API}&url={GRAPHQL_URL}&keep_headers=true"
        elif ZENROWS_API is not None:
            scraper = ZenRowsClient(ZENROWS_API)
            POST_URL = GRAPHQL_URL
        else:
            POST_URL = GRAPHQL_URL
        try:
            response = await async_wrap(scraper.post)(POST_URL,
                                            headers=headers,
                                            cookies=self.cookie_jar,
                                            json={"query": query, "variables": variables},
                                            timeout=(6.05, 30)
                                        )
        except Exception as e:
            # requests quotes the URL, API key included, in its error messages,
            # and these end up in the log.
            message = str(e)
            for secret in (SCRAPER_API, ZENROWS_API):
                if secret:
                    message = message.replace(secret, "***")
            if message == str(e):
                raise
            raise RuntimeError(message) from None
        name = operation_name(query)
        if response is None:
            raise RuntimeError(f"Could not receive response for query: {name}")
        if response.status_code != 200:
            raise RuntimeError(f"Podimo returned an error code. Response code was: {response.status_code} for query \"{name}\" (body: {body_snippet(response)})")
        try:
            payload = response.json()
        except ValueError:
            raise RuntimeError(f"Podimo returned a non-JSON response (HTTP 200) for query {name} (body: {body_snippet(response)})")
        result = payload.get("data") if isinstance(payload, dict) else None
        if result is None or (payload.get("errors") and not any(result.values())):
            # HTTP 200 with no data means GraphQL itself failed; the reason
            # is in `errors`, which used to be thrown away.
            raise PodimoGraphQLError(
                f"Podimo returned no valid data for query {name}: {describe_graphql_errors(payload) or 'no errors reported'}",
                graphql_error_codes(payload))
        return result

    async def podimoLogin(self, scraper):
        headers = self.generateHeaders(None)
        logging.debug("AuthorizationAuthorize")
        query = """
            query AuthorizationAuthorize($email: String!, $password: String!, $locale: String) {
                tokenWithCredentials(
                    email: $email
                    password: $password
                    locale: $locale
                ) {
                    token
                }
            }
        """
        variables = {"email": self.username, "password": self.password, "locale": self.locale}
        try:
            result = await self.post(headers, query, variables, scraper)
            credentials = result["tokenWithCredentials"]
        except PodimoGraphQLError as e:
            if e.codes & CREDENTIAL_ERROR_CODES:
                raise ValueError(f"Podimo rejected the credentials: {e}") from e
            raise PodimoUnavailableError(str(e)) from e
        except Exception as e:
            raise PodimoUnavailableError(str(e) or repr(e)) from e

        self.token = credentials and credentials.get("token")
        if not self.token:
            raise ValueError("Invalid Podimo credentials, did not receive token")
        return self.token

    def podcast_cache_key(self, podcast_id):
        # Per account, because a listing holds signed audio URLs. Per locale,
        # because that is sent to Podimo and may change the reply. The region is
        # never sent, so it is left out.
        return f"{self.key}:{self.locale}:{podcast_id}"

    async def getPodcasts(self, podcast_id, scraper):
        cache_key = self.podcast_cache_key(podcast_id)
        podcast = getCacheEntry(cache_key, podcast_cache)
        if podcast:
            timestamp, _ = podcast_cache[cache_key]
            podcastName = self.getPodcastName(podcast)
            logging.debug(f"Got podcast '{podcastName}' ({podcast_id}) from cache ({int(timestamp-time())} seconds left)")
            return podcast

        headers = self.generateHeaders(self.token)
        logging.debug("ChannelEpisodesQuery")
        query = """
            query ChannelEpisodesQuery($podcastId: String!, $limit: Int!, $offset: Int!, $sorting: PodcastEpisodeSorting) {
                episodes: podcastEpisodes(
                podcastId: $podcastId
                converted: true
                published: true
                limit: $limit
                offset: $offset
                sorting: $sorting
                ) {
                ...EpisodeBase
                }
                podcast: podcastById(podcastId: $podcastId) {
                title
                description
                webAddress
                authorName
                language
                images {
                    coverImageUrl
                }
                }
            }

            fragment EpisodeBase on PodcastEpisode {
                id
                artist
                podcastName
                imageUrl
                description
                datetime
                publishDatetime
                title
                audio {
                url
                duration
                }
                streamMedia {
                duration
                url
                }
            }
        """

        limit = 100
        offset = 0
        while True:
            variables = {
                "podcastId": podcast_id,
                "limit": limit,
                "offset": offset,
                "sorting": "PUBLISHED_DESCENDING",
            }
            try:
                result = await self.post(headers, query, variables, scraper)
            except PodimoGraphQLError as e:
                if "unauthorized" in e.codes:
                    # Stale cached token: forget it so the next request logs in again.
                    TOKENS.pop(self.key, None)
                raise
            if offset == 0:
                # podcastName = result[0]['podcastName']
                podcastName = self.getPodcastName(result)
                logging.debug(f"Fetched podcast '{podcastName}' ({podcast_id}) directly")
                fullResult = result
            else:
                fullResult["episodes"] += result["episodes"]
            numEpisodes = len(result["episodes"])
            if numEpisodes == limit:
                logging.debug(f"Fetched {numEpisodes} episodes; fetching more...")
                offset += limit
            else:
                logging.debug(f"Fetched {numEpisodes} episodes; no more to fetch")
                break
        
        insertIntoPodcastCache(cache_key, fullResult)
        return fullResult

    def getPodcastName (self, podcast):
        return list(podcast.values())[1]["title"]
       
