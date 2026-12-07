import asyncio
import json
import subprocess
from contextlib import chdir
from struct import pack
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import EditMessageText, SendVideo

from handlers import media
from services import converter, database, downloader, instagram
from services.http_download import save_response
from services.links import extract_link


class RegressionTests(unittest.IsolatedAsyncioTestCase):
    def test_domain_validation(self):
        self.assertIsNone(extract_link('https://evil.test/instagram.com/reel/a'))
        self.assertIsNone(extract_link('https://instagram.com.evil.test/reel/a'))
        self.assertEqual(extract_link('video https://WWW.Instagram.com/reel/a/.'),
                         ('https://WWW.Instagram.com/reel/a/', 'instagram'))

    def test_missing_user_has_zero_downloads(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch.object(database, 'DB_PATH', str(Path(folder) / 'db.sqlite')):
                self.assertEqual(database.get_user_and_global_stats(123)['user_downloads'], 0)
                database.add_user(123, 'name')
                database.add_user(123)
                database.increment_download(123)
                self.assertEqual(database.get_stats()['total_downloads'], 1)

    async def test_interrupted_http_download_is_removed(self):
        async def chunks(size):
            yield b'partial'
            raise OSError('connection lost')
        response = SimpleNamespace(raise_for_status=lambda: None,
                                   content=SimpleNamespace(iter_chunked=chunks))
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / 'file.mp4')
            with self.assertRaises(OSError):
                await save_response(response, path)
            self.assertFalse(Path(path).exists())

    async def test_upload_failure_cleans_file_and_does_not_count(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'file.mp4'
            path.write_bytes(b'video')
            progress = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
            message = SimpleNamespace(
                text='https://www.instagram.com/reel/test/', caption=None,
                message_id=10,
                from_user=SimpleNamespace(id=123, username='tester'),
                chat=SimpleNamespace(id=123, type='private'),
                bot=SimpleNamespace(send_chat_action=AsyncMock()),
                answer=AsyncMock(return_value=progress),
                answer_video=AsyncMock(side_effect=RuntimeError('upload failed')),
            )
            with patch.object(media, 'add_user'), \
                 patch.object(media, 'check_subscription', AsyncMock(return_value=True)), \
                 patch.object(media, 'download_instagram', AsyncMock(return_value=str(path))), \
                 patch.object(media, 'prepare_video', return_value=(str(path), {"width": 360, "height": 640}, True)), \
                 patch.object(media, 'increment_download') as increment:
                await media.handle_links(message)
                increment.assert_not_called()
                progress.delete.assert_not_awaited()
                self.assertEqual(progress.edit_text.await_count, 2)
                self.assertIn("📤 Telegramga yuborilmoqda", progress.edit_text.await_args_list[0].args[0])
                self.assertIn("Telegramga yuborib", progress.edit_text.await_args.args[0])
                sent = message.answer_video.await_args.kwargs
                self.assertEqual(sent['video'].path, str(path))
                self.assertTrue(sent['supports_streaming'])
                self.assertEqual(sent['parse_mode'], 'HTML')
                self.assertEqual(sent['reply_parameters'].message_id, 10)
                self.assertTrue(sent['reply_parameters'].allow_sending_without_reply)
            self.assertFalse(path.exists())

    async def test_removed_progress_message_still_reports_failure(self):
        missing_message = TelegramBadRequest(
            method=EditMessageText(text='failed'), message='message to edit not found'
        )
        progress = SimpleNamespace(edit_text=AsyncMock(side_effect=missing_message))
        message = SimpleNamespace(answer=AsyncMock())

        await media.report_download_error(message, progress, 'Download failed')

        message.answer.assert_awaited_once_with('Download failed')

    def test_final_file_selected_and_fragments_removed(self):
        folders = []
        class FakeDownloader:
            def __init__(self, options):
                self.folder = Path(options['outtmpl']).parent
                folders.append(self.folder)
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def add_post_processor(self, capture, when):
                self.capture = capture
            def download(self, urls):
                (self.folder / 'partial.mp4.part').write_bytes(b'bad')
                final = self.folder / 'final.mp4'
                final.write_bytes(b'complete')
                self.capture.run({'filepath': str(final)})
        with patch.object(downloader.yt_dlp, 'YoutubeDL', FakeDownloader):
            path = Path(downloader.download_sync('https://instagram.com/reel/test/'))
        try:
            self.assertEqual(path.read_bytes(), b'complete')
            self.assertFalse(folders[0].exists())
        finally:
            path.unlink()


    async def test_upload_uses_portrait_dimensions_and_removes_both_files(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "original.mp4"
            converted = Path(folder) / "original_ios.mp4"
            source.write_bytes(b"original")
            converted.write_bytes(b"converted")

            async def upload(**kwargs):
                progress.delete.assert_not_awaited()
                self.assertTrue(source.exists())
                self.assertEqual(kwargs["video"].path, str(converted))
                self.assertEqual(kwargs["reply_parameters"].message_id, 10)
                self.assertEqual((kwargs["width"], kwargs["height"]), (720, 1280))

            def count_download(user_id):
                self.assertFalse(source.exists())
                self.assertFalse(converted.exists())

            async def prepare_video(path):
                await asyncio.sleep(1.05)
                return (str(converted), {"width": 720, "height": 1280}, True), media.monotonic()

            progress = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
            message = SimpleNamespace(
                text="https://www.instagram.com/reel/test/", caption=None, message_id=10,
                from_user=SimpleNamespace(id=123, username="tester"),
                chat=SimpleNamespace(id=123, type="private"),
                bot=SimpleNamespace(send_chat_action=AsyncMock()),
                answer=AsyncMock(return_value=progress), answer_video=AsyncMock(side_effect=upload),
            )
            with (
                patch.object(media, "add_user"),
                patch.object(media, "check_subscription", AsyncMock(return_value=True)),
                patch.object(media, "download_instagram", AsyncMock(return_value=str(source))),
                patch.object(media, "prepare_with_timing", side_effect=prepare_video) as prepare,
                patch.object(media, "increment_download", side_effect=count_download) as increment,
                patch.object(media, "send_stats_post", AsyncMock()),
            ):
                await media.handle_links(message)
            prepare.assert_awaited_once_with(str(source))
            increment.assert_called_once_with(123)
            progress.delete.assert_awaited_once()
            initial_status = message.answer.await_args.args[0]
            self.assertIn("📥 Fayl manbadan yuklab olinmoqda", initial_status)
            status_updates = [call.args[0] for call in progress.edit_text.await_args_list]
            self.assertEqual(len(status_updates), 2)
            self.assertIn("✅ Yuklab olindi (", status_updates[0])
            self.assertIn("⚙️ Video Telegram uchun tayyorlanmoqda", status_updates[0])
            self.assertIn("⚙️ Video tayyorlandi (", status_updates[1])
            self.assertIn("📤 Telegramga yuborilmoqda", status_updates[1])

    async def test_group_progress_replies_to_link_and_disappears_after_upload(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "video.mp4"
            path.write_bytes(b"video")
            progress = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
            message = SimpleNamespace(
                text="https://www.instagram.com/reel/test/", caption=None, message_id=42,
                from_user=None, sender_chat=None, chat=SimpleNamespace(id=-100123, type="supergroup"),
                bot=SimpleNamespace(send_chat_action=AsyncMock()),
                answer=AsyncMock(return_value=progress),
            )

            async def download(url):
                message.answer.assert_awaited_once()
                self.assertIn("yuklab olinmoqda", message.answer.await_args.args[0])
                self.assertEqual(message.answer.await_args.kwargs["reply_parameters"].message_id, 42)
                return str(path)

            async def upload(**kwargs):
                progress.edit_text.assert_awaited_once()
                self.assertIn("Telegramga yuborilmoqda", progress.edit_text.await_args.args[0])
                self.assertEqual(kwargs["reply_parameters"].message_id, 42)
                progress.delete.assert_not_awaited()

            message.answer_video = AsyncMock(side_effect=upload)
            with (
                patch.object(media, "download_instagram", side_effect=download),
                patch.object(media, "prepare_video", return_value=(str(path), {"width": 360, "height": 640}, True)),
            ):
                await media.handle_links(message)

            message.answer_video.assert_awaited_once()
            message.bot.send_chat_action.assert_not_awaited()
            progress.delete.assert_awaited_once()
            self.assertFalse(path.exists())

    async def test_rate_limited_progress_edit_does_not_abort_delivery(self):
        progress = SimpleNamespace(edit_text=AsyncMock(side_effect=TelegramRetryAfter(
            method=EditMessageText(text="progress"), message="slow down", retry_after=30,
        )))
        await media.update_progress(progress, "uploading")
        progress.edit_text.assert_awaited_once_with("uploading")

    def test_streamable_mp4_keeps_source_bytes_and_uses_display_dimensions(self):
        stream = {
            "codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p", "level": 31,
            "width": 360, "height": 640, "sample_aspect_ratio": "1:1",
        }
        result = SimpleNamespace(stdout=json.dumps({
            "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "tags": {"major_brand": "isom"}},
            "streams": [stream, {"codec_type": "audio", "codec_name": "aac"}],
        }))
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "video.mp4"
            original = bytes.fromhex("00000008") + b"ftyp" + bytes.fromhex("00000008") + b"moov"
            original += bytes.fromhex("0000000d") + b"mdatvideo"
            source.write_bytes(original)
            with patch.object(converter.subprocess, "run", return_value=result) as run:
                prepared = converter.prepare_video(str(source))
            self.assertEqual(prepared, (str(source), {"width": 360, "height": 640}, True))
            self.assertEqual(list(Path(folder).iterdir()), [source])
            self.assertEqual(source.read_bytes(), original)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0][0], "ffprobe")

    def test_fallback_remuxes_compatible_streams_and_encodes_incompatible_video(self):
        stream = {
            "codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p", "level": 31,
            "width": 720, "height": 1280,
        }
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "video.mp4"
            # Media data comes before the MP4 index, so the original needs fast start.
            source.write_bytes(bytes.fromhex("00000008") + b"mdat" + bytes.fromhex("00000008") + b"moov")

            def run_command(args, **kwargs):
                if args[0] == "ffprobe":
                    return SimpleNamespace(stdout=json.dumps({
                        "format": {"format_name": "mp4"},
                        "streams": [stream, {"codec_type": "audio", "codec_name": audio_codec}],
                    }))
                Path(args[-1]).write_bytes(b"prepared video")
                return SimpleNamespace(returncode=0)

            for codec, audio_codec, video_encoder, audio_encoder in (
                ("h264", "aac", "copy", "copy"),
                ("h264", "opus", "copy", "aac"),
                ("hevc", "aac", "libx264", "copy"),
                ("vp9", "opus", "libx264", "aac"),
            ):
                with self.subTest(codec=codec, audio=audio_codec):
                    stream["codec_name"] = codec
                    with patch.object(converter.subprocess, "run", side_effect=run_command) as run:
                        path, dimensions, streaming = converter.prepare_video(str(source))
                    self.assertNotEqual(path, str(source))
                    self.assertEqual(dimensions, {"width": 720, "height": 1280})
                    self.assertTrue(streaming)
                    command = run.call_args_list[1].args[0]
                    self.assertEqual(command[command.index("-c:v") + 1], video_encoder)
                    self.assertEqual(command[command.index("-c:a") + 1], audio_encoder)
                    if video_encoder == "libx264":
                        self.assertEqual(command[command.index("-preset") + 1], "superfast")

    def test_mp4_header_provides_portrait_dimensions_without_ffprobe(self):
        def box(kind, payload):
            return pack(">I4s", len(payload) + 8, kind) + payload

        def media(handler, sample):
            table = box(b"stbl", box(b"stsd", b"\0" * 4 + pack(">I", 1) + sample))
            return box(b"mdia", box(b"hdlr", b"\0" * 8 + handler) + box(b"minf", table))

        track_data = (65536, 0, 0, 0, 65536, 0, 0, 0, 1073741824, 720 << 16, 1280 << 16)
        track = box(b"tkhd", b"\0" * 40 + pack(">9i2I", *track_data))
        picture = box(
            b"avc1", b"\0" * 24 + pack(">2H", 720, 1280) + b"\0" * 50
            + box(b"avcC", bytes([1, 77, 0, 31])),
        )
        esds = box(b"esds", b"\0" * 4 + bytes([3, 6, 0, 2, 0, 4, 1, 64]))
        audio = box(b"mp4a", b"\0" * 28 + esds)
        original = (
            box(b"ftyp", b"isom") + box(b"moov",
                box(b"trak", track + media(b"vide", picture)) + box(b"trak", media(b"soun", audio)))
            + box(b"mdat", b"media")
        )
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "video.mp4"
            source.write_bytes(original)
            with patch.object(converter, "_probe", side_effect=AssertionError("ffprobe should be skipped")):
                prepared = converter.prepare_video(str(source))
            self.assertEqual(prepared, (str(source), {"width": 720, "height": 1280}, True))

    def test_timed_out_probe_recovers_original_display_dimensions_from_headers(self):
        header = SimpleNamespace(stdout=json.dumps({"streams": [{
            "codec_type": "video", "width": 720, "height": 1280,
        }]}))
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "video.mp4"
            source.write_bytes(b"original")
            with patch.object(converter.subprocess, "run", side_effect=[
                subprocess.TimeoutExpired("ffprobe", 3), header,
            ]) as run:
                result = converter.prepare_video(str(source))
            self.assertEqual(result, (str(source), {"width": 720, "height": 1280}, False))
            self.assertEqual(source.read_bytes(), b"original")
            self.assertEqual([call.kwargs["timeout"] for call in run.call_args_list], [3, 2])
            self.assertIn("-nofind_stream_info", run.call_args.args[0])

    def test_portrait_cover_uses_the_same_aspect_ratio_with_a_short_deadline(self):
        jpeg = b"\xff\xd8\xffpreview"
        with patch.object(converter.subprocess, "run", return_value=SimpleNamespace(stdout=jpeg)) as run:
            self.assertEqual(converter.video_cover("portrait.mp4", width=720, height=1280), jpeg)
        self.assertIn("scale=180:320,setsar=1", run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["timeout"], 2)

    def test_rotated_anamorphic_original_requires_a_square_pixel_preview(self):
        original = {
            "codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p", "level": 31,
            "width": 720, "height": 576, "sample_aspect_ratio": "16:15",
            "side_data_list": [{"rotation": -90}],
        }
        corrected = {"width": 576, "height": 768, "sample_aspect_ratio": "1:1"}
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "original.mp4"
            target = Path(folder) / "prepared.mp4"
            source.write_bytes(bytes.fromhex("00000008") + b"moov")
            target.write_bytes(b"normalized")
            mp4 = {"format_name": "mp4"}
            with (
                patch.object(converter, "_probe", side_effect=[
                    (mp4, original, ["aac"]), (mp4, corrected, ["aac"]),
                ]),
                patch.object(converter, "_convert_video", return_value=str(target)) as convert,
            ):
                result = converter.prepare_video(str(source))
            convert.assert_called_once_with(str(source), copy_video=False, copy_audio=True)
            self.assertEqual(result, (str(target), {"width": 576, "height": 768}, True))
            with (
                patch.object(converter, "_probe", return_value=(mp4, original, ["aac"])),
                patch.object(converter, "_convert_video", return_value=str(source)),
            ):
                self.assertEqual(converter.prepare_video(str(source)), (str(source), {}, False))

    def test_transcode_timeout_sends_original_with_dimensions_and_removes_partial(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "video.mp4"
            source.write_bytes(b"original")

            def timeout_encode(args, *, timeout, **kwargs):
                self.assertLessEqual(timeout, 12)
                Path(args[-1]).write_bytes(b"partial output")
                raise subprocess.TimeoutExpired(args[0], timeout)

            video = {"width": 720, "height": 1280, "codec_name": "vp9"}
            with (
                patch.object(converter, "_probe", return_value=({}, video, ["aac"])),
                patch.object(converter.subprocess, "run", side_effect=timeout_encode) as run,
            ):
                result = converter.prepare_video(str(source))
            self.assertEqual(result, (str(source), {"width": 720, "height": 1280}, False))
            run.assert_called_once()
            self.assertEqual(list(source.parent.iterdir()), [source])

    def test_instagram_cache_key_keeps_shortcode_case(self):
        key = media.media_cache_key("https://www.instagram.com/reel/Ab1/?igsh=tracking", "instagram")
        self.assertEqual(key, media.media_cache_key("https://instagram.com/reels/Ab1", "instagram"))
        self.assertNotEqual(key, media.media_cache_key("https://instagram.com/reel/ab1/", "instagram"))

    async def test_repeat_video_uses_telegram_file_id_and_replies_to_new_message(self):
        message = SimpleNamespace(
            text="https://www.instagram.com/reel/Ab1/", caption=None, message_id=45,
            from_user=SimpleNamespace(id=123, username="tester"),
            chat=SimpleNamespace(id=-123, type="supergroup"), bot=SimpleNamespace(id=456),
            answer=AsyncMock(), answer_video=AsyncMock(),
        )
        with (
            patch.object(media, "add_user"),
            patch.object(media, "get_cached_media", return_value=("file123", "video", True)) as lookup,
            patch.object(media, "download_instagram", AsyncMock()) as download,
            patch.object(media, "increment_download") as increment,
        ):
            await media.handle_links(message)
            await media.handle_links(message)
        self.assertEqual(lookup.call_args.args[:2], (456, -123))
        self.assertEqual(message.answer_video.await_count, 2)
        sent = message.answer_video.await_args.kwargs
        self.assertEqual(sent["video"], "file123")
        self.assertTrue(sent["supports_streaming"])
        self.assertEqual(sent["reply_parameters"].message_id, 45)
        self.assertEqual(increment.call_count, 2)
        download.assert_not_awaited()
        message.answer.assert_not_awaited()

    async def test_expired_telegram_file_id_reuploads_and_replaces_cache(self):
        expired = TelegramBadRequest(
            method=SendVideo(chat_id=-123, video="oldid"), message="FILE_REFERENCE_EXPIRED",
        )
        progress = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
        message = SimpleNamespace(
            text="https://www.instagram.com/reel/Ab1/", caption=None, message_id=45,
            from_user=SimpleNamespace(id=123, username="tester"),
            chat=SimpleNamespace(id=-123, type="supergroup"), bot=SimpleNamespace(id=456),
            answer=AsyncMock(return_value=progress),
            answer_video=AsyncMock(side_effect=[expired, SimpleNamespace(video=SimpleNamespace(file_id="newid"))]),
        )
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "clip.mp4"
            path.write_bytes(b"video")
            with (
                patch.object(media, "add_user"),
                patch.object(media, "get_cached_media", return_value=("oldid", "video", True)),
                patch.object(media, "save_cached_media") as save,
                patch.object(media, "download_instagram", AsyncMock(return_value=str(path))) as download,
                patch.object(media, "prepare_video", return_value=(str(path), {"width": 360, "height": 640}, True)),
                patch.object(media, "video_cover", return_value=b"preview"),
                patch.object(media, "increment_download") as increment,
            ):
                await media.handle_links(message)
            self.assertFalse(path.exists())
        download.assert_awaited_once()
        self.assertEqual(message.answer_video.await_count, 2)
        self.assertEqual(message.answer_video.await_args.kwargs["height"], 640)
        self.assertEqual(message.answer_video.await_args.kwargs["cover"].data, b"preview")
        self.assertEqual(save.call_args.args[-3:], ("newid", "video", True))
        increment.assert_called_once_with(123)

    async def test_unsafe_preview_sends_original_file_and_bypasses_legacy_cache(self):
        message = SimpleNamespace(
            text="https://www.instagram.com/reel/Ab1/", caption=None, message_id=45,
            from_user=SimpleNamespace(id=123, username="tester"),
            chat=SimpleNamespace(id=-123, type="supergroup"), bot=SimpleNamespace(id=456),
            answer=AsyncMock(return_value=SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())),
            answer_document=AsyncMock(), answer_video=AsyncMock(),
        )
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "clip.mp4"
            source.write_bytes(b"original")
            with (
                patch.object(media, "add_user"),
                patch.object(media, "get_cached_media", return_value=("legacy", "video", False)),
                patch.object(media, "save_cached_media") as save,
                patch.object(media, "download_instagram", AsyncMock(return_value=str(source))),
                patch.object(media, "prepare_video", return_value=(str(source), {}, False)),
                patch.object(media, "increment_download") as count,
            ):
                await media.handle_links(message)
            self.assertFalse(source.exists())
        message.answer_video.assert_not_awaited()
        sent = message.answer_document.await_args.kwargs
        self.assertEqual(sent["document"].path, str(source))
        self.assertEqual(sent["reply_parameters"].message_id, 45)
        self.assertTrue(sent["disable_content_type_detection"])
        count.assert_called_once_with(123)
        save.assert_not_called()

    async def test_cancelled_extraction_removes_late_download(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "late.mp4"
            started = asyncio.Event()
            finish = asyncio.Event()

            async def fake_thread(*args, **kwargs):
                started.set()
                await finish.wait()
                path.write_bytes(b"late video")
                return str(path)

            with patch.object(downloader.asyncio, "to_thread", side_effect=fake_thread):
                task = asyncio.create_task(downloader.download_media("https://www.instagram.com/reel/test/"))
                await started.wait()
                task.cancel()
                await asyncio.sleep(0)
                finish.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertFalse(path.exists())


class InstagramTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def response(*, body=b"", content_type="application/octet-stream", data=None):
        async def chunks(size):
            yield body

        context = MagicMock()
        context.__aenter__.return_value = SimpleNamespace(
            content_type=content_type,
            raise_for_status=lambda: None,
            json=AsyncMock(return_value=data),
            content=SimpleNamespace(iter_chunked=chunks),
        )
        return context

    async def test_skips_cover_and_rejects_html_disguised_as_video(self):
        cover = "https://scontent.cdninstagram.com/cover.jpg"
        stale = "https://scontent.cdninstagram.com/expired.mp4"
        usable = "https://scontent.cdninstagram.com/extensionless"
        data = {"medias": [{"type": "image", "url": cover},
                           {"type": "video", "url": stale}, {"type": "video", "url": usable}]}
        valid_video = b"\x00\x00\x00\x18ftypisom" + b"data"
        session = SimpleNamespace(get=MagicMock(side_effect=[
            self.response(body=b"<html>ignored</html>"),
            self.response(body=valid_video),
        ]))
        with tempfile.TemporaryDirectory() as folder, chdir(folder):
            path = Path(await instagram._download_provider_media(session, data, reel=True))
            self.assertEqual(path.suffix, ".mp4")
            self.assertEqual(path.read_bytes(), valid_video)
            self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertEqual([call.args[0] for call in session.get.call_args_list], [stale, usable])

    async def test_looter_tries_shortcode_when_first_response_has_only_a_cover(self):
        cover = "https://scontent.cdninstagram.com/cover.jpg"
        video = "https://scontent.cdninstagram.com/download"
        session = MagicMock()
        session.__aenter__.return_value = session
        session.get.side_effect = [
            self.response(data={"thumbnail_url": cover}),
            self.response(data={"video_url": video}),
            self.response(body=b"\x00\x00\x00\x18ftypisom" + b"data"),
        ]
        with tempfile.TemporaryDirectory() as folder, chdir(folder), \
             patch.object(instagram.aiohttp, "ClientSession", return_value=session):
            path = Path(await instagram._download_instagram_looter("https://www.instagram.com/reel/Test-1/"))
            self.assertEqual(path.suffix, ".mp4")
        self.assertEqual(session.get.call_args_list[1].kwargs["params"], {"shortcode": "Test-1"})
        self.assertEqual(session.get.call_args_list[2].args[0], video)

    async def test_direct_timeout_uses_yoinku_for_the_canonical_reel(self):
        canonical = "https://www.instagram.com/reel/Test-1/"
        with tempfile.TemporaryDirectory() as folder, chdir(folder):
            path = Path("video.mp4")
            path.write_bytes(b"\x00\x00\x00\x18ftypisom")
            with (
                patch.dict("os.environ", {"YOINKU_API_KEY": "configured"}),
                patch.object(instagram, "RAPIDAPI_KEY", None),
                patch.object(instagram, "RAPIDAPI_FALLBACK_KEY", None),
                patch.object(instagram, "_download_reel_with_deadline", AsyncMock(side_effect=TimeoutError)) as direct,
                patch.object(instagram, "_yoinku", AsyncMock(return_value=str(path))) as yoinku,
            ):
                self.assertEqual(await instagram.download_instagram(canonical + "?igsh=tracking"), str(path))
            direct.assert_awaited_once_with(canonical)
            yoinku.assert_awaited_once_with(
                canonical, "configured", prefix="instagram", max_height=1920, preferred_height=1280,
            )

    async def test_host_provider_failures_fall_back_to_clean_reel_link(self):
        canonical = "https://www.instagram.com/reel/Test-1/"
        with (
            patch.object(instagram, "RAPIDAPI_KEY", "configured"),
            patch.object(instagram, "RAPIDAPI_FALLBACK_KEY", "configured"),
            patch.object(instagram, "_download_instagram_rapidapi", AsyncMock(side_effect=TimeoutError)) as primary,
            patch.object(instagram, "_download_instagram_looter", AsyncMock(side_effect=ValueError)) as looter,
            patch.object(instagram, "download_media", AsyncMock(return_value="file.mp4")) as direct,
        ):
            output = await instagram.download_instagram("https://www.instagram.com/reels/Test-1/?igsh=tracking")
        self.assertEqual(output, "file.mp4")
        for provider in (primary, looter, direct):
            provider.assert_awaited_once_with(canonical)


if __name__ == '__main__':
    unittest.main()
