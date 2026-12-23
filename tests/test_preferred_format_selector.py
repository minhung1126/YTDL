import json
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from zipfile import ZipFile

from YTDL import PreferredFormatSelector, Video
import self_update


def video(format_id, codec, height, fps=60, dynamic_range="SDR", protocol="https"):
    return {
        "format_id": format_id,
        "vcodec": codec,
        "acodec": "none",
        "width": height * 16 // 9,
        "height": height,
        "fps": fps,
        "dynamic_range": dynamic_range,
        "protocol": protocol,
    }


def audio(format_id, codec, ext, abr=128, protocol="https"):
    return {
        "format_id": format_id,
        "vcodec": "none",
        "acodec": codec,
        "ext": ext,
        "audio_channels": 2,
        "asr": 48000,
        "abr": abr,
        "protocol": protocol,
    }


class PreferredFormatSelectorTests(unittest.TestCase):
    def setUp(self):
        self.opus = audio("251", "opus", "webm")
        self.m4a = audio("140", "mp4a.40.2", "m4a")

    def test_resolution_beats_codec_family(self):
        formats = [
            video("303", "vp9", 1080),
            video("299", "avc1.64002a", 2160),
            video("400", "av01.0.12M.08", 1440),
            self.opus,
            self.m4a,
        ]

        self.assertEqual(PreferredFormatSelector.select(formats), "299+140")

    def test_fps_beats_codec_family_within_the_same_resolution(self):
        formats = [
            video("303", "vp9", 2160, fps=30),
            video("401", "av01.0.13M.08", 2160, fps=60),
            self.opus,
        ]

        self.assertEqual(PreferredFormatSelector.select(formats), "401+251")

    def test_hdr_beats_codec_family_within_same_resolution_and_fps(self):
        formats = [
            video("303", "vp9", 2160, dynamic_range="SDR"),
            video("299", "avc1.64002a", 2160, dynamic_range="HDR10"),
            self.opus,
            self.m4a,
        ]

        self.assertEqual(PreferredFormatSelector.select(formats), "299+140")

    def test_codec_family_order_applies_after_visual_properties_tie(self):
        formats = [
            video("315", "vp9", 2160),
            video("299", "avc1.64002a", 2160),
            video("401", "av01.0.13M.08", 2160),
            self.opus,
            self.m4a,
        ]

        self.assertEqual(PreferredFormatSelector.select(formats), "315+251")

    def test_https_beats_m3u8_for_matching_vp9_formats(self):
        # These values mirror the user's 4K60 YouTube listing: 628 is HLS
        # VP09, whereas 315 is direct HTTPS VP9.
        formats = [
            video("628", "vp09.00.51.08", 2160, protocol="m3u8"),
            video("315", "vp9", 2160, protocol="https"),
            video("401", "av01.0.13M.08", 2160),
            self.opus,
        ]

        self.assertEqual(PreferredFormatSelector.select(formats), "315+251")

    def test_non_drc_audio_beats_a_higher_bitrate_drc_track(self):
        formats = [
            video("315", "vp9", 2160),
            audio("251-drc", "opus", "webm", abr=128),
            audio("251", "opus", "webm", abr=127),
        ]

        self.assertEqual(PreferredFormatSelector.select(formats), "315+251")

    def test_codec_policy_is_consistent_across_common_resolutions(self):
        for height in (144, 360, 720, 1080, 1440, 2160):
            with self.subTest(height=height):
                formats = [
                    video(f"vp9-{height}", "vp9", height),
                    video(f"avc-{height}", "avc1.64002a", height),
                    video(f"av1-{height}", "av01.0.13M.08", height),
                    self.opus,
                    self.m4a,
                ]
                self.assertEqual(
                    PreferredFormatSelector.select(formats),
                    f"vp9-{height}+251",
                )

    def test_requires_the_family_audio_pairing(self):
        formats = [
            video("315", "vp9", 2160),
            video("299", "avc1.64002a", 2160),
            self.m4a,
        ]

        self.assertEqual(PreferredFormatSelector.select(formats), "299+140")

    def test_returns_none_without_a_supported_matched_pair(self):
        formats = [
            video("299", "avc1.64002a", 2160),
            audio("251", "opus", "webm"),
        ]

        self.assertIsNone(PreferredFormatSelector.select(formats))

    def test_video_download_arguments_use_the_selected_format_ids(self):
        metadata = {
            "webpage_url": "https://www.youtube.com/watch?v=test-video",
            "title": "Test video",
            "formats": [
                video("315", "vp9", 2160),
                video("299", "avc1.64002a", 2160),
                self.opus,
                self.m4a,
            ],
        }
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", encoding="utf-8", delete=False) as handle:
            json.dump(metadata, handle)
            meta_path = handle.name
        try:
            args = Video(meta_path).get_download_args()
        finally:
            os.remove(meta_path)

        format_index = args.index("-f")
        self.assertEqual(args[format_index + 1], "315+251")
        self.assertNotIn("-S", args)

    def test_live_selector_prefers_from_start_formats_over_higher_res_live_edge(self):
        formats = [
            {**video("315", "vp9", 2160), "is_from_start": False},
            {**self.opus, "is_from_start": False},
            {**video("299", "avc1.64002a", 1080), "is_from_start": True},
            {**self.m4a, "is_from_start": True},
        ]

        self.assertEqual(
            PreferredFormatSelector.select(formats, prefer_from_start=True),
            "299+140",
        )
        self.assertEqual(
            PreferredFormatSelector.select(formats, prefer_from_start=False),
            "315+251",
        )

    def test_live_selector_never_mixes_from_start_video_with_live_edge_audio(self):
        formats = [
            {**video("315", "vp9", 1080), "is_from_start": True},
            {**self.opus, "is_from_start": False},
            {**self.m4a, "is_from_start": True},
        ]

        self.assertIsNone(PreferredFormatSelector.select(formats, prefer_from_start=True))

    def test_live_video_download_arguments_enable_from_start_and_safe_fallbacks(self):
        def build_args(metadata):
            with tempfile.NamedTemporaryFile(mode="w", suffix=".json", encoding="utf-8", delete=False) as handle:
                json.dump(metadata, handle)
                meta_path = handle.name
            try:
                return Video(meta_path).get_download_args()
            finally:
                os.remove(meta_path)

        live_with_pair = build_args({
            "id": "live1",
            "webpage_url": "https://www.youtube.com/watch?v=live1",
            "title": "Live with pair",
            "live_status": "is_live",
            "formats": [
                {**video("299", "avc1.64002a", 1080), "is_from_start": True},
                {**self.m4a, "is_from_start": True},
                {**video("315", "vp9", 2160), "is_from_start": False},
                {**self.opus, "is_from_start": False},
            ],
        })
        self.assertEqual(live_with_pair[live_with_pair.index("-f") + 1], "299+140/bv*+ba/b")
        self.assertIn("-S", live_with_pair)
        self.assertIn("--live-from-start", live_with_pair)
        self.assertIn("--hls-use-mpegts", live_with_pair)
        self.assertEqual(live_with_pair[live_with_pair.index("--fragment-retries") + 1], "10")
        self.assertEqual(live_with_pair[live_with_pair.index("--remux-video") + 1], "mkv")
        self.assertEqual(live_with_pair[live_with_pair.index("--concurrent-fragments") + 1], "4")
        self.assertNotIn("--embed-subs", live_with_pair)
        self.assertNotIn("--no-part", live_with_pair)

        live_hls_only = build_args({
            "id": "live2",
            "webpage_url": "https://www.youtube.com/watch?v=live2",
            "title": "Live HLS only",
            "is_live": True,
            "formats": [
                {
                    "format_id": "96",
                    "vcodec": "avc1.640028",
                    "acodec": "mp4a.40.2",
                    "height": 1080,
                    "protocol": "m3u8",
                    "is_from_start": True,
                }
            ],
        })
        self.assertEqual(live_hls_only[live_hls_only.index("-f") + 1], "bv*+ba/b")
        self.assertIn("--live-from-start", live_hls_only)
        self.assertIn("--hls-use-mpegts", live_hls_only)
        self.assertNotIn("--embed-subs", live_hls_only)

        was_live_vod = build_args({
            "id": "vod1",
            "webpage_url": "https://www.youtube.com/watch?v=vod1",
            "title": "Ended live VOD",
            "live_status": "was_live",
            "formats": [
                video("315", "vp9", 2160),
                self.opus,
            ],
        })
        self.assertEqual(was_live_vod[was_live_vod.index("-f") + 1], "315+251")
        self.assertNotIn("-S", was_live_vod)
        self.assertNotIn("--live-from-start", was_live_vod)
        self.assertNotIn("--hls-use-mpegts", was_live_vod)
        self.assertNotIn("--remux-video", was_live_vod)
        self.assertIn("--embed-subs", was_live_vod)
        self.assertEqual(was_live_vod[was_live_vod.index("--concurrent-fragments") + 1], "8")


class UpdaterReliabilityTests(unittest.TestCase):
    def setUp(self):
        # The optional override keeps sandbox test artifacts outside the repo.
        temporary = tempfile.TemporaryDirectory(dir=os.environ.get("YTDL_TEST_TMPDIR"))
        self.addCleanup(temporary.cleanup)
        self.app_dir = Path(temporary.name)
        self_update._CANCEL_EVENT.clear()
        self.addCleanup(self_update._CANCEL_EVENT.clear)
        self.report = self.patch("report_error_updater", return_value="test-error")
        self.patch("print", create=True)
        self.patch("_portable_target_dir", return_value=str(self.app_dir))
        self.patch("_ffmpeg_build_date", side_effect=self.build_date)
        self.lock_type = self_update._UpdateLock
        self.lock_factory = self.patch("_UpdateLock", side_effect=self.make_lock)
        self.locks = []
        self.lock_events = []
        for operation in ("get", "post"):
            guard = mock.patch.object(
                self_update.requests, operation,
                side_effect=AssertionError("Updater tests must not access the network."),
            )
            guard.start()
            self.addCleanup(guard.stop)

    def patch(self, name, **kwargs):
        patcher = mock.patch.object(self_update, name, **kwargs)
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def make_lock(self, directory, scope="queue"):
        lock = mock.Mock()
        lock.acquire.side_effect = lambda: self.lock_events.append(("acquire", scope))
        lock.release.side_effect = lambda: self.lock_events.append(("release", scope))
        self.locks.append((directory, scope, lock))
        return lock

    @staticmethod
    def zip_bytes(entries):
        content = io.BytesIO()
        with ZipFile(content, "w") as archive:
            for name, data in entries:
                archive.writestr(name, data)
        return content.getvalue()

    @staticmethod
    def build_date(path):
        content = Path(path).read_bytes()
        if content.startswith(b"invalid"):
            return None
        return 20260712 if content.startswith(b"new") else 20260701

    def create_ffmpeg(self):
        originals = {
            "yt-dlp-ffmpeg.exe": b"old ffmpeg",
            "yt-dlp-ffprobe.exe": b"old ffprobe",
        }
        for name, content in originals.items():
            (self.app_dir / name).write_bytes(content)
        return originals

    def ffmpeg_update(self, entries=None):
        if entries is None:
            entries = [
                ("build/bin/ffmpeg.exe", b"new ffmpeg"),
                ("build/bin/ffprobe.exe", b"new ffprobe"),
            ]
        self.patch("_http_get_with_retry", return_value=SimpleNamespace(content=self.zip_bytes(entries)))
        return self_update.update_ffmpeg(SimpleNamespace(), "", "20260712")

    def assert_files(self, expected):
        for name, content in expected.items():
            self.assertEqual((self.app_dir / name).read_bytes(), content)

    def assert_no_update_directories(self):
        self.assertFalse(list(self.app_dir.glob(".ytdl-*")))

    def test_incomplete_ffmpeg_archive_preserves_originals(self):
        originals = self.create_ffmpeg()
        self.assertFalse(self.ffmpeg_update([("build/bin/ffmpeg.exe", b"new ffmpeg")]))
        self.assert_files(originals)
        self.assert_no_update_directories()

    def test_invalid_staged_ffmpeg_preserves_originals(self):
        originals = self.create_ffmpeg()
        self.assertFalse(self.ffmpeg_update([
            ("build/bin/ffmpeg.exe", b"invalid ffmpeg"),
            ("build/bin/ffprobe.exe", b"new ffprobe"),
        ]))
        self.assert_files(originals)
        self.assert_no_update_directories()

    def test_duplicate_ffmpeg_archive_preserves_originals(self):
        originals = self.create_ffmpeg()
        self.assertFalse(self.ffmpeg_update([
            ("build/bin/ffmpeg.exe", b"new ffmpeg"),
            ("build/bin/ffprobe.exe", b"new ffprobe"),
            ("other/bin/ffmpeg.exe", b"new duplicate"),
        ]))
        self.assert_files(originals)
        self.assert_no_update_directories()

    def test_second_ffmpeg_replacement_failure_restores_both_originals(self):
        originals = self.create_ffmpeg()
        replace = os.replace

        def fail_second(source, target):
            if ".ytdl-ffmpeg-update-" in str(source) and Path(target).name == "yt-dlp-ffprobe.exe":
                raise PermissionError("simulated FFprobe lock")
            replace(source, target)

        with mock.patch.object(self_update.os, "replace", side_effect=fail_second):
            self.assertFalse(self.ffmpeg_update())
        self.assert_files(originals)
        self.assert_no_update_directories()

    def test_ffmpeg_rollback_removes_a_newly_introduced_target(self):
        originals = self.create_ffmpeg()
        (self.app_dir / "yt-dlp-ffmpeg.exe").unlink()
        replace = os.replace

        def fail_second(source, target):
            if ".ytdl-ffmpeg-update-" in str(source) and Path(target).name == "yt-dlp-ffprobe.exe":
                raise PermissionError("simulated FFprobe lock")
            replace(source, target)

        with mock.patch.object(self_update.os, "replace", side_effect=fail_second):
            self.assertFalse(self.ffmpeg_update())
        self.assertFalse((self.app_dir / "yt-dlp-ffmpeg.exe").exists())
        self.assert_files({"yt-dlp-ffprobe.exe": originals["yt-dlp-ffprobe.exe"]})
        self.assert_no_update_directories()

    def test_failed_ffmpeg_rollback_retains_original_backups(self):
        originals = self.create_ffmpeg()
        replace = os.replace

        def fail_commit_and_restore(source, target):
            if ((".ytdl-ffmpeg-update-" in str(source) and Path(target).name == "yt-dlp-ffprobe.exe")
                    or Path(source).name.startswith(".restore-")):
                raise PermissionError("simulated replacement lock")
            replace(source, target)

        with mock.patch.object(self_update.os, "replace", side_effect=fail_commit_and_restore):
            self.assertFalse(self.ffmpeg_update())
        backups = list(self.app_dir.glob(".ytdl-ffmpeg-backup-*"))
        self.assertEqual(len(backups), 1)
        for name, content in originals.items():
            self.assertEqual((backups[0] / name).read_bytes(), content)
        self.assertIn(str(backups[0]), self.report.call_args.args[0])
        self.assertFalse(list(self.app_dir.glob(".ytdl-ffmpeg-update-*")))

    def prepare_program_release(self, updated_source=b"marker = 'new release'\n", tag='v2026.10.12.01'):
        if b'__version__' not in updated_source:
            updated_source = f"__version__ = '{tag}'\n".encode() + updated_source
        originals = {"YTDL.py": b"marker = 'old release'\n", "YTDL_mul.py": b"marker = 'old GUI'\n"}
        for name, content in originals.items():
            (self.app_dir / name).write_bytes(content)
        self.patch("_http_get_with_retry", side_effect=[
            SimpleNamespace(json=lambda: {"zipball_url": "https://example.invalid/release.zip", 'tag_name': tag}),
            SimpleNamespace(content=self.zip_bytes([
                ("release/YTDL.py", updated_source),
                ("release/YTDL_mul.py", b"marker = 'new GUI'\n"),
            ])),
        ])
        return originals

    def test_program_initialization_runtime_error_rolls_back_even_with_cached_module(self):
        previous_module = sys.modules["YTDL"]
        originals = self.prepare_program_release(b"raise RuntimeError('simulated initialization failure')\n")
        self.assertFalse(self_update.program_files_update("", str(self.app_dir)))
        self.assert_files(originals)
        self.assertIs(sys.modules["YTDL"], previous_module)
        self.assert_no_update_directories()
        self.assertEqual([scope for _, scope, _ in self.locks], ["queue"])
        self.locks[0][2].release.assert_called_once()

    def test_selected_release_tag_controls_metadata_and_program_version(self):
        tag = 'v2026.10.12.01'
        self.prepare_program_release(f"__version__ = '{tag}'\nmarker = 'new release'\n".encode(), tag)
        self.patch('remove_legacy_pot_provider_files')
        self.patch('ensure_portable_deno', return_value='deno.exe')
        self.patch('update_ffmpeg', return_value=True)
        with mock.patch.dict(os.environ, {'YTDL_UPDATE_TAG': tag}), mock.patch.dict(sys.modules):
            self.assertTrue(self_update.program_files_update('', str(self.app_dir)))
        self.assertTrue(self_update._http_get_with_retry.call_args_list[0].args[0].endswith('/releases/tags/' + tag))

    def test_mismatched_downloaded_program_is_rejected_before_replacement(self):
        tag = 'v2026.10.12.01'
        originals = self.prepare_program_release(b"__version__ = 'v2026.10.12.02'\n", tag)
        with mock.patch.dict(os.environ, {'YTDL_UPDATE_TAG': tag}):
            self.assertFalse(self_update.program_files_update('', str(self.app_dir)))
        self.assert_files(originals)
        self.assertEqual(self.lock_events, [])
        self.assert_no_update_directories()

    def test_successful_program_update_removes_production_updater_after_unlocking(self):
        self.prepare_program_release()
        updater = self.app_dir / "self_update.py"
        updater.write_text("temporary updater\n", encoding="utf-8")
        self.patch("remove_legacy_pot_provider_files")
        self.patch("ensure_portable_deno", return_value="deno.exe")
        self.patch("update_ffmpeg", return_value=True)
        cleanup = self_update._cleanup_production_updater

        def cleanup_after_unlocking(directory):
            self.assertEqual(self.lock_events, [
                ("acquire", "queue"), ("acquire", "maintenance"),
                ("release", "maintenance"), ("release", "queue"),
            ])
            cleanup(directory)

        self.patch("_cleanup_production_updater", side_effect=cleanup_after_unlocking)
        with mock.patch.dict(sys.modules):
            self.assertTrue(self_update.program_files_update("", str(self.app_dir)))
        self.assertFalse(updater.exists())

    def test_development_updater_cleanup_preserves_tracked_script(self):
        updater = self.app_dir / "self_update.py"
        updater.write_text("development updater\n", encoding="utf-8")
        (self.app_dir / ".gitignore").write_text("", encoding="utf-8")
        self_update._cleanup_production_updater(str(self.app_dir))
        self.assertEqual(updater.read_text(encoding="utf-8"), "development updater\n")

    def test_failed_program_update_retains_production_updater(self):
        self.prepare_program_release(b"raise RuntimeError('initialization failed')\n")
        updater = self.app_dir / "self_update.py"
        updater.write_text("temporary updater\n", encoding="utf-8")
        self.assertFalse(self_update.program_files_update("", str(self.app_dir)))
        self.assertTrue(updater.is_file())

    def test_updater_cleanup_permission_failure_remains_noncritical(self):
        updater = self.app_dir / "self_update.py"
        updater.write_text("temporary updater\n", encoding="utf-8")
        with mock.patch.object(self_update.os, "remove", side_effect=PermissionError("locked updater")):
            self_update._cleanup_production_updater(str(self.app_dir))
        self.assertTrue(updater.is_file())
        self.report.assert_not_called()

    def test_component_only_success_removes_production_updater(self):
        self.patch("_start_cancellation_listener")
        module = SimpleNamespace(Config=SimpleNamespace(_APP_DIR=str(self.app_dir)))
        for flag, operation, result in (
                ("--ensure-ffmpeg", "update_ffmpeg", True),
                ("--ensure-deno", "ensure_portable_deno", "deno.exe")):
            with self.subTest(flag=flag):
                updater = self.app_dir / "self_update.py"
                updater.write_text("temporary updater\n", encoding="utf-8")
                with mock.patch.dict(sys.modules, {"YTDL": module}), \
                        mock.patch.object(sys, "argv", [str(updater), flag, ""]), \
                        mock.patch.object(self_update, operation, return_value=result):
                    with self.assertRaises(SystemExit) as exited:
                        self_update.main()
                self.assertEqual(exited.exception.code, 0)
                self.assertFalse(updater.exists())

    def test_component_only_failure_retains_production_updater(self):
        self.patch("_start_cancellation_listener")
        module = SimpleNamespace(Config=SimpleNamespace(_APP_DIR=str(self.app_dir)))
        for flag, operation, result in (
                ("--ensure-ffmpeg", "update_ffmpeg", False),
                ("--ensure-deno", "ensure_portable_deno", None)):
            with self.subTest(flag=flag):
                updater = self.app_dir / "self_update.py"
                updater.write_text("temporary updater\n", encoding="utf-8")
                with mock.patch.dict(sys.modules, {"YTDL": module}), \
                        mock.patch.object(sys, "argv", [str(updater), flag, ""]), \
                        mock.patch.object(self_update, operation, return_value=result):
                    with self.assertRaises(SystemExit) as exited:
                        self_update.main()
                self.assertEqual(exited.exception.code, 1)
                self.assertTrue(updater.is_file())

    def test_streaming_download_observes_cancel_and_closes_response(self):
        response = mock.Mock()

        def chunks(chunk_size):
            yield b'first chunk'
            self_update._CANCEL_EVENT.set()
            yield b'second chunk'

        response.iter_content.side_effect = chunks
        with mock.patch.object(self_update.requests, 'get', return_value=response):
            with self.assertRaises(InterruptedError):
                self_update._http_get_with_retry('https://example.invalid/download', timeout=1)
        response.close.assert_called_once()

    def test_streaming_response_supports_json_and_finite_cooperative_reads(self):
        response = mock.Mock()
        response.iter_content.return_value = [b'{"tag_name":', b'"test"}']
        with mock.patch.dict(os.environ, {'YTDL_COOPERATIVE_CANCEL': '1'}), \
                mock.patch.object(self_update.requests, 'get', return_value=response) as get:
            downloaded = self_update._http_get_with_retry('https://example.invalid/download', timeout=(10, 300))
        self.assertEqual(downloaded.json(), {'tag_name': 'test'})
        self.assertTrue(get.call_args.kwargs['stream'])
        self.assertEqual(get.call_args.kwargs['timeout'], (10, 10))
        response.close.assert_called_once()

    def test_failed_program_rollback_keeps_recovery_backups(self):
        originals = self.prepare_program_release(b"raise RuntimeError('simulated initialization failure')\n")
        replace = os.replace

        def fail_restore(source, target):
            if Path(source).name.startswith(".restore-"):
                raise PermissionError("simulated rollback lock")
            replace(source, target)

        with mock.patch.object(self_update.os, "replace", side_effect=fail_restore):
            self.assertFalse(self_update.program_files_update("", str(self.app_dir)))
        backups = list(self.app_dir.glob(".ytdl-program-backup-*"))
        self.assertEqual(len(backups), 1)
        for name, content in originals.items():
            self.assertEqual((backups[0] / name).read_bytes(), content)
        self.assertIn(str(backups[0]), self.report.call_args.args[0])
        self.locks[0][2].release.assert_called_once()

    def test_program_install_loads_new_source_and_locks_tools_before_repair(self):
        previous_module = sys.modules["YTDL"]
        self.prepare_program_release()
        self.patch("remove_legacy_pot_provider_files")
        self.patch("ensure_portable_deno", return_value="deno.exe")
        ffmpeg = self.patch("update_ffmpeg", return_value=True)

        def repair(module, endpoint):
            self.assertEqual(self.lock_events, [("acquire", "queue"), ("acquire", "maintenance")])
            return True

        ffmpeg.side_effect = repair
        with mock.patch.dict(sys.modules):
            self.assertTrue(self_update.program_files_update("", str(self.app_dir)))
            installed_module = ffmpeg.call_args.args[0]
            self.assertIsNot(installed_module, previous_module)
            self.assertEqual(installed_module.marker, "new release")
        self.assertEqual([scope for _, scope, _ in self.locks], ["queue", "maintenance"])
        for directory, _, lock in self.locks:
            self.assertEqual(directory, str(self.app_dir))
            lock.acquire.assert_called_once()
            lock.release.assert_called_once()
        self.assert_no_update_directories()
        self.assertFalse((self.app_dir / "__pycache__").exists())
        self.assertEqual(self.lock_events, [
            ("acquire", "queue"), ("acquire", "maintenance"),
            ("release", "maintenance"), ("release", "queue"),
        ])

    def test_updater_mutex_names_match_application_scopes(self):
        from YTDL import DownloadQueueLock

        for scope in ("queue", "maintenance"):
            with self.subTest(scope=scope):
                updater = self.lock_type(str(self.app_dir), scope)
                application = DownloadQueueLock(str(self.app_dir), scope)
                self.assertEqual(updater._name, application._name)

    def test_updater_lock_waits_for_parent_and_closes_each_handle(self):
        kernel32 = mock.Mock()
        kernel32.CreateMutexW.side_effect = [101, 202]
        lock = self.lock_type(str(self.app_dir))
        with mock.patch.object(self_update.platform, "system", return_value="Windows"), \
                mock.patch.object(self_update.ctypes, "WinDLL", create=True, return_value=kernel32), \
                mock.patch.object(self_update.ctypes, "get_last_error", create=True, side_effect=[183, 0]), \
                mock.patch.object(self_update.time, "sleep"):
            lock.acquire()
            self.assertEqual(lock._handle, 202)
            lock.release()
        self.assertEqual(kernel32.CloseHandle.call_args_list, [mock.call(101), mock.call(202)])
        self.assertIsNone(lock._handle)

    def test_busy_program_lock_preserves_existing_files(self):
        originals = self.prepare_program_release()
        self.lock_factory.side_effect = None
        self.lock_factory.return_value.acquire.side_effect = TimeoutError("simulated busy application")
        self.assertFalse(self_update.program_files_update("", str(self.app_dir)))
        self.assert_files(originals)
        self.assert_no_update_directories()

    def test_ffmpeg_cancellation_before_work_never_reports_to_discord(self):
        originals = self.create_ffmpeg()
        self_update._CANCEL_EVENT.set()
        self.assertFalse(self.ffmpeg_update())
        self.assert_files(originals)
        self.report.assert_not_called()
        self.assert_no_update_directories()

    def test_ffmpeg_cancellation_during_staging_preserves_originals(self):
        originals = self.create_ffmpeg()
        copy = self_update.shutil.copyfileobj

        def cancel_after_copy(source, target):
            copy(source, target)
            self_update._CANCEL_EVENT.set()

        with mock.patch.object(self_update.shutil, "copyfileobj", side_effect=cancel_after_copy):
            self.assertFalse(self.ffmpeg_update())
        self.assert_files(originals)
        self.report.assert_not_called()
        self.assert_no_update_directories()

    def test_ffmpeg_cancellation_during_commit_finishes_the_pair(self):
        self.create_ffmpeg()
        replace = os.replace

        def cancel_after_replace(source, target):
            replace(source, target)
            self_update._CANCEL_EVENT.set()

        with mock.patch.object(self_update.os, "replace", side_effect=cancel_after_replace):
            self.assertTrue(self.ffmpeg_update())
        self.assert_files({"yt-dlp-ffmpeg.exe": b"new ffmpeg", "yt-dlp-ffprobe.exe": b"new ffprobe"})
        self.report.assert_not_called()
        self.assert_no_update_directories()

    def test_deno_cancellation_after_validation_preserves_original(self):
        deno = self.app_dir / "deno.exe"
        deno.write_bytes(b"old deno")
        self.patch("_http_get_with_retry", return_value=SimpleNamespace(content=self.zip_bytes([("deno.exe", b"new deno")])))
        self.patch("platform", new=SimpleNamespace(system=lambda: "Windows"))

        def version(path):
            if Path(path).parent != self.app_dir:
                self_update._CANCEL_EVENT.set()
                return "2.9.3"
            return "old"

        self.patch("_installed_deno_version", side_effect=version)
        module = SimpleNamespace(Config=SimpleNamespace(DENO_VERSION="2.9.3"))
        self.assertIsNone(self_update.ensure_portable_deno(module, ""))
        self.assertEqual(deno.read_bytes(), b"old deno")
        self.report.assert_not_called()
        self.assert_no_update_directories()

    def test_retry_backoff_observes_requested_cancellation(self):
        with mock.patch.object(self_update.requests, "get", side_effect=self_update.requests.RequestException("offline")), \
                mock.patch.object(self_update._CANCEL_EVENT, "wait", side_effect=lambda _: self_update._CANCEL_EVENT.set()):
            with self.assertRaises(InterruptedError):
                self_update._http_get_with_retry("https://example.invalid/download", timeout=1)

    def test_restart_disables_bytecode_in_arguments_and_child_environment(self):
        caller = self.app_dir / "YTDL.py"
        caller.write_text("pass\n", encoding="utf-8")
        self.patch("program_files_update", return_value=True)
        self.patch("_start_cancellation_listener")
        with mock.patch.object(sys, "argv", ["self_update.py", str(caller), "", str(self.app_dir)]), \
                mock.patch.object(self_update.subprocess, "Popen") as launch:
            with self.assertRaises(SystemExit) as exit_result:
                self_update.main()
        self.assertEqual(exit_result.exception.code, 0)
        self.assertEqual(launch.call_args.args[0], [sys.executable, "-B", str(caller)])
        self.assertEqual(launch.call_args.kwargs["env"]["PYTHONDONTWRITEBYTECODE"], "1")


class UpdaterErrorReportingTests(unittest.TestCase):
    def setUp(self):
        self_update._CANCEL_EVENT.clear()
        self.addCleanup(self_update._CANCEL_EVENT.clear)
        for method in ("get", "post"):
            patcher = mock.patch.object(
                self_update.requests,
                method,
                side_effect=AssertionError(f"Tests must mock self_update.requests.{method}."),
            )
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_report_error_updater_formats_sanitizes_and_attaches_safely(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("YTDL_TEST_TMPDIR")) as temp:
            long_msg = (
                r"Error in C:\Users\Alice\AppData\YTDL and http://user:Pass123@proxy.local:8080 "
                + ("繁體中文" * 600)
            )
            with mock.patch.object(self_update.requests, "post", return_value=mock.Mock(status_code=200)) as post, \
                    mock.patch.dict(os.environ, {"YTDL_UPDATE_TAG": "v2026.12.18.01"}):
                error_id = self_update.report_error_updater(
                    long_msg,
                    "https://webhook.ymin.io/discord",
                    operation="FFmpeg update",
                    app_version="v2026.12.18.01",
                    app_dir=temp,
                )
            self.assertTrue(error_id.startswith("UPD-"))
            payload = json.loads(post.call_args.kwargs["data"]["payload_json"])
            content = payload["content"]
            self.assertEqual(payload["allowed_mentions"], {"parse": []})
            self.assertLessEqual(len(content), self_update.DISCORD_CONTENT_LIMIT)
            self.assertEqual(content.count("```"), 2)
            self.assertIn("Python:", content)
            self.assertIn("App version: v2026.12.18.01", content)
            self.assertIn("Target tag: v2026.12.18.01", content)
            self.assertIn("attached `updater_error.txt`", content)
            self.assertNotIn("Alice", content)
            self.assertNotIn("Pass123", content)

            file_tuple = post.call_args.kwargs["files"]["file"]
            self.assertEqual(file_tuple[2], "text/plain; charset=utf-8")
            attached_text = file_tuple[1].read().decode("utf-8", errors="strict")
            self.assertNotIn("Alice", attached_text)
            self.assertNotIn("Pass123", attached_text)
            self.assertIn(r"C:\Users\<USER>", attached_text)

            with mock.patch.object(self_update.requests, "post", return_value=mock.Mock(status_code=200)) as post:
                self_update.report_error_updater(
                    "Short failure",
                    "https://webhook.ymin.io/discord",
                    app_dir=temp,
                )
            self.assertNotIn("files", post.call_args.kwargs)
            self.assertNotIn("updater_error.txt", post.call_args.kwargs["json"]["content"])
            self.assertEqual(post.call_args.kwargs["json"]["allowed_mentions"], {"parse": []})

    def test_report_error_updater_utf8_truncation_and_suppression(self):
        with mock.patch.object(self_update, "MAX_DIAGNOSTIC_BYTES", 256):
            raw = self_update._utf8_safe_diagnostic_bytes("繁體中文診斷輸出\n" * 60)
        self.assertLessEqual(len(raw), 256)
        self.assertIn("診斷輸出", raw.decode("utf-8", errors="strict"))

        with tempfile.TemporaryDirectory(dir=os.environ.get("YTDL_TEST_TMPDIR")) as temp:
            (Path(temp) / ".gitignore").write_text("", encoding="utf-8")
            with mock.patch.object(self_update.requests, "post") as post:
                self_update.report_error_updater("Dev updater error", "https://webhook.ymin.io/discord", app_dir=temp)
            post.assert_not_called()

            with mock.patch.dict(os.environ, {"YTDL_DISABLE_ERROR_REPORTING": "1"}), \
                    mock.patch.object(self_update.requests, "post") as post:
                self_update.report_error_updater("Disabled error", "https://webhook.ymin.io/discord")
            post.assert_not_called()

    def test_keyboard_interrupt_rolls_back_without_reporting(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("YTDL_TEST_TMPDIR")) as temp:
            app_dir = Path(temp)
            (app_dir / "yt-dlp-ffmpeg.exe").write_bytes(b"old ffmpeg")
            (app_dir / "yt-dlp-ffprobe.exe").write_bytes(b"old ffprobe")
            archive = UpdaterReliabilityTests.zip_bytes([
                ("build/bin/ffmpeg.exe", b"new ffmpeg"),
                ("build/bin/ffprobe.exe", b"new ffprobe"),
            ])
            replace = os.replace

            def interrupt_second(source, target):
                if ".ytdl-ffmpeg-update-" in str(source) and Path(target).name == "yt-dlp-ffprobe.exe":
                    raise KeyboardInterrupt()
                replace(source, target)

            with mock.patch.object(self_update, "_portable_target_dir", return_value=str(app_dir)), \
                    mock.patch.object(self_update, "_ffmpeg_build_date", side_effect=UpdaterReliabilityTests.build_date), \
                    mock.patch.object(self_update, "_http_get_with_retry", return_value=SimpleNamespace(content=archive)), \
                    mock.patch.object(self_update.os, "replace", side_effect=interrupt_second), \
                    mock.patch.object(self_update, "report_error_updater") as report:
                with self.assertRaises(KeyboardInterrupt):
                    self_update.update_ffmpeg(SimpleNamespace(), "https://webhook.ymin.io/discord", "20260712")
            report.assert_not_called()
            self.assertEqual((app_dir / "yt-dlp-ffmpeg.exe").read_bytes(), b"old ffmpeg")
            self.assertEqual((app_dir / "yt-dlp-ffprobe.exe").read_bytes(), b"old ffprobe")

            (app_dir / "YTDL.py").write_bytes(b"old app")
            (app_dir / "YTDL_mul.py").write_bytes(b"old gui")
            release_zip = UpdaterReliabilityTests.zip_bytes([
                ("release/YTDL.py", b"__version__ = 'v2026.12.18.01'\nmarker = 'new'\n"),
                ("release/YTDL_mul.py", b"marker = 'new gui'\n"),
            ])
            lock = mock.Mock()
            with mock.patch.object(self_update, "_UpdateLock", return_value=lock), \
                    mock.patch.object(self_update, "_http_get_with_retry", side_effect=[
                        SimpleNamespace(json=lambda: {"zipball_url": "https://example.invalid/rel.zip", "tag_name": "v2026.12.18.01"}),
                        SimpleNamespace(content=release_zip),
                    ]), \
                    mock.patch.object(self_update, "_load_updated_ytdl", side_effect=KeyboardInterrupt()), \
                    mock.patch.object(self_update, "report_error_updater") as report:
                with self.assertRaises(KeyboardInterrupt):
                    self_update.program_files_update("https://webhook.ymin.io/discord", str(app_dir))
            report.assert_not_called()
            self.assertEqual((app_dir / "YTDL.py").read_bytes(), b"old app")
            self.assertEqual((app_dir / "YTDL_mul.py").read_bytes(), b"old gui")

    def test_ensure_portable_deno_non_windows_does_not_report(self):
        with mock.patch.object(self_update.platform, "system", return_value="Linux"), \
                mock.patch.object(self_update, "report_error_updater") as report:
            self.assertIsNone(
                self_update.ensure_portable_deno(
                    SimpleNamespace(Config=SimpleNamespace(DENO_VERSION="2.9.3")),
                    "https://webhook.ymin.io/discord",
                )
            )
        report.assert_not_called()

    def test_main_handles_none_stdin_and_named_or_positional_args(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("YTDL_TEST_TMPDIR")) as temp:
            caller = Path(temp) / "YTDL.py"
            caller.write_text("pass\n", encoding="utf-8")
            with mock.patch.object(self_update, "_start_cancellation_listener"), \
                    mock.patch.object(self_update, "program_files_update", return_value=False) as update, \
                    mock.patch.object(self_update, "_show_gui_error_dialog") as show_dialog, \
                    mock.patch.dict(os.environ, {"YTDL_DISCORD_REPORT_ENDPOINT": "https://example.invalid/hook"}), \
                    mock.patch.object(self_update.sys, "stdin", None), \
                    mock.patch.object(sys, "argv", ["self_update.py", str(caller), "--app-dir", temp, "--launch-cwd", temp]):
                with self.assertRaises(SystemExit) as exited:
                    self_update.main()
            self.assertEqual(exited.exception.code, 1)
            update.assert_called_once_with("https://example.invalid/hook", temp)
            show_dialog.assert_called_once()

            with mock.patch.object(self_update, "_start_cancellation_listener"), \
                    mock.patch.object(self_update, "program_files_update", return_value=True) as update, \
                    mock.patch.object(self_update.subprocess, "Popen"), \
                    mock.patch.object(sys, "argv", ["self_update.py", str(caller), "https://legacy.invalid/hook", temp, temp]):
                with self.assertRaises(SystemExit) as exited:
                    self_update.main()
            self.assertEqual(exited.exception.code, 0)
            update.assert_called_once_with("https://legacy.invalid/hook", temp)

    def test_portable_target_dir_delegates_to_config_get_yt_dlp_dir(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("YTDL_TEST_TMPDIR")) as temp:
            preferred = os.path.join(temp, "standalone")
            fallback = os.path.join(temp, "pip_bin", "yt-dlp")
            module = SimpleNamespace(Config=SimpleNamespace(get_yt_dlp_dir=lambda: preferred))
            with mock.patch.object(self_update.shutil, "which", return_value=fallback) as which:
                self.assertEqual(self_update._portable_target_dir(module), os.path.abspath(preferred))
            which.assert_not_called()

            legacy_module = SimpleNamespace(Config=SimpleNamespace(EXECUTABLE="yt-dlp", _APP_DIR=temp))
            with mock.patch.object(self_update.shutil, "which", return_value=fallback) as which:
                self.assertEqual(
                    self_update._portable_target_dir(legacy_module),
                    os.path.dirname(os.path.abspath(fallback)),
                )
            which.assert_called_once_with("yt-dlp")


if __name__ == "__main__":
    unittest.main()
