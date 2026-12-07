import json
import logging
import os
import subprocess
from fractions import Fraction
from time import monotonic

from services.mp4 import boxes, preview_header


TELEGRAM_UPLOAD_LIMIT = 50 * 1024 * 1024
PROBE_TIMEOUT = 3
HEADER_PROBE_TIMEOUT = 2
REMUX_TIMEOUT = 3
TRANSCODE_TIMEOUT = 12
COVER_TIMEOUT = 2


def _probe(path, *, headers_only=False):
    options = ["-nofind_stream_info"] if headers_only else ["-probesize", "1M", "-analyzeduration", "1000000"]
    timeout = HEADER_PROBE_TIMEOUT if headers_only else PROBE_TIMEOUT
    try:
        output = subprocess.run(
            [
                "ffprobe", "-v", "error", *options, "-show_entries",
                "stream=codec_type,codec_name,pix_fmt,level,width,height,sample_aspect_ratio:"
                "stream_side_data=rotation:stream_tags=rotate:stream_disposition=attached_pic:"
                "format=format_name:format_tags=major_brand",
                "-of", "json", path,
            ],
            capture_output=True, text=True, timeout=timeout, check=True,
        )
        info = json.loads(output.stdout)
        streams = info["streams"]
        video = next(
            (stream for stream in streams
             if stream.get("codec_type") == "video" and not stream.get("disposition", {}).get("attached_pic")),
            {},
        )
        audio = [stream.get("codec_name") for stream in streams if stream.get("codec_type") == "audio"]
        return info.get("format", {}), video, audio
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError) as error:
        logging.warning("Video %s probe failed (%s).",
                        "header" if headers_only else "stream", type(error).__name__)
        return {}, {}, []


def _display_geometry(stream):
    if not stream:
        return {}, False
    try:
        width, height = int(stream["width"]), int(stream["height"])
        aspect = stream.get("sample_aspect_ratio") or "1:1"
        sar = Fraction(1) if aspect in ("N/A", "0:1") else Fraction(aspect.replace(":", "/"))
        rotation = next(
            (item["rotation"] for item in stream.get("side_data_list", []) if "rotation" in item),
            stream.get("tags", {}).get("rotate", 0),
        )
        rotation = int(rotation or 0) % 360
        width = round(width * sar)
        if rotation in (90, 270):
            width, height = height, width
        if width > 0 and height > 0:
            return {"width": width, "height": height}, sar != 1 or rotation != 0
    except (ValueError, KeyError, TypeError, ZeroDivisionError):
        logging.warning("Could not determine Telegram video dimensions.")
    return {}, False


def _has_fast_start(path, file_size):
    # Telegram can stream the original MP4 when its index precedes the media data.
    with open(path, "rb") as video:
        for atom, _ in boxes(video, 0, file_size):
            if atom == b"moov":
                return True
            if atom == b"mdat":
                return False
    return False


def _convert_video(path, copy_video, copy_audio):
    output_path = os.path.splitext(path)[0] + "_ios.mp4"
    audio_options = ["-c:a", "copy"] if copy_audio else ["-c:a", "aac", "-b:a", "128k"]
    encoding = [
        # FFmpeg autorotates during encoding. Convert the resulting display shape to square pixels.
        "-vf", (
            "scale=w='max(2,trunc(min(720,min(iw,1280*dar))/2)*2)'"
            ":h='max(2,trunc(ow/dar/2)*2)',setsar=1"
        ),
        "-c:v", "libx264", "-profile:v", "main", "-level", "3.1",
        "-crf", "24", "-pix_fmt", "yuv420p", "-threads", "1",
    ]
    modes = (("-c:v", "copy"),) if copy_video else (
        (*encoding, "-preset", "superfast"), (*encoding, "-preset", "veryfast"),
    )
    budget = REMUX_TIMEOUT if copy_video else TRANSCODE_TIMEOUT
    deadline = monotonic() + budget

    for options in modes:
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        cmd = [
            "ffmpeg", "-nostdin", "-y", "-i", path, "-map", "0:V:0", "-map", "0:a:0?",
            *options, *audio_options, "-movflags", "+faststart", output_path,
        ]
        try:
            result = subprocess.run(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=remaining,
            )
        except subprocess.TimeoutExpired:
            logging.warning("Video preparation reached its %s-second FFmpeg budget.", budget)
            break
        except (OSError, subprocess.SubprocessError) as error:
            logging.warning("Video preparation could not run FFmpeg (%s).", type(error).__name__)
            break
        if result.returncode:
            logging.warning("FFmpeg could not prepare the video (exit code %s).", result.returncode)
            break
        if os.path.exists(output_path) and 0 < os.path.getsize(output_path) <= TELEGRAM_UPLOAD_LIMIT:
            return output_path

    if os.path.exists(output_path):
        os.remove(output_path)
    return path


def video_cover(path: str, *, width: int, height: int) -> bytes | None:
    """Extract one optional preview frame without changing the upload video."""
    if max(width, height) > 20 * min(width, height):
        return None
    scale = min(320 / max(width, height), 1)
    cover_width = max(2, 2 * round(width * scale / 2))
    cover_height = max(2, 2 * round(height * scale / 2))
    try:
        result = subprocess.run(
            [
                "ffmpeg", "-nostdin", "-v", "error", "-threads", "1", "-i", path,
                "-map", "0:V:0", "-frames:v", "1", "-filter_threads", "1",
                "-vf", f"scale={cover_width}:{cover_height},setsar=1",
                "-c:v", "mjpeg", "-threads", "1", "-q:v", "5", "-f", "image2pipe", "pipe:1",
            ],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=COVER_TIMEOUT, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.stdout.startswith(b"\xff\xd8\xff") and len(result.stdout) < 200_000:
        return result.stdout
    return None


def prepare_video(path: str) -> tuple[str, dict[str, int], bool]:
    """Choose the upload file and its streaming settings. Empty dimensions request a document."""
    if not path or not os.path.exists(path):
        return path, {}, False

    size = os.path.getsize(path)
    mp4_dimensions = {}
    if path.lower().endswith(".mp4"):
        mp4_dimensions, streamable = preview_header(path, size)
        if streamable and size <= TELEGRAM_UPLOAD_LIMIT:
            return path, mp4_dimensions, True

    container, video, audio = _probe(path)
    dimensions, needs_normalization = _display_geometry(video)
    if not dimensions:
        if mp4_dimensions:
            return path, mp4_dimensions, False
        # A slow stream probe can still leave usable rotation and size in the file headers.
        _, video, audio = _probe(path, headers_only=True)
        dimensions, needs_normalization = _display_geometry(video)
        if not needs_normalization:
            return path, dimensions, False

    compatible_video = (
        not needs_normalization
        and size <= TELEGRAM_UPLOAD_LIMIT
        and video.get("codec_name") == "h264"
        and video.get("pix_fmt") == "yuv420p"
        and 0 < (video.get("level") or 0) <= 42
    )
    if (
        compatible_video
        and all(codec == "aac" for codec in audio)
        and path.lower().endswith(".mp4")
        and "mp4" in container.get("format_name", "").split(",")
        and container.get("tags", {}).get("major_brand", "").strip() != "qt"
        and _has_fast_start(path, size)
    ):
        return path, dimensions, True

    output = _convert_video(path, copy_video=compatible_video, copy_audio=not audio or audio[0] == "aac")
    if output != path:
        if compatible_video:
            return output, dimensions, True

        _, converted_video, _ = _probe(output, headers_only=True)
        converted_dimensions, still_needs_normalization = _display_geometry(converted_video)
        if converted_dimensions and not still_needs_normalization:
            return output, converted_dimensions, True
        os.remove(output)

    # Telegram previews can ignore rotation or sample aspect metadata on the original.
    return path, {} if needs_normalization else dimensions, False
