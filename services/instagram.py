import asyncio
import logging
import os
import re
import signal
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from uuid import uuid4

import aiohttp

from config import RAPIDAPI_KEY, RAPIDAPI_FALLBACK_KEY
from services.downloader import download_media
from services.http_download import save_response
from services.youtube import _yoinku


log = logging.getLogger(__name__)
REEL_PATH = re.compile(r"/reels?/([A-Za-z0-9_-]+)/?", re.IGNORECASE)
IMAGE_SUFFIXES = {".jpeg", ".jpg", ".png", ".webp"}
VIDEO_SUFFIXES = {".mp4", ".m4v", ".webm", ".mov"}
DIRECT_REEL_TIMEOUT = 30
YOINKU_REEL_TIMEOUT = 105


def _media_candidates(data, kind=None):
    if isinstance(data, list):
        for item in data:
            yield from _media_candidates(item, kind)
    elif isinstance(data, dict):
        media_type = data.get("type")
        if media_type in ("video", "image"):
            kind = media_type
        for key, item in data.items():
            if key in ("video", "video_url", "video_versions"):
                yield from _media_candidates(item, "video")
            elif key in ("thumbnail", "thumbnail_url", "image", "image_url"):
                yield from _media_candidates(item, "image")
            elif key in ("url", "src", "download", "download_url", "media_url") or isinstance(item, (dict, list)):
                yield from _media_candidates(item, kind)
    elif isinstance(data, str):
        try:
            parsed = urlsplit(data)
        except ValueError:
            return
        host = parsed.hostname or ""
        suffix = Path(parsed.path).suffix.lower()
        if parsed.scheme != "https" or not host or parsed.username or suffix == ".m3u8":
            return
        if host == "instagram.com" or host.endswith(".instagram.com"):
            return
        if suffix in IMAGE_SUFFIXES:
            kind = "image"
        elif suffix in VIDEO_SUFFIXES:
            kind = "video"
        if kind or host.endswith((".cdninstagram.com", ".fbcdn.net")):
            yield data, kind


def _media_suffix(path):
    with path.open("rb") as stream:
        start = stream.read(16)
    if start[4:8] == b"ftyp":
        return ".mp4"
    if start.startswith(b"\x1a\x45\xdf\xa3"):
        return ".webm"
    if start.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if start.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if start.startswith(b"RIFF") and start[8:12] == b"WEBP":
        return ".webp"
    return None


async def _download_provider_media(session, data, *, reel):
    candidates = _media_candidates(data)
    if reel:
        candidates = sorted(candidates, key=lambda item: item[1] != "video")
    seen = set()
    for url, kind in candidates:
        if url in seen or (reel and kind == "image"):
            continue
        if len(seen) == 3:
            break
        seen.add(url)
        folder = Path("downloads")
        folder.mkdir(exist_ok=True)
        temporary = folder / f"ig_{uuid4().hex}.part"
        try:
            async with session.get(url, timeout=40) as response:
                response.raise_for_status()
                content_type = response.content_type
                if content_type.startswith("text/") or content_type == "application/json":
                    raise ValueError("Provider returned a web page or playlist")
                await save_response(response, temporary)
            suffix = _media_suffix(temporary)
            if not suffix or (reel and suffix not in VIDEO_SUFFIXES):
                raise ValueError("Provider did not return the expected media")
            return str(temporary.replace(temporary.with_suffix(suffix)))
        except aiohttp.ClientResponseError as exc:
            log.warning("Instagram media candidate failed with HTTP %s", exc.status)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            log.warning("Instagram media candidate rejected (%s)", type(exc).__name__)
        finally:
            temporary.unlink(missing_ok=True)
    raise ValueError("No usable Instagram media returned by the provider")


async def _download_instagram_rapidapi(url: str) -> str:
    endpoint = "https://social-download-all-in-one.p.rapidapi.com/v1/social/autolink"
    headers = {
        "x-rapidapi-key": RAPIDAPI_KEY,
        "x-rapidapi-host": "social-download-all-in-one.p.rapidapi.com",
    }
    async with aiohttp.ClientSession() as session:
        async with session.post(endpoint, json={"url": url}, headers=headers, timeout=15) as response:
            response.raise_for_status()
            data = await response.json(content_type=None)
        return await _download_provider_media(session, data, reel=bool(REEL_PATH.fullmatch(urlsplit(url).path)))


async def _download_instagram_looter(url: str) -> str:
    host = "instagram-looter2.p.rapidapi.com"
    headers = {"x-rapidapi-key": RAPIDAPI_FALLBACK_KEY, "x-rapidapi-host": host}
    shortcode = re.fullmatch(r"/(?:reel|p|tv)/([A-Za-z0-9_-]+)/?", urlsplit(url).path)
    queries = [{"url": url}]
    if shortcode:
        queries.append({"shortcode": shortcode[1]})
    reel = bool(REEL_PATH.fullmatch(urlsplit(url).path))
    async with aiohttp.ClientSession() as session:
        for route in ("/post-dl", "/post"):
            for query in queries:
                try:
                    async with session.get(f"https://{host}{route}", params=query, headers=headers, timeout=20) as response:
                        response.raise_for_status()
                        data = await response.json(content_type=None)
                    return await _download_provider_media(session, data, reel=reel)
                except aiohttp.ClientResponseError as exc:
                    if exc.status in (401, 403, 429):
                        raise
                    log.warning("Instagram Looter %s returned HTTP %s", route, exc.status)
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                    log.warning("Instagram Looter %s did not return usable media (%s)", route, type(exc).__name__)
    raise ValueError("Instagram Looter found no usable media")



async def _download_reel_with_deadline(url):
    downloads = Path("downloads")
    downloads.mkdir(exist_ok=True)
    project = Path(__file__).resolve().parents[1]
    with TemporaryDirectory(dir=downloads) as temp:
        work = Path(temp).resolve()
        # Isolate the blocking extractor and its child processes so timed-out downloads can be stopped.
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from services.downloader import download_sync; print(download_sync(sys.argv[2]))",
            str(project), url, cwd=work, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            start_new_session=os.name == "posix",
        )
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout=DIRECT_REEL_TIMEOUT)
        except (TimeoutError, asyncio.CancelledError):
            if process.returncode is None:
                try:
                    if os.name == "posix":
                        os.killpg(process.pid, signal.SIGKILL)
                    else:
                        process.kill()
                except ProcessLookupError:
                    pass
            await process.wait()
            raise
        if process.returncode != 0:
            raise ValueError("Instagram Reel download failed")
        path = (work / stdout.decode().strip()).resolve()
        if not path.is_relative_to(work) or not path.is_file() or _media_suffix(path) not in VIDEO_SUFFIXES:
            raise ValueError("Instagram Reel did not return a video")
        return str(path.replace(downloads / f"ig_{uuid4().hex}{path.suffix}"))


async def download_instagram(url: str) -> str:
    match = REEL_PATH.fullmatch(urlsplit(url).path)
    if match:
        url = f"https://www.instagram.com/reel/{match[1]}/"

    for key, provider in ((RAPIDAPI_KEY, _download_instagram_rapidapi),
                          (RAPIDAPI_FALLBACK_KEY, _download_instagram_looter)):
        if key:
            try:
                return await provider(url)
            except aiohttp.ClientResponseError as exc:
                log.warning("%s failed with HTTP %s", provider.__name__, exc.status)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                log.warning("%s failed (%s)", provider.__name__, type(exc).__name__)

    key = os.getenv("YOINKU_API_KEY")
    if match and key:
        try:
            return await _download_reel_with_deadline(url)
        except (OSError, TimeoutError, ValueError) as exc:
            log.warning("Direct Instagram Reel download failed (%s); trying Yoinku", type(exc).__name__)
        # Yoinku prepares the media synchronously before returning its download URL.
        async with asyncio.timeout(YOINKU_REEL_TIMEOUT):
            path = Path(await _yoinku(
                url, key, prefix="instagram", max_height=1920, preferred_height=1280,
            ))
        try:
            if _media_suffix(path) not in VIDEO_SUFFIXES:
                raise ValueError("Yoinku did not return a video")
        except (OSError, ValueError):
            path.unlink(missing_ok=True)
            raise
        log.info("Instagram Reel downloaded through Yoinku")
        return str(path)

    path = await download_media(url)
    if match and not path.lower().endswith(tuple(VIDEO_SUFFIXES)):
        Path(path).unlink(missing_ok=True)
        raise ValueError("Instagram Reel did not return a video")
    return path
