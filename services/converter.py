import json
import logging
import os
import subprocess
from fractions import Fraction


TELEGRAM_UPLOAD_LIMIT = 50 * 1024 * 1024


def _probe(path):
    try:
        output = subprocess.run(
            [
                "ffprobe", "-v", "error", "-show_entries",
                "stream=codec_type,codec_name,pix_fmt,level,width,height,sample_aspect_ratio:"
                "stream_side_data=rotation:stream_tags=rotate:stream_disposition=attached_pic:"
                "format=format_name:format_tags=major_brand",
                "-of", "json", path,
            ],
            capture_output=True, text=True, timeout=8, check=True,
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
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
        logging.warning("Could not inspect the video for Telegram.")
        return {}, {}, []


def _display_dimensions(stream):
    try:
        width, height = int(stream["width"]), int(stream["height"])
        aspect = stream.get("sample_aspect_ratio", "1:1")
        if aspect not in ("N/A", "0:1"):
            width = round(width * Fraction(aspect.replace(":", "/")))
        rotation = next(
            (item["rotation"] for item in stream.get("side_data_list", []) if "rotation" in item),
            stream.get("tags", {}).get("rotate", 0),
        )
        if abs(int(rotation)) % 180 == 90:
            width, height = height, width
        if width > 0 and height > 0:
            return {"width": width, "height": height}
    except (ValueError, KeyError, TypeError, ZeroDivisionError):
        logging.warning("Could not determine Telegram video dimensions.")
    return {}


def _has_fast_start(path, file_size):
    # Telegram can stream the original MP4 when its index precedes the media data.
    with open(path, "rb") as video:
        while (offset := video.tell()) + 8 <= file_size:
            header = video.read(8)
            atom, size = header[4:], int.from_bytes(header[:4], "big")
            if size == 1:
                size = int.from_bytes(video.read(8), "big")
            if size < video.tell() - offset or offset + size > file_size:
                return False
            if atom == b"moov":
                return True
            if atom == b"mdat":
                return False
            video.seek(offset + size)
    return False


def _convert_video(path, copy_video, copy_audio):
    output_path = os.path.splitext(path)[0] + "_ios.mp4"
    audio_options = ["-c:a", "copy"] if copy_audio else ["-c:a", "aac", "-b:a", "128k"]
    encoding = [
        "-vf", "scale='trunc(min(720,iw)/2)*2':-2",
        "-c:v", "libx264", "-profile:v", "main", "-level", "3.1",
        "-crf", "24", "-pix_fmt", "yuv420p", "-threads", "1",
    ]
    modes = []
    if copy_video:
        modes.append(("-c:v", "copy"))
    modes.extend((*encoding, "-preset", preset) for preset in ("superfast", "veryfast"))

    for options in modes:
        cmd = [
            "ffmpeg", "-nostdin", "-y", "-i", path, "-map", "0:V:0", "-map", "0:a:0?",
            *options, *audio_options, "-movflags", "+faststart", output_path,
        ]
        try:
            result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
            if result.returncode == 0 and os.path.exists(output_path):
                size = os.path.getsize(output_path)
                if size > 0 and (size <= TELEGRAM_UPLOAD_LIMIT or options[-1] == "veryfast"):
                    return output_path
            # A smaller preset can help an oversized result, but won't fix a timed-out encode.
            if options[-1] == "superfast" and result.returncode:
                break
        except (OSError, subprocess.SubprocessError) as error:
            logging.warning("iOS konvertatsiyada xatolik: %s", error)
            if options[-1] == "superfast":
                break

    if os.path.exists(output_path):
        os.remove(output_path)
    return path


def prepare_video(path: str) -> tuple[str, dict[str, int], bool]:
    """Choose a file to upload, its display dimensions, and whether it supports streaming."""
    if not path or not os.path.exists(path):
        return path, {}, False

    container, video, audio = _probe(path)
    dimensions = _display_dimensions(video)
    size = os.path.getsize(path)
    compatible_video = (
        size <= TELEGRAM_UPLOAD_LIMIT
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
    if output == path:
        return path, dimensions, False
    _, converted_video, _ = _probe(output)
    return output, _display_dimensions(converted_video), True
