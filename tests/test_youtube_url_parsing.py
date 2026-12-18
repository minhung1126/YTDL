import sys
sys.dont_write_bytecode = True
import unittest
import io
import json
import logging
import os
import queue
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from unittest import mock

import YTDL
from YTDL import BatchResult, Config, SubprocessRunner, Video, YTDLManager


class YouTubeUrlParsingTests(unittest.TestCase):
    def test_accepts_supported_single_content_urls(self):
        urls = (
            "https://www.youtube.com/watch?v=KZjViXrAycM",
            "https://youtube.com/watch?feature=share&v=KZjViXrAycM",
            "m.youtube.com/watch?v=KZjViXrAycM",
            "https://youtu.be/KZjViXrAycM?si=share",
            "https://youtube.com/shorts/KZjViXrAycM",
            "https://youtube.com/live/KZjViXrAycM?feature=share",
            "https://youtube.com/embed/KZjViXrAycM",
            "https://youtube.com/v/KZjViXrAycM",
            "https://www.youtube-nocookie.com/embed/KZjViXrAycM",
            "https://music.youtube.com/watch?v=KZjViXrAycM",
            "https://youtube.com/clip/UgkxExampleClipId",
        )

        for url in urls:
            with self.subTest(url=url):
                self.assertTrue(Config.is_youtube_url(url))
                self.assertFalse(Config.is_playlist_or_channel_url(url))

    def test_accepts_supported_playlist_and_channel_urls(self):
        urls = (
            "https://www.youtube.com/playlist?list=PLexample",
            "https://music.youtube.com/playlist?list=PLexample",
            "https://youtube.com/channel/UCexample",
            "https://youtube.com/channel/UCexample/videos",
            "https://youtube.com/c/example/streams",
            "https://youtube.com/user/example/shorts",
            "https://youtube.com/@example",
            "https://youtube.com/@example/live",
        )

        for url in urls:
            with self.subTest(url=url):
                self.assertTrue(Config.is_youtube_url(url))
                self.assertTrue(Config.is_playlist_or_channel_url(url))

    def test_rejects_unsupported_or_malformed_urls(self):
        urls = (
            "https://youtube.com/not-a-video",
            "https://youtube.com/results?search_query=test",
            "https://youtube.com/watch?list=PLexample",
            "https://youtube.com/redirect?event=video_description",
            "https://youtube-nocookie.com/watch?v=KZjViXrAycM",
            "https://example.com/watch?v=KZjViXrAycM",
            "ftp://youtube.com/watch?v=KZjViXrAycM",
        )

        for url in urls:
            with self.subTest(url=url):
                self.assertFalse(Config.is_youtube_url(url))
                self.assertFalse(Config.is_playlist_or_channel_url(url))

    def test_extracts_supported_urls_from_clipboard_text(self):
        clipboard_text = (
            "Watch https://youtu.be/KZjViXrAycM?si=share, then "
            "https://youtube.com/@example/videos. Ignore "
            "https://example.com/watch?v=KZjViXrAycM and "
            "https://notyoutube.com/watch?v=KZjViXrAycM."
        )

        self.assertEqual(
            Config.extract_youtube_urls(clipboard_text),
            [
                "https://youtu.be/KZjViXrAycM?si=share",
                "https://youtube.com/@example/videos",
            ],
        )


class DownloadLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get('YTDL_TEST_TMPDIR'))
        self.addCleanup(self.temp.cleanup)
        self.meta_dir = Path(self.temp.name) / 'meta'
        patcher = mock.patch.object(Config, 'META_DIR', str(self.meta_dir))
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(YTDL.Logger, 'report_error', return_value='test-error')
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_meta(self, name='video.json', value=None):
        self.meta_dir.mkdir(exist_ok=True)
        path = self.meta_dir / name
        path.write_text(json.dumps(value if value is not None else {
            'id': name, 'title': name, 'webpage_url': 'https://youtube.com/watch?v=' + name,
        }), encoding='utf-8')
        return path

    def test_resume_uses_saved_video_and_preserves_playlist_metadata(self):
        path = self.write_meta(value={
            'id': 'original', 'title': 'Original',
            'webpage_url': 'https://youtube.com/watch?v=original',
            'playlist_webpage_url': 'https://youtube.com/playlist?list=PLtest',
            'playlist_index': 2, 'playlist_title': 'Saved playlist',
        })
        with mock.patch.object(Config, 'get_youtube_js_runtime_args', return_value=([], 'offline')):
            args = Video(str(path)).get_download_args()
        self.assertEqual(args[-1], 'https://youtube.com/watch?v=original')
        self.assertIn('--no-playlist', args)
        self.assertNotIn('--playlist-items', args)
        self.assertTrue(any('%(playlist_index)s' in value for value in args))
        self.assertTrue(any('%(meta_album)s' in value for value in args))

    def test_resume_without_url_uses_saved_id_instead_of_playlist_position(self):
        path = self.write_meta(value={'id': 'original', 'playlist_index': 2,
                                     'playlist_webpage_url': 'https://youtube.com/playlist?list=PLtest'})
        self.assertEqual(Video(str(path))._get_fresh_source_args(),
                         ['--no-playlist', 'https://www.youtube.com/watch?v=original'])

    def test_original_playlist_url_cannot_replace_saved_video_identity(self):
        path = self.write_meta(value={'id': 'original',
                                     'original_url': 'https://youtube.com/playlist?list=PLtest'})
        self.assertEqual(Video(str(path))._get_fresh_source_args(),
                         ['--no-playlist', 'https://www.youtube.com/watch?v=original'])

    def test_malformed_metadata_does_not_block_valid_work(self):
        for index, value in enumerate([[], ['x'], 'x', 3, {'title': 'no identity'}]):
            self.write_meta(f'bad{index}.json', value)
        valid = self.write_meta('valid.json')
        self.assertEqual([v.meta_filepath for v in YTDLManager.load_videos()], [str(valid)])
        with mock.patch.object(YTDLManager, 'download_video', return_value=(False, 'retry')) as download:
            result = YTDLManager.run_batch(error_callback=lambda error: None)
        self.assertEqual(download.call_count, 1)
        self.assertEqual(result.failed, 6)
        self.assertEqual(result.remaining, 6)

    def test_video_loading_is_lazy(self):
        self.write_meta('a.json')
        self.write_meta('b.json')
        with mock.patch.object(YTDL, 'Video', wraps=Video) as factory:
            videos = YTDLManager.load_videos()
            self.assertEqual(factory.call_count, 0)
            next(videos)
            self.assertEqual(factory.call_count, 1)
            next(videos)
            self.assertEqual(factory.call_count, 2)

    def test_cancellation_preserves_unfetched_inputs_for_next_batch(self):
        urls = [f'https://youtube.com/watch?v=video{i}' for i in range(3)]
        cancel = threading.Event()

        def fetch(url, cancel_event=None):
            self.assertEqual(YTDLManager.pending_urls(), urls)
            self.write_meta('saved.json')
            cancel.set()
            return True, None

        with mock.patch.object(YTDLManager, 'dl_meta_from_url', side_effect=fetch), \
                mock.patch.object(YTDLManager, 'download_video') as download:
            result = YTDLManager.run_batch(urls, cancel_event=cancel)
        self.assertTrue(result.cancelled)
        self.assertEqual(YTDLManager.pending_urls(), urls)
        self.assertEqual(result.remaining, 4)
        download.assert_not_called()
        cancel.clear()
        with mock.patch.object(YTDLManager, 'dl_meta_from_url', return_value=(False, 'offline')) as fetch, \
                mock.patch.object(YTDLManager, 'download_video', return_value=(False, 'offline')):
            result = YTDLManager.run_batch(cancel_event=cancel, error_callback=lambda error: None)
        self.assertEqual([call.args[0] for call in fetch.call_args_list], urls)
        self.assertEqual(result.failed, 4)

    def test_failed_metadata_stays_queued_and_has_truthful_result(self):
        url = 'https://youtube.com/watch?v=retry'
        with mock.patch.object(YTDLManager, 'dl_meta_from_url', return_value=(False, 'offline')):
            result = YTDLManager.run_batch([url, url], error_callback=lambda error: None)
        self.assertEqual(result, BatchResult(failed=1, remaining=1))
        self.assertEqual(YTDLManager.pending_urls(), [url])
        self.assertFalse(any(path.suffix == '.tmp' for path in self.meta_dir.iterdir()))

    def test_successful_metadata_removes_intent_only_after_capture(self):
        url = 'https://youtube.com/watch?v=original'

        def fetch(url, cancel_event=None):
            self.assertEqual(YTDLManager.pending_urls(), [url])
            self.write_meta()
            return True, None

        with mock.patch.object(YTDLManager, 'dl_meta_from_url', side_effect=fetch), \
                mock.patch.object(YTDLManager, 'download_video', return_value=(False, 'retry')):
            result = YTDLManager.run_batch([url], error_callback=lambda error: None)
        self.assertEqual(YTDLManager.pending_urls(), [])
        self.assertEqual(result, BatchResult(failed=1, remaining=1))

    def test_complete_batch_downloads_all_saved_inputs_and_cleans_queue(self):
        urls = ['https://youtube.com/watch?v=first', 'https://youtube.com/watch?v=second']

        def fetch(url, cancel_event=None):
            identifier = url.rsplit('=', 1)[1]
            self.write_meta(identifier + '.json', {'id': identifier, 'webpage_url': url, 'title': identifier})
            return True, None

        with mock.patch.object(YTDLManager, 'dl_meta_from_url', side_effect=fetch), \
                mock.patch.object(SubprocessRunner, 'run', return_value=(0, 'complete')) as download, \
                mock.patch.object(Config, 'get_youtube_js_runtime_args', return_value=([], 'offline')), \
                mock.patch('logging.warning'):
            result = YTDLManager.run_batch(urls)
        self.assertEqual(result, BatchResult(successful=2))
        self.assertEqual(download.call_count, 2)
        self.assertFalse(self.meta_dir.exists())

    def test_download_removes_metadata_only_after_success(self):
        path = self.write_meta()
        video = Video(str(path))
        with mock.patch.object(Video, 'get_download_args', return_value=['mock-downloader']), \
                mock.patch.object(SubprocessRunner, 'run', return_value=(1, 'ERROR: failed')):
            success, _ = YTDLManager.download_video(video)
        self.assertFalse(success)
        self.assertTrue(path.exists())
        with mock.patch.object(Video, 'get_download_args', return_value=['mock-downloader']), \
                mock.patch.object(SubprocessRunner, 'run', return_value=(0, 'complete')):
            success, _ = YTDLManager.download_video(video)
        self.assertTrue(success)
        self.assertFalse(path.exists())

    def test_deno_check_cached_until_file_changes(self):
        path = Path(self.temp.name) / 'deno.exe'
        path.write_bytes(b'first')
        result = subprocess.CompletedProcess([], 0, 'deno ' + Config.DENO_VERSION)
        Config.invalidate_deno_status()
        self.addCleanup(Config.invalidate_deno_status)
        with mock.patch.object(Config, 'get_deno_path', return_value=str(path)), \
                mock.patch.object(YTDL.subprocess, 'run', return_value=result) as run:
            for _ in range(100):
                self.assertEqual(Config.deno_status(), (True, 'ready'))
            self.assertEqual(run.call_count, 1)
            path.write_bytes(b'changed-size')
            Config.deno_status()
            self.assertEqual(run.call_count, 2)

    def test_cli_rejects_busy_queue_before_maintenance(self):
        with mock.patch.object(YTDL.Logger, 'setup'), \
                mock.patch.object(YTDLManager, 'acquire_queue_lock', side_effect=YTDL.QueueBusyError('busy')), \
                mock.patch.object(YTDLManager, 'run_startup_maintenance') as maintenance, \
                mock.patch('builtins.print'):
            YTDL.main()
        maintenance.assert_not_called()

    def test_startup_stops_on_cancel_and_always_releases_maintenance_lock(self):
        cancel = threading.Event()
        lock = mock.Mock()

        def update(cancel_event):
            cancel_event.set()
            return False

        with mock.patch.object(YTDLManager, 'acquire_maintenance_lock', return_value=lock), \
                mock.patch.object(YTDLManager, 'update_self', side_effect=update), \
                mock.patch.object(YTDLManager, 'update_yt_dlp') as update_tools:
            with self.assertRaises(InterruptedError):
                YTDLManager.run_startup_maintenance(cancel_event=cancel)
        update_tools.assert_not_called()
        lock.release.assert_called_once()

    def test_startup_restart_returns_without_further_updates(self):
        lock = mock.Mock()
        with mock.patch.object(YTDLManager, 'acquire_maintenance_lock', return_value=lock), \
                mock.patch.object(YTDLManager, 'update_self', return_value=True), \
                mock.patch.object(YTDLManager, 'update_yt_dlp') as update_tools:
            self.assertTrue(YTDLManager.run_startup_maintenance()['restart'])
        update_tools.assert_not_called()
        lock.release.assert_called_once()

    def test_cli_later_preserves_queue(self):
        path = self.write_meta()
        lock = mock.Mock()
        with mock.patch.object(YTDL.Logger, 'setup'), \
                mock.patch.object(YTDLManager, 'acquire_queue_lock', return_value=lock), \
                mock.patch.object(YTDLManager, 'run_startup_maintenance', return_value={}), \
                mock.patch('builtins.input', side_effect=['later', 'exit']):
            with self.assertRaises(SystemExit):
                YTDL.main()
        self.assertTrue(path.exists())
        lock.release.assert_called_once()

    def test_updater_capability_selects_bounded_legacy_or_cooperative_execution(self):
        updater = Path(self.temp.name) / 'self_update.py'
        for capable in [False, True]:
            updater.write_text('COOPERATIVE_CANCEL_SUPPORTED = True\n' if capable else 'pass\n', encoding='utf-8')
            with mock.patch.object(Config, '_APP_DIR', self.temp.name), \
                    mock.patch.object(SubprocessRunner, 'run', return_value=(0, 'repaired')) as run:
                status = mock.Mock(side_effect=[(False, 'missing'), (True, 'ready')])
                self.assertTrue(YTDLManager._ensure_component_with_updater(
                    status, '--ensure-deno', 'ready', 'Deno', 'Deno', 'not ready: %s', 'repair failed: %s'))
            self.assertEqual(run.call_args.kwargs['cooperative_cancel'], capable)
            self.assertEqual(run.call_args.kwargs['timeout'], Config.COMPONENT_TIMEOUT_SECONDS)
            self.assertIn('-B', run.call_args.args[0])

    def test_self_update_pins_release_and_preserves_interactive_stdin(self):
        tag = 'v2026.10.12.01'
        responses = [mock.Mock(json=mock.Mock(return_value={'tag_name': tag})),
                     mock.Mock(content=b'COOPERATIVE_CANCEL_SUPPORTED = True\n')]
        with mock.patch.object(Config, '_APP_DIR', self.temp.name), \
                mock.patch.object(YTDL, '__version__', 'v2026.07.22.03'), \
                mock.patch.object(YTDL, '_http_get_with_retry', side_effect=responses) as fetch, \
                mock.patch.object(YTDL.subprocess, 'Popen') as launch:
            self.assertTrue(YTDLManager.update_self())
        self.assertIn('/' + tag + '/self_update.py', fetch.call_args_list[1].args[0])
        self.assertEqual(launch.call_args.kwargs['env']['YTDL_UPDATE_TAG'], tag)
        self.assertEqual(launch.call_args.kwargs['env']['PYTHONDONTWRITEBYTECODE'], '1')
        self.assertIn('-B', launch.call_args.args[0])
        self.assertNotIn('stdin', launch.call_args.kwargs)

    def test_component_updater_self_cleanup_does_not_log_a_failure(self):
        updater = Path(self.temp.name) / 'self_update.py'

        def repair(*args, **kwargs):
            updater.unlink()
            return 0, 'repaired'

        with mock.patch.object(Config, '_APP_DIR', self.temp.name), \
                mock.patch.object(YTDL, '_http_get_with_retry', return_value=mock.Mock(
                    content=b'COOPERATIVE_CANCEL_SUPPORTED = True\n')), \
                mock.patch.object(SubprocessRunner, 'run', side_effect=repair), \
                mock.patch('logging.warning') as warning:
            status = mock.Mock(side_effect=[(False, 'missing'), (True, 'ready')])
            self.assertTrue(YTDLManager._ensure_component_with_updater(
                status, '--ensure-deno', 'ready', 'Deno', 'Deno', 'not ready: %s', 'repair failed: %s'))
        self.assertFalse(updater.exists())
        warning.assert_not_called()


class ProcessAndProductionTests(unittest.TestCase):
    def run_heartbeat_timeline(self, *, duration, heartbeat_seconds=0.5, output_events=()):
        # Drive the existing pipe readers from a fake clock so warning tests do
        # not depend on child startup speed or operating-system scheduling.
        clock = [0.0]
        pending_output = list(output_events)
        readers = {}
        process = mock.Mock(pid=123, stdin=None, returncode=None)
        process.stdout = mock.sentinel.stdout
        process.stderr = mock.sentinel.stderr

        def make_reader_thread(*, target, args, daemon):
            thread = mock.Mock()
            thread.start.side_effect = lambda: readers.__setitem__(args[0], (target, args[1]))
            return thread

        def advance_clock(seconds):
            next_time = clock[0] + seconds
            while pending_output and pending_output[0][0] <= next_time:
                output_at, pipe, line = pending_output.pop(0)
                clock[0] = output_at
                target, output_file = readers[getattr(process, pipe)]
                target(io.StringIO(line + '\n'), output_file)
            clock[0] = next_time

        def poll():
            if clock[0] >= duration:
                process.returncode = 0
            return process.returncode

        process.poll.side_effect = poll
        with mock.patch.object(Config, 'SUBPROCESS_HEARTBEAT_SECONDS', heartbeat_seconds), \
                mock.patch.object(YTDL.subprocess, 'Popen', return_value=process), \
                mock.patch.object(YTDL.threading, 'Thread', side_effect=make_reader_thread), \
                mock.patch.object(YTDL.time, 'monotonic', side_effect=lambda: clock[0]), \
                mock.patch.object(YTDL.time, 'sleep', side_effect=advance_clock), \
                mock.patch.object(YTDL.sys, 'stdout', None), \
                mock.patch.object(YTDL.sys, 'stderr', None), \
                self.assertLogs(level='DEBUG') as captured:
            returncode, output = SubprocessRunner.run(['fake-downloader'])
        self.assertEqual(returncode, 0)
        process.terminate.assert_not_called()
        process.kill.assert_not_called()
        heartbeats = [record for record in captured.records
                      if record.getMessage().startswith('Subprocess heartbeat:')]
        return heartbeats, output

    def test_active_output_on_both_pipes_keeps_heartbeats_at_debug(self):
        events = (
            (0.25, 'stderr', '[download] 29.9%'),
            (0.5, 'stdout', '[download] 30.0%'),
            (0.75, 'stdout', '[download] 30.1%'),
            (1.0, 'stderr', '[download] 30.2%'),
            (1.25, 'stderr', '[download] 30.3%'),
            (1.5, 'stdout', '[download] 30.4%'),
        )
        heartbeats, output = self.run_heartbeat_timeline(duration=1.5, output_events=events)
        self.assertEqual([record.levelname for record in heartbeats], ['DEBUG'] * 3)
        for record, progress in zip(heartbeats, ['30.0%', '30.2%', '30.4%']):
            self.assertIn(progress, record.getMessage())
        self.assertIn('30.4%', output)

    def test_child_with_no_initial_output_keeps_periodic_warning(self):
        heartbeats, output = self.run_heartbeat_timeline(duration=1.25)
        self.assertEqual([record.levelname for record in heartbeats], ['WARNING'] * 2)
        self.assertTrue(all('Last output: (none)' in record.getMessage() for record in heartbeats))
        self.assertEqual(output, '')

    def test_resumed_output_returns_heartbeat_to_debug(self):
        heartbeats, output = self.run_heartbeat_timeline(duration=1.75, output_events=(
            (0.75, 'stdout', '[download] resumed'),
            (1.25, 'stderr', '[download] progress'),
        ))
        self.assertEqual([record.levelname for record in heartbeats], ['WARNING', 'DEBUG', 'DEBUG'])
        self.assertIn('resumed', heartbeats[1].getMessage())
        self.assertIn('progress', heartbeats[2].getMessage())
        self.assertIn('progress', output)

    def test_idle_threshold_uses_fractional_seconds_before_display_rounding(self):
        for events, expected_level in [((), 'WARNING'), (((0.2, 'stdout', 'recent output'),), 'DEBUG')]:
            with self.subTest(expected_level=expected_level):
                heartbeats, _ = self.run_heartbeat_timeline(
                    duration=1.0, heartbeat_seconds=0.6, output_events=events)
                self.assertEqual([record.levelname for record in heartbeats], [expected_level])
                self.assertIn('no output for 0s', heartbeats[0].getMessage())

    def test_runtime_dependency_install_does_not_compile_bytecode(self):
        with mock.patch.object(YTDL.subprocess, 'run') as install, mock.patch('builtins.print'):
            YTDL.DependencyManager.check_and_install('nonexistent_ytdl_dependency_test')
        args = install.call_args.args[0]
        self.assertIn('-B', args)
        self.assertIn('--no-compile', args)
        self.assertEqual(install.call_args.kwargs['timeout'], 120)

    @unittest.skipUnless(sys.platform == 'win32', 'Named locks are Windows-specific.')
    def test_actual_mutex_handoff_between_application_and_updater(self):
        import self_update
        with tempfile.TemporaryDirectory(dir=os.environ.get('YTDL_TEST_TMPDIR')) as temp:
            for scope in ['queue', 'maintenance']:
                lock = YTDL.DownloadQueueLock(temp, scope)
                updater_lock = self_update._UpdateLock(temp, scope)
                try:
                    lock.acquire()
                    with self.assertRaises(TimeoutError):
                        updater_lock.acquire(timeout=0)
                    lock.release()
                    updater_lock.acquire(timeout=0)
                    with self.assertRaises(YTDL.QueueBusyError):
                        lock.acquire()
                finally:
                    updater_lock.release()
                    lock.release()

    def test_both_output_pipes_are_drained_with_bounded_diagnostics(self):
        code = "import sys; print('ERROR: original',file=sys.stderr); " \
               "[(print('OUT'+'x'*1000),print('ERR'+'y'*1000,file=sys.stderr)) for _ in range(200)]"
        with mock.patch.object(Config, 'MAX_SUBPROCESS_LOG_BYTES', 8192), \
                mock.patch.object(YTDL.sys, 'stdout', None), mock.patch.object(YTDL.sys, 'stderr', None):
            returncode, log = SubprocessRunner.run([sys.executable, '-B', '-c', code], timeout=10)
        self.assertEqual(returncode, 0)
        self.assertIn('Earlier subprocess output omitted', log)
        self.assertIn('ERROR: original', log)
        self.assertLess(len(log.encode('utf-8')), 8500)

    def test_cancel_terminates_running_child(self):
        cancel = threading.Event()
        timer = threading.Timer(0.2, cancel.set)
        timer.start()
        try:
            with mock.patch.object(YTDL.sys, 'stdout', None), mock.patch.object(YTDL.sys, 'stderr', None):
                returncode, _ = SubprocessRunner.run(
                    [sys.executable, '-B', '-c', 'import time; time.sleep(30)'], cancel_event=cancel)
        finally:
            timer.cancel()
        self.assertNotEqual(returncode, 0)

    def test_timeout_terminates_running_child(self):
        with mock.patch.object(YTDL.sys, 'stdout', None), mock.patch.object(YTDL.sys, 'stderr', None):
            returncode, log = SubprocessRunner.run(
                [sys.executable, '-B', '-c', 'import time; time.sleep(30)'], timeout=0.2)
        self.assertEqual(returncode, -1)
        self.assertIn('maintenance timeout', log)

    def test_component_cancellation_is_cooperative(self):
        cancel = threading.Event()
        timer = threading.Timer(0.2, cancel.set)
        timer.start()
        code = "import sys; value=sys.stdin.readline(); print('safe commit complete'); " \
               "raise SystemExit(0 if value.strip()=='cancel' else 1)"
        try:
            with mock.patch.object(YTDL.sys, 'stdout', None), mock.patch.object(YTDL.sys, 'stderr', None):
                returncode, log = SubprocessRunner.run(
                    [sys.executable, '-B', '-c', code], cancel_event=cancel,
                    timeout=10, cooperative_cancel=True)
        finally:
            timer.cancel()
        self.assertEqual(returncode, 0)
        self.assertIn('safe commit complete', log)

    def test_unresponsive_cooperative_child_has_bounded_cancellation(self):
        with mock.patch.object(Config, 'COOPERATIVE_CANCEL_GRACE_SECONDS', 0.1), \
                mock.patch.object(YTDL.sys, 'stdout', None), mock.patch.object(YTDL.sys, 'stderr', None):
            returncode, log = SubprocessRunner.run(
                [sys.executable, '-B', '-c', 'import time; time.sleep(30)'],
                timeout=0.1, cooperative_cancel=True)
        self.assertEqual(returncode, -1)
        self.assertIn('maintenance timeout', log)

    def test_cancellation_waits_for_acknowledged_transaction(self):
        cancel = threading.Event()

        class CommitConsole(io.StringIO):
            def write(self, value):
                if 'commit-started' in value:
                    cancel.set()
                return super().write(value)

        code = "import self_update as u,time; u._start_cancellation_listener(); " \
               "u._begin_transaction(); print('commit-started',flush=True); " \
               "time.sleep(0.6); u._end_transaction(); print('commit-finished',flush=True)"
        with mock.patch.object(Config, 'COOPERATIVE_CANCEL_GRACE_SECONDS', 0.01), \
                mock.patch.object(YTDL.sys, 'stdout', CommitConsole()), mock.patch.object(YTDL.sys, 'stderr', None):
            returncode, log = SubprocessRunner.run([sys.executable, '-B', '-c', code],
                                                   timeout=10, cancel_event=cancel, cooperative_cancel=True)
        self.assertTrue(cancel.is_set())
        self.assertEqual(returncode, 0, log)
        self.assertIn('YTDL_COMMIT_DONE', log)
        self.assertIn('commit-finished', log)

    def test_cancellation_before_transaction_denies_commit(self):
        cancel = threading.Event()
        cancel.set()
        code = "import self_update as u; u._start_cancellation_listener(); " \
               "u._begin_transaction(); print('commit-' + 'started',flush=True)"
        with mock.patch.object(YTDL.sys, 'stdout', None), mock.patch.object(YTDL.sys, 'stderr', None):
            returncode, log = SubprocessRunner.run([sys.executable, '-B', '-c', code],
                                                   timeout=10, cancel_event=cancel, cooperative_cancel=True)
        self.assertNotEqual(returncode, 0)
        self.assertNotIn('commit-started', log)

    def test_production_entry_imports_never_create_bytecode(self):
        source_dir = Path(YTDL.__file__).parent
        with tempfile.TemporaryDirectory(dir=os.environ.get('YTDL_TEST_TMPDIR')) as temp:
            for name in ['YTDL.py', 'YTDL_mul.py', 'self_update.py']:
                shutil.copy2(source_dir / name, Path(temp) / name)
            env = {key: value for key, value in os.environ.items()
                   if key not in {'PYTHONDONTWRITEBYTECODE', 'PYTHONPYCACHEPREFIX'}}
            for name in ['YTDL.py', 'YTDL_mul.py', 'self_update.py']:
                # Execute each entry in an ordinary interpreter, with no -B or inherited flag.
                code = "import runpy; runpy.run_path(" + repr(name) + ",run_name='production_probe')"
                result = subprocess.run([sys.executable, '-c', code], cwd=temp, env=env,
                                        capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(list(Path(temp).rglob('__pycache__')), [])
                self.assertEqual(list(Path(temp).rglob('*.pyc')), [])


class GuiLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import YTDL_mul
        cls.gui = YTDL_mul

    def make_app(self):
        app = object.__new__(self.gui.ClipboardWatcherApp)
        app.master = mock.Mock()
        app.watch_button = mock.Mock()
        app.download_button = mock.Mock()
        app.status_var = mock.Mock()
        app.url_text = mock.Mock()
        app.detected_urls = {}
        app.is_watching = False
        app.clipboard_after_id = None
        app.download_thread = None
        app.startup_thread = None
        app._ui_events = queue.Queue()
        app._cancel_download = threading.Event()
        app._closing = False
        app._clipboard_backend = mock.Mock()
        app._clipboard_failures = 0
        app._batch_popup_count = 0
        app._suppressed_batch_errors = []
        app._queue_lock = mock.Mock()
        return app

    def test_resume_later_keeps_queue_and_discard_is_explicit(self):
        for action in ['later', 'discard', 'continue']:
            app = self.make_app()
            app._show_resume_dialog = mock.Mock(return_value=action)
            with mock.patch.object(YTDLManager, 'has_pending_work', return_value=True), \
                    mock.patch.object(YTDLManager, 'pending_urls', return_value=[]), \
                    mock.patch.object(self.gui.shutil, 'rmtree') as remove:
                app.check_and_handle_existing_meta()
            self.assertEqual(remove.called, action == 'discard')
            self.assertEqual(app.master.after.called, action == 'continue')

    def test_partial_failure_has_truthful_summary(self):
        app = self.make_app()
        result = BatchResult(successful=1, failed=2, remaining=3)
        app._post_ui_event('batch_result', result, ['https://youtube.com/watch?v=retry'])
        app._process_ui_events()
        summary = app.status_var.set.call_args.args[0]
        self.assertIn('Successful: 1; failed: 2; pending: 3', summary)
        self.assertEqual(list(app.detected_urls), ['https://youtube.com/watch?v=retry'])

    def test_startup_worker_only_posts_events(self):
        app = self.make_app()
        with mock.patch.object(YTDLManager, 'run_startup_maintenance', return_value={'restart': True}):
            app._startup_worker()
        app.master.assert_not_called()
        app.status_var.set.assert_not_called()
        self.assertEqual(app._ui_events.get_nowait(), ('startup_restart', ()))

    def test_close_waits_for_worker_before_releasing_queue(self):
        app = self.make_app()
        app.startup_thread = mock.Mock()
        app.startup_thread.is_alive.return_value = True
        lock = app._queue_lock
        with mock.patch.object(self.gui.messagebox, 'askokcancel', return_value=True):
            app.on_closing()
        self.assertTrue(app._cancel_download.is_set())
        lock.release.assert_not_called()
        app.startup_thread.is_alive.return_value = False
        app._wait_for_download_then_close()
        lock.release.assert_called_once()
        app.master.destroy.assert_called_once()

    def test_startup_and_download_worker_exceptions_include_error_id(self):
        app = self.make_app()
        with mock.patch.object(YTDL.YTDLManager, 'run_startup_maintenance', side_effect=RuntimeError('boom')), \
                mock.patch.object(YTDL.Logger, 'report_error', return_value='ERR-TEST-START1') as report, \
                mock.patch.object(self.gui.messagebox, 'showerror') as showerror:
            app._startup_worker()
            app._process_ui_events()
        report.assert_called_once()
        self.assertEqual(report.call_args.kwargs['ctx'].operation, 'GUI startup')
        showerror.assert_called_once()
        self.assertIn('ERR-TEST-START1', showerror.call_args.args[1])

        app = self.make_app()
        with mock.patch.object(YTDL.YTDLManager, 'run_batch', side_effect=RuntimeError('worker boom')), \
                mock.patch.object(YTDL.Logger, 'report_error', return_value='ERR-TEST-DL1') as report, \
                mock.patch.object(self.gui.messagebox, 'showwarning') as showwarning:
            app._download_worker(['https://youtube.com/watch?v=test'])
            app._process_ui_events()
        report.assert_called_once()
        self.assertEqual(report.call_args.kwargs['ctx'].operation, 'GUI download worker')
        self.assertIn('ERR-TEST-DL1', app.status_var.set.call_args.args[0])
        showwarning.assert_called_once()
        self.assertIn('ERR-TEST-DL1', showwarning.call_args.args[1])

    def test_clipboard_polling_tolerates_transient_failures_and_reports_on_threshold(self):
        app = self.make_app()
        app.is_watching = True
        app._clipboard_backend.paste.side_effect = [RuntimeError('locked 1'), RuntimeError('locked 2'), '']
        with mock.patch.object(YTDL.Logger, 'report_error') as report, mock.patch('logging.warning'):
            app.poll_clipboard()
            self.assertTrue(app.is_watching)
            self.assertEqual(app._clipboard_failures, 1)
            app.poll_clipboard()
            self.assertTrue(app.is_watching)
            self.assertEqual(app._clipboard_failures, 2)
            app.poll_clipboard()
            self.assertTrue(app.is_watching)
            self.assertEqual(app._clipboard_failures, 0)
        report.assert_not_called()

        app = self.make_app()
        app.is_watching = True
        app._clipboard_backend.paste.side_effect = RuntimeError('permanently unavailable')
        with mock.patch.object(YTDL.Logger, 'report_error', return_value='ERR-CLIP-1') as report, \
                mock.patch('logging.warning'):
            app.poll_clipboard()
            app.poll_clipboard()
            self.assertTrue(app.is_watching)
            app.poll_clipboard()
        self.assertFalse(app.is_watching)
        report.assert_called_once()
        self.assertEqual(report.call_args.kwargs['ctx'].operation, 'Poll clipboard')
        self.assertIn('ERR-CLIP-1', app.status_var.set.call_args.args[0])

    def test_batch_error_popups_are_capped_and_summarized(self):
        app = self.make_app()
        for idx in range(5):
            app._post_ui_event('error', f'Failure {idx}\n錯誤代碼: ERR-00000{idx}')
        app._post_ui_event('batch_result', BatchResult(successful=0, failed=5, remaining=5), [])
        with mock.patch.object(self.gui.messagebox, 'showwarning') as showwarning:
            app._process_ui_events()
        self.assertEqual(showwarning.call_count, 4)
        summary_title, summary_body = showwarning.call_args_list[3].args[:2]
        self.assertIn('Additional Download Failures', summary_title)
        self.assertIn('2', summary_body)
        self.assertIn('ERR-000003', summary_body)
        self.assertIn('ERR-000004', summary_body)


class ErrorReportingTests(unittest.TestCase):
    def setUp(self):
        YTDL.Logger.reset_report_state()
        self.addCleanup(YTDL.Logger.reset_report_state)
        for method in ('get', 'post'):
            patcher = mock.patch.object(
                YTDL.requests,
                method,
                side_effect=AssertionError(f'Tests must mock YTDL.requests.{method}.'),
            )
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_context_metadata_precedes_error_and_survives_truncation(self):
        long_msg = ('x' * 1500) + '\n```\n' + ('y' * 1500)
        with mock.patch.object(YTDL, '__version__', 'v2026.12.18.01'), \
                mock.patch.object(YTDL.requests, 'post', return_value=mock.Mock(status_code=200)) as post:
            YTDL.Logger.report_error(
                long_msg,
                ctx=YTDL.ErrorContext(
                    operation='Download video',
                    url='https://www.youtube.com/watch?v=abc',
                    title='Sample Title',
                    extra={'Exit code': '1'},
                ),
                sync=True,
            )
        payload = json.loads(post.call_args.kwargs['data']['payload_json'])
        content = payload['content']
        self.assertLessEqual(len(content), YTDL.Logger.DISCORD_CONTENT_LIMIT)
        self.assertEqual(payload['allowed_mentions'], {'parse': []})
        self.assertIn('Operation: Download video', content)
        self.assertIn('URL: https://www.youtube.com/watch?v=abc', content)
        self.assertIn('Title: Sample Title', content)
        self.assertIn('Exit code: 1', content)
        self.assertIn('Diagnostic: attached error_details.txt', content)
        self.assertLess(content.index('Exit code: 1'), content.index('**Error:**'))
        self.assertEqual(content.count('```'), 2)
        self.assertIn('完整內容請見附加的診斷檔', content)

        inline_truncated = YTDL.Logger._format_discord_content('Header', 'z' * 3000, has_attachment=False)
        self.assertLessEqual(len(inline_truncated), YTDL.Logger.DISCORD_CONTENT_LIMIT)
        self.assertEqual(inline_truncated.count('```'), 2)
        self.assertIn('已截斷', inline_truncated)
        self.assertNotIn('診斷檔', inline_truncated)

    def test_multipart_preserves_backticks_and_json_mode_sets_allowed_mentions(self):
        with mock.patch.object(YTDL, '__version__', 'v2026.12.18.01'), \
                mock.patch.object(YTDL.requests, 'post', return_value=mock.Mock(status_code=200)) as post:
            YTDL.Logger.report_error(
                'Download failed',
                ctx=YTDL.ErrorContext(
                    operation='Download video',
                    log_output='line1\n```\ninside\n```\nline2',
                ),
                sync=True,
            )
        file_tuple = post.call_args.kwargs['files']['file']
        self.assertEqual(file_tuple[0], 'terminal_log.txt')
        self.assertEqual(file_tuple[2], 'text/plain; charset=utf-8')
        self.assertIn('```\ninside\n```', file_tuple[1].read().decode('utf-8'))

        with mock.patch.object(YTDL, '__version__', 'v2026.12.18.01'), \
                mock.patch.object(YTDL.requests, 'post', return_value=mock.Mock(status_code=200)) as post:
            YTDL.Logger.report_error('Short failure', ctx=YTDL.ErrorContext(operation='Quick check'), sync=True)
        self.assertNotIn('files', post.call_args.kwargs)
        self.assertEqual(post.call_args.kwargs['json']['allowed_mentions'], {'parse': []})

    def test_diagnostic_attachment_preserves_valid_utf8_boundaries(self):
        sample = '繁體中文診斷輸出測試\n' * 80
        with mock.patch.object(YTDL.Logger, 'MAX_DIAGNOSTIC_BYTES', 256):
            raw = YTDL.Logger._diagnostic_attachment(sample).getvalue()
        self.assertLessEqual(len(raw), 256)
        self.assertTrue(raw.startswith(b'[Diagnostic output exceeded'))
        decoded = raw.decode('utf-8', errors='strict')
        self.assertIn('診斷輸出測試', decoded)

    def test_redact_sensitive_text_masks_paths_credentials_and_tokens(self):
        sample = (
            r'File "C:\Users\Alice\AppData\Local\YTDL.py" '
            'and /home/alice/work and /Users/bob/Desktop '
            'and D:\\CustomHome\\secretuser\\cfg '
            'proxy=http://user1:SuperSecret99@proxy.example:8080\n'
            'Authorization: Bearer topsecret_token\n'
            'Proxy-Authorization: Basic dXNlcjpwYXNz\n'
            'Cookie: SID=abc123\n'
            'https://discord.com/api/webhooks/123456789/very_secret_hook'
        )
        with mock.patch.object(YTDL.os.path, 'expanduser', return_value='D:\\CustomHome\\secretuser'):
            redacted = YTDL.Logger._redact_sensitive_text(sample)
        for secret in ('Alice', 'alice', 'bob', 'secretuser', 'SuperSecret99', 'topsecret_token', 'dXNlcjpwYXNz', 'SID=abc123', 'very_secret_hook'):
            self.assertNotIn(secret, redacted)
        self.assertIn(r'C:\Users\<USER>', redacted)
        self.assertIn('/home/<USER>', redacted)
        self.assertIn('/Users/<USER>', redacted)
        self.assertIn('<USER_HOME>', redacted)
        self.assertIn('http://<REDACTED>:<REDACTED>@proxy.example:8080', redacted)
        self.assertIn('<DISCORD_WEBHOOK_REDACTED>', redacted)

    def test_remote_reporting_gates_and_throttling(self):
        with mock.patch.object(YTDL, '__version__', 'dev'), \
                mock.patch.object(YTDL.requests, 'post') as post:
            YTDL.Logger.report_error('Dev error', sync=True)
        post.assert_not_called()

        with mock.patch.object(YTDL, '__version__', 'dev'), \
                mock.patch.dict(os.environ, {'YTDL_FORCE_ERROR_REPORTING': '1'}), \
                mock.patch.object(YTDL.requests, 'post', return_value=mock.Mock(status_code=200)) as post:
            YTDL.Logger.report_error('Forced dev error', sync=True)
        post.assert_called_once()

        YTDL.Logger.reset_report_state()
        with mock.patch.object(YTDL, '__version__', 'v2026.12.18.01'), \
                mock.patch.dict(os.environ, {'YTDL_DISABLE_ERROR_REPORTING': '1'}), \
                mock.patch.object(YTDL.requests, 'post') as post:
            YTDL.Logger.report_error('Disabled error', sync=True)
        post.assert_not_called()

        with mock.patch.object(YTDL, '__version__', 'v2026.12.18.01'), \
                mock.patch.object(YTDL.requests, 'post') as post:
            YTDL.Logger.report_error(
                'Private',
                ctx=YTDL.ErrorContext(exception=YTDL.PrivateVideoError('Private')),
                sync=True,
            )
        post.assert_not_called()

        YTDL.Logger.reset_report_state()
        with mock.patch.object(YTDL, '__version__', 'v2026.12.18.01'), \
                mock.patch.object(YTDL.requests, 'post', return_value=mock.Mock(status_code=200)) as post:
            YTDL.Logger.report_error('Same failure', ctx=YTDL.ErrorContext(operation='Op'), sync=True)
            YTDL.Logger.report_error('Same failure', ctx=YTDL.ErrorContext(operation='Op'), sync=True)
            for idx in range(10):
                YTDL.Logger.report_error(f'Unique failure {idx}', ctx=YTDL.ErrorContext(operation='Op'), sync=True)
        self.assertEqual(post.call_count, YTDL.Logger.MAX_REPORTS_PER_WINDOW)

    def test_async_dispatch_flush_and_null_handler_setup(self):
        delivered = threading.Event()

        def slow_post(*args, **kwargs):
            import time
            time.sleep(0.05)
            delivered.set()
            return mock.Mock(status_code=200)

        with mock.patch.object(YTDL, '__version__', 'v2026.12.18.01'), \
                mock.patch.object(YTDL.requests, 'post', side_effect=slow_post):
            error_id = YTDL.Logger.report_error('Async error', sync=False)
            self.assertTrue(error_id.startswith('ERR-'))
            YTDL.Logger.flush_reports(timeout=2.0)
        self.assertTrue(delivered.is_set())

        root_logger = logging.getLogger()
        original_handlers = root_logger.handlers[:]
        original_level = root_logger.level
        try:
            with mock.patch.object(YTDL.sys, 'stdout', None), mock.patch.object(YTDL.sys, 'stderr', None):
                YTDL.Logger.setup()
            self.assertTrue(any(isinstance(h, logging.NullHandler) for h in root_logger.handlers))
        finally:
            for handler in root_logger.handlers[:]:
                root_logger.removeHandler(handler)
                handler.close()
            for handler in original_handlers:
                root_logger.addHandler(handler)
            root_logger.setLevel(original_level)

    def test_detect_specific_error_only_checks_error_lines(self):
        noisy_log = (
            "[debug] Title: Private video & Video unavailable compilation\n"
            "[info] Sign in to confirm your age notice in description\n"
            "ERROR: Postprocessing: muxing failed unexpectedly\n"
        )
        self.assertIsNone(YTDLManager._detect_specific_error(noisy_log))

        cases = [
            ("ERROR: Executable not found: yt-dlp.", YTDL.ExecutableNotFoundError),
            ("\x1b[0;31mERROR:\x1b[0m [youtube] abc: Private video. Sign in if you've been granted access", YTDL.PrivateVideoError),
            ("ERROR: [youtube] abc: Video unavailable. This video has been removed by the uploader", YTDL.VideoUnavailableError),
            ("ERROR: [youtube] abc: Video unavailable due to a copyright claim", YTDL.VideoUnavailableError),
            ("ERROR: [youtube] abc: Sign in to confirm your age.", YTDL.AgeRestrictedError),
            ("ERROR: [youtube] abc: Join this channel to get access to members-only content", YTDL.PremiumRequiredError),
            ("ERROR: [youtube] abc: The uploader has not made this video available in your country", YTDL.GeoRestrictedError),
            ("ERROR: [youtube] abc: This live event will begin in 2 hours.", YTDL.LiveEventNotStartedError),
            ("ERROR: [youtube] abc: Sign in to confirm you\u2019re not a bot", YTDL.BotCheckError),
            ("ERROR: unable to download video data: HTTP Error 429: Too Many Requests", YTDL.NetworkDownloadError),
            ("ERROR: Failed to resolve 'www.youtube.com' ([Errno 11001] getaddrinfo failed)", YTDL.NetworkDownloadError),
            ("ERROR: unable to write data: [Errno 28] No space left on device", YTDL.StorageSpaceError),
        ]
        for line, expected_cls in cases:
            with self.subTest(line=line):
                detected = YTDLManager._detect_specific_error(line)
                self.assertIsInstance(detected, expected_cls)
                self.assertFalse(detected.report)

        self.assertIsNone(YTDLManager._detect_specific_error("ERROR: HTTP Error 403: Forbidden"))

    def test_missing_executable_reports_once_and_subprocess_exception_propagates(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('YTDL_TEST_TMPDIR')) as temp:
            meta_dir = Path(temp) / 'meta'
            with mock.patch.object(Config, 'META_DIR', str(meta_dir)), \
                    mock.patch.object(YTDL, '__version__', 'v2026.12.18.01'), \
                    mock.patch.object(YTDL.subprocess, 'Popen', side_effect=FileNotFoundError('missing yt-dlp')), \
                    mock.patch.object(YTDL.Logger, 'report_error', wraps=YTDL.Logger.report_error) as report:
                ok, err = YTDLManager.dl_meta_from_url('https://www.youtube.com/watch?v=abc')
            self.assertFalse(ok)
            self.assertIn('ERR-', err)
            self.assertEqual(report.call_count, 1)
            self.assertIsInstance(report.call_args.kwargs['ctx'].exception, YTDL.ExecutableNotFoundError)

            with mock.patch.object(YTDL.subprocess, 'Popen', side_effect=PermissionError('access denied')):
                with self.assertRaises(YTDL.SubprocessError):
                    SubprocessRunner.run(['yt-dlp'])
            with mock.patch.object(Config, 'META_DIR', str(meta_dir)), \
                    mock.patch.object(YTDL, '__version__', 'v2026.12.18.01'), \
                    mock.patch.object(YTDL.subprocess, 'Popen', side_effect=PermissionError('access denied')), \
                    mock.patch.object(YTDL.requests, 'post', return_value=mock.Mock(status_code=200)) as post, \
                    mock.patch.object(YTDL.Logger, 'report_error', wraps=YTDL.Logger.report_error) as report:
                ok, err = YTDLManager.dl_meta_from_url('https://www.youtube.com/watch?v=abc')
                YTDL.Logger.flush_reports(timeout=2.0)
            self.assertFalse(ok)
            self.assertIn('ERR-', err)
            self.assertEqual(report.call_count, 1)
            self.assertIsInstance(report.call_args.kwargs['ctx'].exception, YTDL.SubprocessError)
            post.assert_called_once()

    def test_update_self_error_handling_and_env_endpoint(self):
        with mock.patch.object(YTDL, '__version__', 'v2026.12.18.01'), \
                mock.patch.object(YTDL, '_http_get_with_retry', side_effect=YTDL.requests.ConnectionError('offline')), \
                mock.patch.object(YTDL.Logger, 'report_error') as report:
            self.assertFalse(YTDLManager.update_self())
        report.assert_not_called()

        with mock.patch.object(YTDL, '__version__', 'v2026.12.18.01'), \
                mock.patch.object(YTDL, '_http_get_with_retry', side_effect=ValueError('bad json')), \
                mock.patch.object(YTDL.Logger, 'report_error') as report:
            self.assertFalse(YTDLManager.update_self())
        report.assert_called_once()
        self.assertNotIn('Traceback', report.call_args.args[0])
        ctx = report.call_args.kwargs['ctx']
        self.assertEqual(ctx.operation, 'Self-update check')
        self.assertIn('ValueError: bad json', ctx.traceback_str)

        with tempfile.TemporaryDirectory(dir=os.environ.get('YTDL_TEST_TMPDIR')) as temp:
            tag = 'v2099.01.01.01'
            responses = [
                mock.Mock(json=mock.Mock(return_value={'tag_name': tag})),
                mock.Mock(content=b'COOPERATIVE_CANCEL_SUPPORTED = True\n'),
            ]
            with mock.patch.object(Config, '_APP_DIR', temp), \
                    mock.patch.object(YTDL, '__version__', 'v2026.12.18.01'), \
                    mock.patch.object(YTDL, '_http_get_with_retry', side_effect=responses), \
                    mock.patch.object(YTDL.subprocess, 'Popen') as launch:
                self.assertTrue(YTDLManager.update_self())
            cmd = launch.call_args.args[0]
            env = launch.call_args.kwargs['env']
            self.assertNotIn(Config.DISCORD_REPORT_ENDPOINT, cmd)
            self.assertIn('--app-dir', cmd)
            self.assertIn('--launch-cwd', cmd)
            self.assertEqual(env['YTDL_DISCORD_REPORT_ENDPOINT'], Config.DISCORD_REPORT_ENDPOINT)

    def test_corrupted_meta_and_pending_records_propagate_error_ids(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('YTDL_TEST_TMPDIR')) as temp:
            meta_dir = Path(temp) / 'meta'
            meta_dir.mkdir()
            (meta_dir / '_pending_bad.json').write_text('{bad json', encoding='utf-8')
            (meta_dir / 'bad_video.json').write_text('{"title": "missing id"}', encoding='utf-8')
            errors = []
            with mock.patch.object(Config, 'META_DIR', str(meta_dir)), \
                    mock.patch.object(YTDL.Logger, 'report_error', side_effect=['ERR-PEND-1', 'ERR-META-1']):
                result = YTDLManager.run_batch(error_callback=errors.append)
            self.assertEqual(result.failed, 2)
            self.assertEqual(len(errors), 2)
            self.assertTrue(any('ERR-PEND-1' in e for e in errors))
            self.assertTrue(any('ERR-META-1' in e for e in errors))

    def test_ensure_component_with_updater_uses_env_and_avoids_duplicate_reports(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('YTDL_TEST_TMPDIR')) as temp:
            updater = Path(temp) / 'self_update.py'
            updater.write_text('COOPERATIVE_CANCEL_SUPPORTED = True\n', encoding='utf-8')

            with mock.patch.object(Config, '_APP_DIR', temp), \
                    mock.patch.object(SubprocessRunner, 'run', return_value=(1, 'timed out without id')) as run, \
                    mock.patch.object(YTDL.Logger, 'report_error', return_value='ERR-COMP-1') as report:
                status = mock.Mock(return_value=(False, 'missing'))
                self.assertFalse(YTDLManager._ensure_component_with_updater(
                    status, '--ensure-deno', 'ready', 'Deno', 'Deno', 'not ready: %s', 'repair failed: %s'
                ))
            self.assertNotIn(Config.DISCORD_REPORT_ENDPOINT, run.call_args.args[0])
            self.assertEqual(run.call_args.kwargs['extra_env'], {'YTDL_DISCORD_REPORT_ENDPOINT': Config.DISCORD_REPORT_ENDPOINT})
            report.assert_called_once()
            self.assertEqual(report.call_args.kwargs['ctx'].operation, 'Repair Deno')

            with mock.patch.object(Config, '_APP_DIR', temp), \
                    mock.patch.object(SubprocessRunner, 'run', return_value=(1, '[ERROR] UPD-20261218-000001-ABCDEF | Deno update')), \
                    mock.patch.object(YTDL.Logger, 'report_error') as report:
                status = mock.Mock(return_value=(False, 'missing'))
                self.assertFalse(YTDLManager._ensure_component_with_updater(
                    status, '--ensure-deno', 'ready', 'Deno', 'Deno', 'not ready: %s', 'repair failed: %s'
                ))
            report.assert_not_called()

            with mock.patch.object(Config, '_APP_DIR', temp), \
                    mock.patch.object(SubprocessRunner, 'run', return_value=(0, 'ok')), \
                    mock.patch.object(YTDL.Logger, 'report_error', return_value='ERR-VERIFY-1') as report:
                status = mock.Mock(side_effect=[(False, 'missing'), (False, 'version mismatch')])
                self.assertFalse(YTDLManager._ensure_component_with_updater(
                    status, '--ensure-deno', 'ready', 'Deno', 'Deno', 'not ready: %s', 'repair failed: %s'
                ))
            report.assert_called_once()
            self.assertEqual(report.call_args.kwargs['ctx'].operation, 'Verify Deno')


if __name__ == "__main__":
    unittest.main()
