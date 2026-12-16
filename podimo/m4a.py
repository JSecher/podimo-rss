"""Complete .m4a episodes: Podimo's AAC repackaged without re-encoding.

An MP4 with its index up front (so players can seek) can't be written to a
pipe, so the whole episode is fetched and written to CACHE_DIR before the
first byte is sent. Finished files are kept for a while and reused.
"""
import asyncio
import logging
import os
import re
import shutil
import tempfile
from functools import partial
from hashlib import sha256
from pathlib import Path
from time import time
from urllib.parse import urljoin, urlparse

from aiohttp import ClientError, ClientSession, ClientTimeout
from quart import Response, request, send_file
from werkzeug.datastructures import ContentRange
from yarl import URL

from podimo.config import CACHE_DIR, EPISODE_CACHE_SIZE_MB, EPISODE_CACHE_TIME, FFMPEG_PATH
from podimo.utils import generateHeaders

MIMETYPE = "audio/x-m4a"  # what Apple's podcast specification asks for
EPISODE_DIR = Path(CACHE_DIR, "episodes")
CONNECTIONS = 8  # files fetched at once for one episode
ATTEMPTS = 3  # per file, for errors that tend to pass

# Finished file path -> the task that is writing it
preparing = {}


def episode_path(url):
    # The query string of a signed URL changes each time it is signed; the
    # host and path stay the same for the same audio.
    parts = urlparse(url)
    key = sha256(f"{parts.netloc}{parts.path}".encode()).hexdigest()
    return EPISODE_DIR / f"{key}.m4a"


def prune(incoming=0):
    """Delete finished files older than EPISODE_CACHE_TIME, and the oldest ones
    until what is left, plus `incoming` bytes, fits in EPISODE_CACHE_SIZE_MB."""
    # A work directory that got no new file for an hour was left behind by a
    # process that was killed mid-preparation
    for leftover in EPISODE_DIR.glob("tmp-*"):
        if time() - leftover.stat().st_mtime > 3600:
            shutil.rmtree(leftover, ignore_errors=True)

    total = incoming
    files = [(path.stat(), path) for path in EPISODE_DIR.glob("*.m4a")]
    files.sort(key=lambda file: file[0].st_mtime, reverse=True)
    for index, (stat, path) in enumerate(files):
        total += stat.st_size
        # The newest file stays even if it alone is over the limit, as a player
        # may fetch it in several Range requests.
        too_big = total > EPISODE_CACHE_SIZE_MB * 1024 * 1024 and (index or incoming)
        if too_big or time() - stat.st_mtime > EPISODE_CACHE_TIME:
            path.unlink(missing_ok=True)


def cached(url):
    """The finished file for the episode at `url`, or None."""
    prune()
    path = episode_path(url)
    return path if path.exists() else None


async def prepare(url, label, locale, resolve_url):
    """Write the finished file for the episode at `url` and return its path.

    Concurrent callers share one preparation. It runs in a task of its own, so
    a client that gives up doesn't stop it and finds the file on a retry.
    """
    path = episode_path(url)
    task = preparing.get(path)
    if task is None:
        task = preparing[path] = asyncio.ensure_future(build(url, path, label, locale, resolve_url))
        task.add_done_callback(partial(finished, path, label))
    await asyncio.shield(task)
    return path


def finished(path, label, task):
    del preparing[path]
    if not task.cancelled() and task.exception():
        logging.error(f"Could not prepare M4A of {label}: {task.exception()}")


async def build(url, path, label, locale, resolve_url):
    logging.info(f"Preparing M4A of {label}")
    started = time()
    try:
        await remux(url, path, locale)
    except Exception as e:
        # Most likely an expired signed URL: get a fresh one and try once more
        logging.warning(f"Preparing M4A of {label} failed, retrying with a refreshed episode URL: {e}")
        url, hls, _ = await resolve_url(force_refresh=True)
        if not hls:
            raise
        await remux(url, path, locale)
    logging.info(f"Prepared M4A of {label}: {path.stat().st_size} bytes in {time() - started:.1f}s")


async def remux(url, path, locale):
    EPISODE_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=EPISODE_DIR, prefix="tmp-") as directory:
        playlist = await download(url, Path(directory), locale)
        output = Path(directory, "episode.m4a")
        await run_ffmpeg(playlist, output)
        prune(incoming=output.stat().st_size)
        os.replace(output, path)


def best_variant(playlist):
    """The URI of the highest-bandwidth variant in a master playlist, or None if
    this is not a master playlist. ffmpeg's own choice can be a lower one."""
    variants = []
    bandwidth = None
    for line in map(str.strip, playlist.splitlines()):
        if line.startswith("#EXT-X-STREAM-INF:"):
            match = re.search(r"[:,]BANDWIDTH=(\d+)", line)
            bandwidth = int(match[1]) if match else 0
        elif bandwidth is not None and line and not line.startswith("#"):
            variants.append((bandwidth, line))
            bandwidth = None
    return max(variants, key=lambda variant: variant[0])[1] if variants else None


async def fetch(session, url):
    """GET a whole file. Returns it with the final URL, after redirects."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            # encoded=True: re-quoting a signed query string breaks its signature
            async with session.get(URL(url, encoded=True), raise_for_status=True) as response:
                return await response.read(), str(response.url)
        except (ClientError, asyncio.TimeoutError) as e:
            status = getattr(e, "status", None)
            permanent = status and status < 500 and status not in (408, 429)
            if permanent or attempt == ATTEMPTS:
                # Not str(e), which includes the signed URL
                name = urlparse(url).path.rsplit("/", 1)[-1]
                reason = f"HTTP {status}" if status else type(e).__name__
                raise RuntimeError(f"could not fetch {name}: {reason}") from None
            await asyncio.sleep(attempt)


async def download(url, directory, locale):
    """Save the best variant of the HLS stream at `url` in `directory` and
    return the path of a playlist pointing at the copies.

    ffmpeg could read `url` itself, but it skips a segment it can't get and
    still exits successfully, which would cache a file with a hole in it. Here
    every file has to arrive complete.
    """
    headers = {"user-agent": generateHeaders(None, locale)["user-agent"]}
    timeout = ClientTimeout(total=None, sock_connect=10, sock_read=30)
    async with ClientSession(headers=headers, timeout=timeout) as session:
        body, url = await fetch(session, url)
        variant = best_variant(body.decode())
        if variant:
            body, url = await fetch(session, urljoin(url, variant))

        names = {}  # remote URL -> local file name

        def local(uri):
            remote = urljoin(url, uri)
            suffix = Path(urlparse(remote).path).suffix or ".ts"
            return names.setdefault(remote, f"{len(names)}{suffix}")

        lines = []
        for line in map(str.strip, body.decode().splitlines()):
            if line.startswith("#"):  # keys and init segments are in URI="..."
                line = re.sub(r'(?<=[:,])URI="([^"]*)"', lambda m: f'URI="{local(m[1])}"', line)
            elif line:
                line = local(line)
            lines.append(line)
        if "#EXT-X-ENDLIST" not in lines:
            raise RuntimeError("the playlist has no end, so it is not the whole episode")

        todo = iter(names.items())

        async def worker():
            for remote, name in todo:
                content, _ = await fetch(session, remote)
                (directory / name).write_bytes(content)

        workers = [asyncio.ensure_future(worker()) for _ in range(CONNECTIONS)]
        try:
            await asyncio.gather(*workers)
        finally:
            # After one failure the others would carry on downloading
            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    playlist = directory / "index.m3u8"
    playlist.write_text("\n".join(lines))
    return playlist


async def run_ffmpeg(playlist, output):
    process = await asyncio.create_subprocess_exec(
        FFMPEG_PATH, "-nostdin", "-loglevel", "warning",
        "-allowed_extensions", "ALL", "-protocol_whitelist", "file,crypto,data",
        "-i", str(playlist),
        "-map", "0:a:0", "-c:a", "copy", "-movflags", "+faststart", str(output),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await process.communicate()
    finally:
        if process.returncode is None:
            process.kill()
    # A segment that can't be opened is skipped with only a warning
    if process.returncode != 0 or b"Failed to open segment" in stderr:
        tail = stderr[-2000:].decode(errors="replace")
        raise RuntimeError(f"ffmpeg exited with code {process.returncode}: {tail}")


async def send(path):
    """Serve a finished file, with Content-Length and Range support."""
    response = await send_file(path, mimetype=MIMETYPE)
    # A slow client can take longer than RESPONSE_TIMEOUT (60s) over a big file
    response.timeout = None
    response.headers["Accept-Ranges"] = "bytes"
    if request.method == "HEAD":
        # Or the whole file is read, only for the server to drop it
        response.response = response.data_body_class(b"")
        return response

    # Not send_file(conditional=True): Quart 0.18 reports a Content-Range that
    # is one byte short, and answers 500 to "bytes=-N".
    wanted = request.range
    if_range = request.headers.get("If-Range")
    if (wanted and wanted.units == "bytes" and len(wanted.ranges) == 1
            and if_range in (None, response.headers.get("ETag"), response.headers.get("Last-Modified"))):
        size = response.content_length
        start, stop = wanted.ranges[0]
        if stop is None:  # "bytes=N-" or "bytes=-N"
            stop = size
            if start < 0:
                start = max(size + start, 0)
        stop = min(stop, size)
        if start >= stop:
            return Response("Range not satisfiable", 416, {"Content-Range": f"bytes */{size}"})
        await response.response.make_conditional(start, stop)
        response.status_code = 206
        response.content_length = stop - start
        response.content_range = ContentRange("bytes", start, stop, size)
    return response
