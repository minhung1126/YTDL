import sys
sys.dont_write_bytecode = True
import unittest
import io
import json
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
               "u._begin_transaction(); print('commit-started',flush=True)"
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


if __name__ == "__main__":
    unittest.main()
