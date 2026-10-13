import sys
sys.dont_write_bytecode = True
import os
os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
import json
import ast
import shutil
import subprocess
import re
import threading
from urllib.parse import parse_qs, urlparse
import traceback
import platform
import ctypes
import hashlib
import logging
import io
import time
import tempfile
from datetime import datetime, timezone
from uuid import uuid4
from typing import Any, Tuple, List, Optional, Dict, Callable
from dataclasses import dataclass, field
from collections import deque

# --- App Versioning ---
__version__ = "v2026.10.13.02"
if os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), '.gitignore')):
    __version__ = "dev"
# ----------------------

class DependencyManager:
    @staticmethod
    def check_and_install(package_name: str, import_name: Optional[str] = None,
                          cancel_event: Optional[threading.Event] = None):
        """Checks if a package is installed, if not, installs it."""
        if import_name is None:
            import_name = package_name
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError('Dependency installation cancelled.')
        try:
            __import__(import_name)
        except ImportError:
            print(f"Installing missing dependency: {package_name}...")
            subprocess.run([sys.executable, "-B", "-m", "pip", "install", "--no-compile", package_name],
                           check=True, stdin=subprocess.DEVNULL, timeout=120)
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError('Dependency installation cancelled.')
            print(f"{package_name} installed successfully.")
            # Re-import to ensure it's available in the current session if needed by caller
            # (Though usually caller does the import after calling this)

# Initial dependency check
DependencyManager.check_and_install("requests")
import requests

def _http_get_with_retry(url, max_retries=3, cancel_event=None, **kwargs):
    """GET request with exponential backoff retry."""
    last_exc = None
    for attempt in range(max_retries):
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError('Maintenance cancelled.')
        try:
            resp = requests.get(url, **kwargs)
            resp.raise_for_status()
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError('Maintenance cancelled.')
            return resp
        except requests.RequestException as e:
            last_exc = e
            if attempt < max_retries - 1:
                if cancel_event is not None:
                    if cancel_event.wait(2 ** attempt):
                        raise InterruptedError('Maintenance cancelled.')
                else:
                    time.sleep(2 ** attempt)
    raise last_exc

class Config:
    # yt-dlp Versioning
    YT_DLP_VERSION_CHANNEL = "nightly"
    # YT_DLP_VERSION_TAG is no longer used; always checks latest nightly
    
    # Deno Versioning
    DENO_VERSION = "2.9.3"

    # FFmpeg configuration. The upstream project distributes a rolling
    # "latest" archive, so this is the oldest build date verified to work
    # with this application rather than an upstream release tag.
    FFMPEG_MIN_BUILD_DATE = "20260712"
    
    _yt_dlp_path = shutil.which('yt-dlp')
    _yt_dlp_dir = os.path.dirname(_yt_dlp_path) if _yt_dlp_path else None
    
    # Try to find ffmpeg/ffprobe next to yt-dlp first. Missing files are
    # repaired at startup through self_update.py; do not fall back to PATH.
    FFMPEG_BINARY = (
        os.path.join(_yt_dlp_dir, "yt-dlp-ffmpeg.exe")
        if _yt_dlp_dir and os.path.isfile(os.path.join(_yt_dlp_dir, "yt-dlp-ffmpeg.exe"))
        else None
    )
    @classmethod
    def get_ffmpeg_paths(cls) -> Dict[str, str]:
        """Return the portable FFmpeg and FFprobe locations next to yt-dlp."""
        target_dir = cls.get_yt_dlp_dir()
        return {
            "ffmpeg": os.path.join(target_dir, "yt-dlp-ffmpeg.exe"),
            "ffprobe": os.path.join(target_dir, "yt-dlp-ffprobe.exe"),
        }

    @classmethod
    def refresh_ffmpeg_binaries(cls) -> bool:
        """Refresh the portable FFmpeg path after an FFmpeg repair or update."""
        paths = cls.get_ffmpeg_paths()
        cls.FFMPEG_BINARY = paths["ffmpeg"] if os.path.isfile(paths["ffmpeg"]) else None
        return bool(cls.FFMPEG_BINARY)

    @classmethod
    def ffmpeg_status(cls) -> Tuple[bool, str]:
        """Check that both portable tools run and meet the verified build date."""
        paths = cls.get_ffmpeg_paths()
        missing = [name for name, path in paths.items() if not os.path.isfile(path)]
        if missing:
            return False, f"Missing portable {', '.join(missing)}: " + ", ".join(
                paths[name] for name in missing
            )

        if not re.fullmatch(r"\d{8}", cls.FFMPEG_MIN_BUILD_DATE):
            return False, "Invalid FFMPEG_MIN_BUILD_DATE configuration"
        try:
            datetime.strptime(cls.FFMPEG_MIN_BUILD_DATE, "%Y%m%d")
        except ValueError:
            return False, "Invalid FFMPEG_MIN_BUILD_DATE calendar date"
        minimum_build_date = int(cls.FFMPEG_MIN_BUILD_DATE)

        for name, path in paths.items():
            try:
                result = subprocess.run(
                    [path, "-version"],
                    check=False,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                )
            except (OSError, subprocess.SubprocessError) as e:
                return False, f"Unable to run portable {name}: {e}"

            match = re.search(r"--extra-version=(\d{8})", result.stdout)
            if result.returncode != 0 or not match:
                return False, f"Unable to read portable {name} build date"
            build_date = int(match.group(1))
            if build_date < minimum_build_date:
                return False, (
                    f"Portable {name} build is too old: {build_date} "
                    f"< required {minimum_build_date}"
                )

        return True, f"ready (build date >= {minimum_build_date})"

    # Public Discord relay endpoint. The Discord credential is kept only as a
    # Secret in the server-side Worker, so the client never contains it.
    DISCORD_REPORT_ENDPOINT = "https://webhook.ymin.io/discord"

    # Paths and Environment
    _APP_DIR = os.path.dirname(os.path.abspath(sys.executable)) if getattr(sys, 'frozen', False) else os.path.dirname(os.path.abspath(__file__))
    META_DIR = os.path.join(_APP_DIR, 'meta')
    EXECUTABLE = 'yt-dlp'
    CONCURRENT_FRAGMENTS = "8"  # String: passed directly as CLI args to yt-dlp
    PROGRESS_BAR_SECONDS = "2"  # String: passed directly as CLI args to yt-dlp
    SUBPROCESS_HEARTBEAT_SECONDS = 60
    MAX_SUBPROCESS_LOG_BYTES = 8 * 1024 * 1024
    UPDATE_TIMEOUT_SECONDS = 120
    COMPONENT_TIMEOUT_SECONDS = 900
    COOPERATIVE_CANCEL_GRACE_SECONDS = 15
    MAINTENANCE_LOCK_TIMEOUT_SECONDS = 60
    _deno_status_cache = None
    _deno_status_lock = threading.Lock()

    # Supported YouTube URL families.  Keep this list structural rather than
    # accepting arbitrary paths below a YouTube hostname.
    _YOUTUBE_WEB_HOSTS = frozenset({
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
    })
    _YOUTUBE_MUSIC_HOSTS = frozenset({"music.youtube.com"})
    _YOUTUBE_NOCOOKIE_HOSTS = frozenset({
        "youtube-nocookie.com",
        "www.youtube-nocookie.com",
    })
    _YOUTUBE_CHANNEL_TABS = frozenset({
        "featured",
        "videos",
        "shorts",
        "streams",
        "live",
        "playlists",
        "community",
    })
    _YOUTUBE_URL_CANDIDATE_RE = re.compile(
        r"""(?ix)
        (?<![\w.-])
        (?:https?://)?
        (?:
            (?:www\.)?youtu\.be
            |(?:www\.|m\.)?youtube\.com
            |music\.youtube\.com
            |(?:www\.)?youtube-nocookie\.com
        )
        [^\s<>\"']*
        """
    )

    @staticmethod
    def _youtube_url_kind(url: str) -> Optional[str]:
        """Classify a supported YouTube URL as video, playlist, or channel."""
        if not url or not url.strip():
            return None

        candidate = url.strip()
        if "://" not in candidate:
            candidate = f"https://{candidate}"
        parsed = urlparse(candidate)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return None

        host = parsed.hostname.lower()
        path_parts = tuple(part for part in parsed.path.split("/") if part)
        query = parse_qs(parsed.query)

        if host in {"youtu.be", "www.youtu.be"}:
            return "video" if len(path_parts) == 1 else None

        if host in Config._YOUTUBE_NOCOOKIE_HOSTS:
            return "video" if len(path_parts) == 2 and path_parts[0] == "embed" else None

        if host in Config._YOUTUBE_MUSIC_HOSTS:
            if path_parts == ("watch",) and query.get("v"):
                return "video"
            if path_parts == ("playlist",) and query.get("list"):
                return "playlist"
            return None

        if host not in Config._YOUTUBE_WEB_HOSTS:
            return None

        if path_parts == ("watch",) and query.get("v"):
            return "video"
        if len(path_parts) == 2 and path_parts[0] in {"embed", "v", "shorts", "live", "clip"}:
            return "video"
        if path_parts == ("playlist",) and query.get("list"):
            return "playlist"

        if len(path_parts) >= 2 and path_parts[0] in {"channel", "c", "user"}:
            if len(path_parts) == 2:
                return "channel"
            if len(path_parts) == 3 and path_parts[2] in Config._YOUTUBE_CHANNEL_TABS:
                return "channel"
        if path_parts and path_parts[0].startswith("@"):
            if len(path_parts) == 1:
                return "channel"
            if len(path_parts) == 2 and path_parts[1] in Config._YOUTUBE_CHANNEL_TABS:
                return "channel"

        return None

    @staticmethod
    def is_youtube_url(url: str) -> bool:
        return Config._youtube_url_kind(url) is not None

    @classmethod
    def extract_youtube_urls(cls, text: str) -> List[str]:
        """Extract supported YouTube URLs from arbitrary clipboard text."""
        if not isinstance(text, str):
            return []

        urls = []
        for candidate in cls._YOUTUBE_URL_CANDIDATE_RE.findall(text):
            # Common surrounding prose punctuation is not part of a URL.
            url = candidate.rstrip(".,;:!?)]}")
            if cls.is_youtube_url(url):
                urls.append(url)
        return urls

    @staticmethod
    def is_playlist_or_channel_url(url: str) -> bool:
        """Check if a URL points to a playlist or channel."""
        return Config._youtube_url_kind(url) in {"playlist", "channel"}

    @classmethod
    def get_yt_dlp_dir(cls) -> str:
        """Return the directory that owns the portable yt-dlp dependencies."""
        yt_dlp_path = shutil.which(cls.EXECUTABLE)
        if yt_dlp_path:
            return os.path.dirname(os.path.abspath(yt_dlp_path))
        return cls._APP_DIR

    @classmethod
    def get_deno_path(cls) -> str:
        """Return the portable Deno executable installed next to yt-dlp."""
        return os.path.join(cls.get_yt_dlp_dir(), "deno.exe")

    @classmethod
    def invalidate_deno_status(cls):
        with cls._deno_status_lock:
            cls._deno_status_cache = None

    @classmethod
    def deno_status(cls) -> Tuple[bool, str]:
        """Cache a checked runtime until its file identity or pin changes."""
        path = cls.get_deno_path()
        try:
            stat = os.stat(path)
            key = (path, cls.DENO_VERSION, stat.st_mtime_ns, stat.st_size)
        except OSError:
            key = (path, cls.DENO_VERSION, None, None)
        with cls._deno_status_lock:
            if cls._deno_status_cache and cls._deno_status_cache[0] == key:
                return cls._deno_status_cache[1]
            status = cls._check_deno_status()
            cls._deno_status_cache = (key, status)
            return status

    @classmethod
    def _check_deno_status(cls) -> Tuple[bool, str]:
        """Check that the pinned portable Deno runtime can be used by yt-dlp."""
        deno_path = cls.get_deno_path()
        if not os.path.isfile(deno_path):
            return False, f"Missing portable Deno: {deno_path}"
        try:
            result = subprocess.run(
                [deno_path, "--version"],
                check=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError) as e:
            return False, f"Unable to run portable Deno: {e}"
        match = re.search(r"^deno\s+(\S+)", result.stdout, re.MULTILINE)
        if result.returncode != 0 or not match:
            return False, "Unable to read portable Deno version"
        if match.group(1) != cls.DENO_VERSION:
            return False, (
                "Portable Deno version mismatch: "
                f"expected {cls.DENO_VERSION}, got {match.group(1)}"
            )
        return True, "ready"

    @classmethod
    def get_youtube_js_runtime_args(cls) -> Tuple[List[str], str]:
        """Return yt-dlp's portable Deno runtime option for YouTube JS challenges."""
        ready, reason = cls.deno_status()
        if not ready:
            return [], reason
        return ["--js-runtimes", f"deno:{cls.get_deno_path()}"], "ready"

class YTDLError(Exception):
    """Base class for YTDL exceptions."""
    report = True
    reason_title_zh_tw = "發生未知的錯誤"

class DownloadError(YTDLError):
    """Raised when download or metadata fetching fails."""
    reason_title_zh_tw = "下載或獲取詮釋資料失敗"

class PrivateVideoError(DownloadError):
    """Raised when video is private."""
    report = False
    reason_title_zh_tw = "私人影片，無法下載"

class VideoUnavailableError(DownloadError):
    """Raised when video is 404/deleted."""
    report = False
    reason_title_zh_tw = "影片已遭刪除或無法存取"

class AgeRestrictedError(DownloadError):
    """Raised when video requires age verification."""
    report = False
    reason_title_zh_tw = "影片有年齡限制，無法下載"

class PremiumRequiredError(DownloadError):
    """Raised when video requires membership."""
    report = False
    reason_title_zh_tw = "此為會員專屬影片，無法下載"

class MetadataError(YTDLError):
    """Raised when metadata file operations fail."""
    reason_title_zh_tw = "讀取或寫入影片資訊操作失敗"

class QueueBusyError(MetadataError):
    """Raised when another YTDL instance owns this installation's queue."""
    report = False
    reason_title_zh_tw = "已有另一個下載器正在使用此佇列"

class UpdateError(YTDLError):
    """Raised when self-update fails."""
    reason_title_zh_tw = "程式自動更新失敗"

class SubprocessError(YTDLError):
    """Raised when a subprocess execution fails unexpectedly."""
    reason_title_zh_tw = "外部程式執行失敗"

class DownloadQueueLock:
    """A process-wide Windows mutex for the queue owned by one app directory."""
    _ERROR_ALREADY_EXISTS = 183

    def __init__(self, app_dir: str, scope: str = 'queue'):
        normalized_dir = os.path.normcase(os.path.abspath(app_dir))
        app_id = hashlib.sha256(normalized_dir.encode("utf-8")).hexdigest()[:24]
        self._name = f"Local\\YTDL-{scope}-{app_id}"
        self._handle = None

    def acquire(self) -> None:
        if platform.system() != "Windows":
            raise QueueBusyError("Download queue locking is only implemented for Windows.")

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p)
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
        kernel32.CloseHandle.restype = ctypes.c_bool
        handle = kernel32.CreateMutexW(None, False, self._name)
        if not handle:
            raise QueueBusyError(f"Unable to create the download queue lock (Win32 error {ctypes.get_last_error()}).")
        if ctypes.get_last_error() == self._ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            raise QueueBusyError("Another YTDL window or command-line session is already using this download queue.")
        self._handle = handle

    def release(self) -> None:
        if self._handle is None:
            return
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
            kernel32.CloseHandle.restype = ctypes.c_bool
            kernel32.CloseHandle(self._handle)
        finally:
            self._handle = None

@dataclass
class ErrorContext:
    """Standardized error context for Logger.report_error."""
    operation: str = ""
    url: str = ""
    title: str = ""
    traceback_str: str = ""
    log_output: str = ""
    exception: Optional[Exception] = None
    extra: Dict[str, str] = field(default_factory=dict)

@dataclass
class BatchResult:
    successful: int = 0
    failed: int = 0
    remaining: int = 0
    cancelled: bool = False

class Logger:
    DISCORD_CONTENT_LIMIT = 1900
    MAX_DIAGNOSTIC_BYTES = 8 * 1024 * 1024

    @staticmethod
    def setup():
        log_formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
        logger = logging.getLogger()
        logger.setLevel(logging.INFO)

        # Clear existing handlers to avoid duplicates if setup is called multiple times
        if logger.hasHandlers():
            for handler in logger.handlers[:]:
                logger.removeHandler(handler)
                handler.close()

        # A .py file can be associated with pythonw.exe on Windows. In that
        # case both standard streams are None, so console logging must be
        # optional rather than preventing the background download worker from
        # starting.
        console_stream = sys.stdout or sys.stderr
        if console_stream is not None:
            console_handler = logging.StreamHandler(console_stream)
            console_handler.setFormatter(log_formatter)
            logger.addHandler(console_handler)

    @staticmethod
    def _get_system_info() -> str:
        """Return diagnostic details that do not identify the user's machine."""
        return f"OS: {platform.system()} {platform.release()} | App version: {__version__}"

    @staticmethod
    def _new_error_id() -> str:
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        return f"ERR-{timestamp}-{uuid4().hex[:6].upper()}"

    @staticmethod
    def _truncate_for_discord(value: str) -> str:
        if len(value) <= Logger.DISCORD_CONTENT_LIMIT:
            return value
        suffix = "\n…訊息過長，完整內容請見附加的診斷檔。"
        return value[:Logger.DISCORD_CONTENT_LIMIT - len(suffix)] + suffix

    @staticmethod
    def _diagnostic_attachment(log_content: str) -> io.BytesIO:
        """Keep an upload within the original Discord attachment limit."""
        content_bytes = log_content.encode("utf-8")
        if len(content_bytes) <= Logger.MAX_DIAGNOSTIC_BYTES:
            return io.BytesIO(content_bytes)
        marker = (
            b"[Diagnostic output exceeded 8 MiB; the beginning was omitted. "
            b"The remainder below is the most recent output.]\n\n"
        )
        return io.BytesIO(marker + content_bytes[-(Logger.MAX_DIAGNOSTIC_BYTES - len(marker)):])

    @staticmethod
    def _send_discord_report(payload: dict, log_content: Optional[str], log_label: Optional[str]):
        """Forward the original Discord JSON or multipart request through the relay."""
        if log_content:
            log_filename = f"{log_label.replace(' ', '_').lower()}.txt"
            log_stream = Logger._diagnostic_attachment(log_content)
            response = requests.post(
                Config.DISCORD_REPORT_ENDPOINT,
                data={"payload_json": json.dumps(payload)},
                files={"file": (log_filename, log_stream, "text/plain")},
                timeout=10,
            )
        else:
            response = requests.post(Config.DISCORD_REPORT_ENDPOINT, json=payload, timeout=10)
        response.raise_for_status()

    @staticmethod
    def report_error(message: str, ctx: Optional[ErrorContext] = None) -> str:
        """Log an error and return a short ID that links UI and Discord."""
        if ctx is None:
            ctx = ErrorContext()

        error_id = Logger._new_error_id()
        computer_info = Logger._get_system_info()
        error_type = type(ctx.exception).__name__ if ctx.exception else "Generic Error"

        # Determine log content for attachment
        log_content = None
        log_label = None
        if ctx.log_output:
            log_content = re.sub(r'```(.*?)\n|```', '', ctx.log_output, flags=re.DOTALL)
            log_label = "Terminal Log"
        elif ctx.traceback_str:
            log_content = ctx.traceback_str
            log_label = "Traceback"

        # Build a concise, actionable summary. Full subprocess output or a
        # traceback is attached separately so Discord's content limit cannot
        # hide the useful fields.
        context_lines = []
        if ctx.operation:
            context_lines.append(f"Operation: {ctx.operation}")
        if log_label and log_content:
            context_lines.append(f"Diagnostic: attached {log_label.replace(' ', '_').lower()}.txt")
        if ctx.url:
            context_lines.append(f"URL: {ctx.url}")
        if ctx.title:
            context_lines.append(f"Title: {ctx.title}")
        for key, value in ctx.extra.items():
            context_lines.append(f"{key}: {value}")
        context_message = "\n".join(context_lines)

        # Local log
        logging.error(
            "[%s] An error occurred (%s):\n%s\n%s%s",
            error_id,
            error_type,
            computer_info,
            f"{context_message}\n" if context_message else "",
            message,
        )
        if log_content:
            logging.error("[%s] --- Full %s ---\n%s", error_id, log_label, log_content)

        # Discord notification through the relay. Expected user-facing
        # failures are intentionally kept local to avoid flooding the channel.
        should_report_discord = True
        if isinstance(ctx.exception, YTDLError) and not ctx.exception.report:
            should_report_discord = False

        if should_report_discord and Config.DISCORD_REPORT_ENDPOINT:
            try:
                final_report = (
                    f"🚨 **YTDL Error Report** `{error_id}`\n"
                    f"**Type:** `{error_type}`\n"
                    f"**Environment:** {computer_info}\n"
                    f"**Error:**\n```\n{message}\n```\n"
                    f"{context_message}"
                )
                Logger._send_discord_report(
                    {"content": Logger._truncate_for_discord(final_report)}, log_content, log_label
                )
            except Exception as e:
                logging.critical("[%s] Failed to send error report to Discord relay: %s", error_id, e)

        return error_id

class SubprocessRunner:
    @staticmethod
    def _terminate_process_tree(process: subprocess.Popen) -> None:
        """Terminate yt-dlp and its FFmpeg children after a user cancellation."""
        if process.poll() is not None:
            return
        try:
            if platform.system() == "Windows":
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    check=False,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                )
            else:
                process.terminate()
        except (OSError, subprocess.SubprocessError):
            try:
                process.terminate()
            except OSError:
                pass
        if process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass

    @staticmethod
    def run(
        args: list,
        context: dict = None,
        cancel_event: Optional[threading.Event] = None,
        timeout: Optional[float] = None,
        cwd: Optional[str] = None,
        cooperative_cancel: bool = False,
    ) -> Tuple[int, str]:
        if context is None:
            context = {}
        process = None
        try:
            # stdin must not be inherited from a GUI/worker process. yt-dlp
            # launches FFmpeg for post-processing, and FFmpeg may otherwise
            # wait on an inherited console input handle.
            child_env = os.environ.copy()
            child_env['PYTHONDONTWRITEBYTECODE'] = '1'
            if cooperative_cancel:
                child_env['YTDL_COOPERATIVE_CANCEL'] = '1'
            process = subprocess.Popen(
                args,
                stdin=subprocess.PIPE if cooperative_cancel else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding='utf-8',
                errors='ignore',
                bufsize=1,
                cwd=cwd,
                env=child_env,
            )
            started_at = time.monotonic()
            last_output_at = started_at
            last_output_line = ""
            output_lock = threading.Lock()
            input_lock = threading.Lock()
            cancellation_requested = False
            cancellation_requested_at = None
            commit_active = False
            logging.info(f"Started subprocess PID {process.pid}: {subprocess.list2cmdline(args)}")

            log_chunks = deque()
            log_bytes = 0
            log_truncated = False
            first_error = ''

            def send_control(command):
                with input_lock:
                    try:
                        process.stdin.write(command + '\n')
                        process.stdin.flush()
                    except (OSError, ValueError):
                        pass

            def stream_reader(stream, output_file):
                nonlocal last_output_at, last_output_line, log_bytes, log_truncated, first_error, commit_active
                for line in iter(lambda: stream.readline(65536), ''):
                    encoded = line.encode('utf-8')
                    control_reply = None
                    with output_lock:
                        last_output_at = time.monotonic()
                        last_output_line = line.strip()
                        clean_line = re.sub(r'\x1b\[[0-9;]*m', '', line).strip()
                        if not first_error and clean_line.startswith('ERROR:'):
                            first_error = clean_line
                        log_chunks.append(encoded)
                        log_bytes += len(encoded)
                        while log_bytes > Config.MAX_SUBPROCESS_LOG_BYTES and log_chunks:
                            removed = log_chunks.popleft()
                            log_bytes -= len(removed)
                            log_truncated = True
                        if cooperative_cancel and clean_line == 'YTDL_COMMIT_READY':
                            expired = timeout is not None and time.monotonic() - started_at >= timeout
                            if cancellation_requested or expired or (cancel_event is not None and cancel_event.is_set()):
                                control_reply = 'cancel'
                            else:
                                # Protect the commit before granting permission to the child.
                                commit_active = True
                                control_reply = 'commit'
                        elif cooperative_cancel and clean_line == 'YTDL_COMMIT_DONE':
                            commit_active = False
                    if control_reply:
                        send_control(control_reply)
                    if '[debug]' not in line and output_file is not None:
                        # Console output is best-effort. Never let an absent,
                        # disconnected, or legacy-encoded Windows console stop
                        # draining this pipe. A UnicodeEncodeError otherwise
                        # terminates this reader, fills the pipe, and makes
                        # yt-dlp/FFmpeg look frozen in a postprocessor.
                        try:
                            print(line.strip(), file=output_file)
                        except (AttributeError, OSError, ValueError, UnicodeEncodeError):
                            logging.debug("Subprocess console stream is unavailable; continuing to drain output.")
                stream.close()

            stdout_thread = threading.Thread(target=stream_reader, args=(process.stdout, sys.stdout), daemon=True)
            stderr_thread = threading.Thread(target=stream_reader, args=(process.stderr, sys.stderr), daemon=True)

            stdout_thread.start()
            stderr_thread.start()
            next_heartbeat_at = started_at + Config.SUBPROCESS_HEARTBEAT_SECONDS
            timed_out = False
            while process.poll() is None:
                expired = timeout is not None and time.monotonic() - started_at >= timeout
                if (expired or (cancel_event is not None and cancel_event.is_set())) and not cancellation_requested:
                    timed_out = expired
                    logging.info("Cancellation or timeout requested for subprocess PID %s.", process.pid)
                    if cooperative_cancel:
                        # The updater finishes or rolls back its transaction before exiting.
                        send_control('cancel')
                    else:
                        SubprocessRunner._terminate_process_tree(process)
                    cancellation_requested = True
                    cancellation_requested_at = time.monotonic()
                if cooperative_cancel and cancellation_requested_at is not None:
                    with output_lock:
                        safe_to_stop = not commit_active
                    if safe_to_stop and time.monotonic() - cancellation_requested_at >= Config.COOPERATIVE_CANCEL_GRACE_SECONDS:
                        logging.warning('Updater did not finish cancellation; stopping before a replacement transaction.')
                        SubprocessRunner._terminate_process_tree(process)
                time.sleep(0.25)
                now = time.monotonic()
                if now >= next_heartbeat_at:
                    with output_lock:
                        idle_seconds = max(0.0, now - last_output_at)
                        latest_line = last_output_line
                    # Routine progress is already visible in the console. Warn
                    # only after a full heartbeat interval without either pipe
                    # producing output; elapsed runtime alone is not a problem.
                    logging.log(
                        logging.WARNING if idle_seconds >= Config.SUBPROCESS_HEARTBEAT_SECONDS else logging.DEBUG,
                        "Subprocess heartbeat: PID %s is still running after %ss; "
                        "no output for %ss. Last output: %s",
                        process.pid,
                        int(now - started_at),
                        int(idle_seconds),
                        latest_line or "(none)",
                    )
                    next_heartbeat_at = now + Config.SUBPROCESS_HEARTBEAT_SECONDS

            stdout_thread.join()
            stderr_thread.join()

            if cooperative_cancel and process.stdin is not None:
                process.stdin.close()
            full_log = b''.join(log_chunks).decode('utf-8', errors='replace')
            if log_truncated:
                full_log = '[Earlier subprocess output omitted to bound diagnostic memory.]\n' + (
                    first_error + '\n' if first_error else ''
                ) + full_log
            if timed_out:
                full_log += '\nERROR: Subprocess exceeded its maintenance timeout.\n'
            logging.info(f"Subprocess PID {process.pid} exited with code {process.returncode} after {int(time.monotonic() - started_at)}s")
            return -1 if timed_out else process.returncode, full_log
        except KeyboardInterrupt:
            logging.warning("Process interrupted by user.")
            if process is not None:
                try:
                    if cooperative_cancel:
                        cancellation_requested = True
                        send_control('cancel')
                        requested_at = time.monotonic()
                        while process.poll() is None:
                            with output_lock:
                                safe_to_stop = not commit_active
                            if safe_to_stop and time.monotonic() - requested_at >= Config.COOPERATIVE_CANCEL_GRACE_SECONDS:
                                SubprocessRunner._terminate_process_tree(process)
                            time.sleep(0.1)
                    else:
                        SubprocessRunner._terminate_process_tree(process)
                        process.wait(timeout=5)
                except Exception:
                    pass
            raise
        except FileNotFoundError:
            error_msg = f"Executable not found: {args[0] if args else 'N/A'}. Ensure it is installed and in PATH."
            Logger.report_error(error_msg, ctx=ErrorContext(
                operation="Run external downloader", exception=SubprocessError(error_msg), extra=context))
            return -1, error_msg
        except Exception as e:
            if process is not None:
                SubprocessRunner._terminate_process_tree(process)
            Logger.report_error(f"An unexpected error occurred during subprocess execution.", ctx=ErrorContext(
                operation="Run external downloader", traceback_str=traceback.format_exc(), exception=SubprocessError(str(e)), extra=context))
            return -1, traceback.format_exc()

    @staticmethod
    def extract_yt_dlp_error(log_text: str) -> str:
        if not log_text:
            return "Unknown Error (No Log)"
        ansi_escape = re.compile(r'\x1b\[[0-9;]*m')
        for line in log_text.splitlines():
            clean_line = ansi_escape.sub('', line).strip()
            if clean_line.startswith("ERROR:"):
                return clean_line
        lines = [ansi_escape.sub('', l).strip() for l in log_text.splitlines() if l.strip()]
        return lines[-1] if lines else "Unknown Error"


class PreferredFormatSelector:
    """Choose a video/audio pair using the application's format policy.

    yt-dlp's ``-S`` option cannot express a custom order for repeated codec
    fields.  The selector therefore resolves the pair from the metadata's
    format list and passes the resulting format IDs back to yt-dlp.
    """

    _CODEC_PRIORITY = {
        "vp9": 3,
        "avc": 2,
        "av1": 1,
    }
    _REQUIRED_AUDIO_CODEC = {
        "vp9": "opus",
        "avc": "mp4a",
        "av1": "opus",
    }
    _HDR_PRIORITY = {
        "DV": -1,  # Preserve yt-dlp's hdr:12 compatibility preference.
        "SDR": 0,
        "HLG": 1,
        "HDR10": 2,
        "HDR10+": 3,
        "HDR12": 4,
    }
    _PROTOCOL_PRIORITY = {
        "https": 5,
        "ftps": 5,
        "http": 4,
        "ftp": 4,
        "m3u8_native": 3,
        "m3u8": 2,
        "http_dash_segments": 1,
    }

    @classmethod
    def select(cls, formats: Any) -> Optional[str]:
        """Return ``video_id+audio_id`` for the preferred matching pair.

        The order is resolution, FPS, dynamic range, codec family, and
        transport.  Codec family only participates after the visual
        properties are tied: VP9+Opus, then AVC+M4A, then AV1+Opus.
        """
        if not isinstance(formats, list):
            return None

        video_formats = [fmt for fmt in formats if cls._is_video_only(fmt)]
        audio_formats = [fmt for fmt in formats if cls._is_audio_only(fmt)]
        candidates = []
        for video in video_formats:
            family = cls._video_family(video)
            if family is None:
                continue
            matching_audio = [
                audio for audio in audio_formats
                if cls._matches_required_audio(audio, family)
            ]
            if not matching_audio:
                continue
            audio = max(matching_audio, key=cls._audio_sort_key)
            candidates.append((video, audio, family))

        if not candidates:
            return None

        video, audio, _ = max(candidates, key=cls._pair_sort_key)
        video_id = cls._format_id(video)
        audio_id = cls._format_id(audio)
        if not video_id or not audio_id:
            return None
        return f"{video_id}+{audio_id}"

    @classmethod
    def _pair_sort_key(cls, candidate: Tuple[dict, dict, str]) -> tuple:
        video, audio, family = candidate
        return (
            cls._resolution(video),
            cls._number(video.get("fps")),
            cls._hdr_priority(video),
            cls._CODEC_PRIORITY[family],
            cls._protocol_priority(video),
            cls._audio_sort_key(audio),
            cls._format_id(video),
        )

    @classmethod
    def _audio_sort_key(cls, audio: dict) -> tuple:
        return (
            not cls._is_drc(audio),
            cls._number(audio.get("audio_channels")),
            cls._number(audio.get("asr")),
            cls._number(audio.get("abr")),
            cls._protocol_priority(audio),
            cls._format_id(audio),
        )

    @staticmethod
    def _number(value: Any) -> float:
        try:
            return float(value or 0)
        except (TypeError, ValueError):
            return 0.0

    @classmethod
    def _resolution(cls, fmt: dict) -> float:
        width = cls._number(fmt.get("width"))
        height = cls._number(fmt.get("height"))
        if width and height:
            return min(width, height)
        return height or width

    @classmethod
    def _hdr_priority(cls, fmt: dict) -> int:
        dynamic_range = str(fmt.get("dynamic_range") or "SDR").upper()
        return cls._HDR_PRIORITY.get(dynamic_range, 0)

    @classmethod
    def _protocol_priority(cls, fmt: dict) -> int:
        return cls._PROTOCOL_PRIORITY.get(str(fmt.get("protocol") or "").lower(), 0)

    @staticmethod
    def _format_id(fmt: dict) -> str:
        format_id = fmt.get("format_id")
        return str(format_id) if format_id is not None else ""

    @classmethod
    def _is_drc(cls, fmt: dict) -> bool:
        """Avoid dynamic-range-compressed audio when an equivalent track exists."""
        return "drc" in " ".join((
            cls._format_id(fmt),
            str(fmt.get("format_note") or ""),
            str(fmt.get("format") or ""),
        )).lower()

    @staticmethod
    def _is_video_only(fmt: Any) -> bool:
        if not isinstance(fmt, dict):
            return False
        return (
            str(fmt.get("vcodec") or "none").lower() != "none"
            and str(fmt.get("acodec") or "none").lower() == "none"
        )

    @staticmethod
    def _is_audio_only(fmt: Any) -> bool:
        if not isinstance(fmt, dict):
            return False
        return (
            str(fmt.get("vcodec") or "none").lower() == "none"
            and str(fmt.get("acodec") or "none").lower() != "none"
        )

    @staticmethod
    def _video_family(fmt: dict) -> Optional[str]:
        vcodec = str(fmt.get("vcodec") or "").lower()
        if re.match(r"^vp0?9", vcodec):
            return "vp9"
        if re.match(r"^(avc1|avc|h264)", vcodec):
            return "avc"
        if re.match(r"^(av01|av1)", vcodec):
            return "av1"
        return None

    @classmethod
    def _matches_required_audio(cls, audio: dict, family: str) -> bool:
        acodec = str(audio.get("acodec") or "").lower()
        required_codec = cls._REQUIRED_AUDIO_CODEC[family]
        if required_codec == "opus":
            return acodec == "opus"
        return acodec.startswith("mp4a") and str(audio.get("ext") or "").lower() == "m4a"

class Video:
    PRESERVED_METADATA_FIELDS = (
        "playlist",
        "playlist_id",
        "playlist_title",
        "playlist_uploader",
        "playlist_uploader_id",
        "playlist_channel",
        "playlist_channel_id",
        "playlist_webpage_url",
        "playlist_index",
        "playlist_count",
    )

    def __init__(self, meta_filepath: str):
        self.meta_filepath = meta_filepath
        self.meta = self._read_meta()
        self.is_valid = bool(self.meta)
        
        self.webpage_url = self._clean_meta_value(self.meta.get("webpage_url")) or self._clean_meta_value(self.meta.get("original_url"))
        self.playlist = self._clean_meta_value(self.meta.get("playlist")) or self._clean_meta_value(self.meta.get("playlist_title"))
        self.playlist_id = self._clean_meta_value(self.meta.get("playlist_id"))
        self.playlist_url = self._clean_meta_value(self.meta.get("playlist_webpage_url")) or self._clean_meta_value(self.meta.get("playlist_url"))
        self.playlist_index = self.meta.get("playlist_index")
        self.title = self._clean_meta_value(self.meta.get("title")) or "N/A"
        
    def _read_meta(self) -> dict:
        try:
            with open(self.meta_filepath, 'r', encoding='utf-8') as f:
                meta = json.load(f)
            if not isinstance(meta, dict):
                raise ValueError('Video metadata must be a JSON object.')
            if '_ytdl_pending_url' in meta:
                return {}
            if not (self._clean_meta_value(meta.get('webpage_url'))
                    or self._clean_meta_value(meta.get('original_url'))
                    or self._clean_meta_value(meta.get('id'))):
                raise ValueError('Video metadata has no stable video identity.')
            return meta
        except Exception as e:
            Logger.report_error(f"Failed to read or parse meta file: {self.meta_filepath}", ctx=ErrorContext(
                traceback_str=traceback.format_exc(), exception=MetadataError(str(e))))
            return {}

    def get_download_args(self) -> list:
        # Determine template based on content type
        # Check for truthy 'playlist' value; the key often exists with None for single videos
        is_playlist = bool(self.playlist) or bool(self.playlist_url) or Config.is_playlist_or_channel_url(self.webpage_url)
        template = self._get_output_template(is_playlist)
        
        selected_format = PreferredFormatSelector.select(self.meta.get("formats"))
        if selected_format:
            format_args = ['-f', selected_format]
            logging.info("Selected preferred format pair: %s", selected_format)
        else:
            # Keep the former behaviour for sites whose metadata has no
            # compatible video-only/audio-only pair.
            format_args = ['-f', 'bv+ba', '-S', 'res,fps,hdr:12,proto']
            logging.warning("No preferred codec pair found; falling back to yt-dlp format sorting.")

        args = [
            Config.EXECUTABLE,
            *format_args,
            '--embed-subs', '--sub-langs', 'all,-live_chat',
            '--embed-thumbnail', '--embed-metadata',
            # Prevent FFmpeg from blocking on an inherited console handle when
            # this application is launched as a GUI process on Windows.
            '--postprocessor-args', 'FFmpeg:-nostdin',
            '--merge-output-format', 'mkv',
            '--encoding', 'utf-8',
            '--force-ipv4',
            '--concurrent-fragments', Config.CONCURRENT_FRAGMENTS,
            '--progress-delta', Config.PROGRESS_BAR_SECONDS,
            '-o', template,
            '--verbose'
        ]

        if Config.FFMPEG_BINARY:
            args.extend(['--ffmpeg-location', Config.FFMPEG_BINARY])

        source_url = self.webpage_url or self.playlist_url
        if Config.is_youtube_url(source_url):
            js_runtime_args, reason = Config.get_youtube_js_runtime_args()
            if js_runtime_args:
                args.extend(js_runtime_args)
            else:
                logging.warning("Portable Deno is unavailable; downloading without a JS runtime: %s", reason)

        args.extend(self._get_preserved_metadata_args())

        source_args = self._get_fresh_source_args()
        args.extend(source_args)
        
        return args

    def _get_preserved_metadata_args(self) -> list:
        args = []
        for field in self.PRESERVED_METADATA_FIELDS:
            value = self.meta.get(field)
            if self._clean_meta_value(value) == "":
                continue
            args.extend(['--parse-metadata', f"{self._metadata_constant_source(value)}:%({field})s"])

        if self.playlist:
            args.extend(['--parse-metadata', f"{self._metadata_constant_source(self.playlist)}:%(meta_album)s"])
        if self.playlist_index is not None:
            args.extend(['--parse-metadata', f"{self._metadata_constant_source(self.playlist_index)}:%(meta_track)s"])

        return args

    @staticmethod
    def _metadata_constant_source(value) -> str:
        value = str(value).replace('\\', '\\\\').replace('%', '%%').replace(':', '\\:').replace('\r', ' ').replace('\n', ' ')
        return f"%(id&{value}|)s"

    @staticmethod
    def _clean_meta_value(value) -> str:
        if value is None:
            return ""
        value = str(value).strip()
        return "" if value.upper() == "NA" else value

    def _get_fresh_source_args(self) -> list:
        if self.webpage_url and not Config.is_playlist_or_channel_url(self.webpage_url):
            args = []
            if not Config.is_playlist_or_channel_url(self.webpage_url):
                args.append('--no-playlist')
            args.append(self.webpage_url)
            return args

        video_id = self._clean_meta_value(self.meta.get('id'))
        if video_id and (Config.is_youtube_url(self.webpage_url)
                         or Config.is_youtube_url(self.playlist_url)
                         or self.meta.get('extractor_key') == 'Youtube'):
            return ['--no-playlist', f'https://www.youtube.com/watch?v={video_id}']

        logging.warning(f"Missing webpage URL in meta file; falling back to stale info json: {self.meta_filepath}")
        return ['--load-info-json', self.meta_filepath]

    def _get_output_template(self, is_playlist: bool) -> str:
        video_template = r"%(title)s.%(id)s.%(ext)s"
        if not is_playlist:
            return video_template

        folder_name = self.playlist or self.playlist_id or "Playlist"
        folder_name = self._escape_output_template_value(self._sanitize_path_part(folder_name))
        return f"{folder_name}/{video_template}"

    @staticmethod
    def _escape_output_template_value(value: str) -> str:
        return value.replace('%', '%%')

    @staticmethod
    def _sanitize_path_part(value) -> str:
        value = str(value).strip()
        value = re.sub(r'[\x00-\x1f<>:"/\\|?*]+', '_', value)
        value = re.sub(r'\s+', ' ', value).strip(' .')

        reserved_names = {
            "CON", "PRN", "AUX", "NUL",
            "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
            "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
        }
        if not value:
            return "Playlist"
        if value.upper() in reserved_names:
            return f"_{value}"
        return value

class YTDLManager:
    _PENDING_PREFIX = '_pending_'

    @staticmethod
    def _queue_files() -> List[str]:
        if not os.path.isdir(Config.META_DIR):
            return []
        return [os.path.join(Config.META_DIR, name)
                for name in sorted(os.listdir(Config.META_DIR)) if name.endswith('.json')]

    @staticmethod
    def has_pending_work() -> bool:
        return bool(YTDLManager._queue_files())

    @staticmethod
    def _pending_path(url: str) -> str:
        key = hashlib.sha256(url.encode('utf-8')).hexdigest()
        return os.path.join(Config.META_DIR, f'{YTDLManager._PENDING_PREFIX}{key}.json')

    @staticmethod
    def _save_pending_urls(urls):
        """Persist every input before beginning work; runtime records stay in meta/."""
        urls = list(dict.fromkeys(url.strip() for url in urls))
        if any(not Config.is_youtube_url(url) for url in urls):
            raise ValueError('The download queue accepts supported YouTube URLs only.')
        if not urls:
            return
        os.makedirs(Config.META_DIR, exist_ok=True)
        for url in urls:
            target = YTDLManager._pending_path(url)
            if os.path.isfile(target):
                continue
            temp_path = None
            try:
                with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', delete=False,
                                                 dir=Config.META_DIR, suffix='.tmp') as stream:
                    temp_path = stream.name
                    json.dump({'_ytdl_pending_url': url, 'queued_at': time.time_ns()}, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp_path, target)
            finally:
                if temp_path and os.path.isfile(temp_path):
                    os.remove(temp_path)

    @staticmethod
    def _pending_records():
        records = []
        for path in YTDLManager._queue_files():
            if not os.path.basename(path).startswith(YTDLManager._PENDING_PREFIX):
                continue
            try:
                with open(path, encoding='utf-8') as stream:
                    record = json.load(stream)
                if not isinstance(record, dict) or not Config.is_youtube_url(record.get('_ytdl_pending_url', '')):
                    raise ValueError('Pending input must contain a supported YouTube URL.')
                records.append((int(record.get('queued_at', 0)), path, record['_ytdl_pending_url'], None))
            except (OSError, ValueError, TypeError, AttributeError, OverflowError) as error:
                records.append((0, path, '', f'Invalid pending input {os.path.basename(path)}: {error}'))
        return sorted(records)

    @staticmethod
    def pending_urls() -> List[str]:
        return [url for _, _, url, error in YTDLManager._pending_records() if not error]

    @staticmethod
    def acquire_queue_lock() -> DownloadQueueLock:
        """Reserve this installation's metadata queue for one app instance."""
        queue_lock = DownloadQueueLock(Config._APP_DIR)
        queue_lock.acquire()
        return queue_lock

    @staticmethod
    def _detect_specific_error(log_text: str) -> Optional[YTDLError]:
        if not log_text:
            return None

        if "Private video" in log_text:
            return PrivateVideoError("Video is private.")
        if "Video unavailable" in log_text or "404 Not Found" in log_text:
            return VideoUnavailableError("Video is unavailable or not found.")
        if "Sign in to confirm your age" in log_text:
            return AgeRestrictedError("Video is age-restricted.")
        if "members-only" in log_text or "join this channel" in log_text:
            return PremiumRequiredError("Video requires membership.")
        
        return None

    @staticmethod
    def _report_yt_dlp_failure(
        operation: str,
        failure_message: str,
        returncode: int,
        full_log: str,
        url: str = "",
        title: str = "",
    ) -> str:
        specific_error = YTDLManager._detect_specific_error(full_log)
        exception_to_report = specific_error or DownloadError(failure_message)
        message = str(specific_error) if specific_error else failure_message
        extracted_error = (
            f"{exception_to_report.reason_title_zh_tw}\n"
            f"詳細錯誤: {SubprocessRunner.extract_yt_dlp_error(full_log)}"
        )
        error_id = Logger.report_error(message, ctx=ErrorContext(
            operation=operation,
            url=url,
            title=title,
            log_output=f"```\n{full_log}\n```",
            exception=exception_to_report,
            extra={"Exit code": str(returncode)},
        ))
        return f"{extracted_error}\n錯誤代碼: {error_id}"

    @staticmethod
    def _report_download_exception(
        operation: str,
        message: str,
        exception: Exception,
        url: str = "",
        title: str = "",
    ) -> str:
        err_obj = DownloadError(str(exception))
        error_id = Logger.report_error(message, ctx=ErrorContext(
            operation=operation,
            url=url,
            title=title,
            traceback_str=traceback.format_exc(),
            exception=err_obj,
        ))
        return f"{err_obj.reason_title_zh_tw}\n詳細錯誤: {exception}\n錯誤代碼: {error_id}"

    @staticmethod
    def dl_meta_from_url(
        url: str,
        cancel_event: Optional[threading.Event] = None,
    ) -> Tuple[bool, Optional[str]]:
        try:
            if cancel_event is not None and cancel_event.is_set():
                return False, "Download cancelled."
            if not os.path.exists(Config.META_DIR):
                os.makedirs(Config.META_DIR)
            
            args = [
                Config.EXECUTABLE,
                '--no-download',
                '--no-write-playlist-metafiles', '-o',
                os.path.join(Config.META_DIR, hashlib.sha256(url.encode('utf-8')).hexdigest()[:16]
                             + "_%(autonumber)s_%(id)s"),
                '--write-info-json', '--encoding', 'utf-8', '--verbose',
                '--force-ipv4',
                '--concurrent-fragments', Config.CONCURRENT_FRAGMENTS,
                url
            ]
            
            if not Config.is_playlist_or_channel_url(url):
                args.append('--no-playlist')

            if Config.is_youtube_url(url):
                js_runtime_args, reason = Config.get_youtube_js_runtime_args()
                if js_runtime_args:
                    args.extend(js_runtime_args)
                else:
                    logging.warning("Portable Deno is unavailable; fetching metadata without a JS runtime: %s", reason)

            returncode, full_log = SubprocessRunner.run(
                args, {"URL": url}, cancel_event=cancel_event
            )

            if cancel_event is not None and cancel_event.is_set():
                return False, "Download cancelled."

            if returncode == 0:
                return True, None

            return False, YTDLManager._report_yt_dlp_failure(
                "Fetch metadata",
                f"Failed to download metadata. yt-dlp exited with code {returncode}",
                returncode,
                full_log,
                url=url,
            )

        except Exception as e:
            return False, YTDLManager._report_download_exception(
                "Fetch metadata", "Error fetching metadata.", e, url=url
            )

    @staticmethod
    def load_videos():
        """Yield one full metadata object at a time rather than retaining a batch."""
        for path in YTDLManager._queue_files():
            if os.path.basename(path).startswith(YTDLManager._PENDING_PREFIX):
                continue
            v = Video(path)
            if v.is_valid:
                yield v

    @staticmethod
    def download_video(
        video: Video,
        cancel_event: Optional[threading.Event] = None,
    ) -> Tuple[bool, Optional[str]]:
        logging.info(f"--- Downloading: {video.title} ---")
        try:
            if cancel_event is not None and cancel_event.is_set():
                return False, "Download cancelled."
            args = video.get_download_args()
            returncode, full_log = SubprocessRunner.run(
                args,
                {"Title": video.title, "URL": video.webpage_url},
                cancel_event=cancel_event,
            )

            if cancel_event is not None and cancel_event.is_set():
                return False, "Download cancelled."

            if returncode == 0:
                os.remove(video.meta_filepath)
                return True, None
            
            return False, YTDLManager._report_yt_dlp_failure(
                "Download video",
                f"Download failed. yt-dlp exited with code {returncode}.",
                returncode,
                full_log,
                url=video.webpage_url,
                title=video.title,
            )

        except Exception as e:
            return False, YTDLManager._report_download_exception(
                "Download video",
                "Unexpected error during download.",
                e,
                url=video.webpage_url,
                title=video.title,
            )

    @staticmethod
    def run_batch(urls=(), cancel_event=None, progress_callback=None, error_callback=None) -> BatchResult:
        """Shared durable batch lifecycle for CLI and GUI; failed work stays queued."""
        result = BatchResult()
        YTDLManager._save_pending_urls(urls)
        Config.invalidate_deno_status()

        def cancelled():
            return cancel_event is not None and cancel_event.is_set()

        def report_failure(error):
            result.failed += 1
            if error_callback:
                error_callback(error or 'Unknown download error.')
            else:
                logging.error('%s', error or 'Unknown download error.')

        pending = YTDLManager._pending_records()
        for current, (_, path, url, error) in enumerate(pending, 1):
            if cancelled():
                break
            if error:
                report_failure(error)
                continue
            if progress_callback:
                progress_callback('metadata', current, len(pending), url)
            success, error = YTDLManager.dl_meta_from_url(url, cancel_event=cancel_event)
            if cancelled():
                break
            if success:
                os.remove(path)
            else:
                report_failure(error)

        paths = [path for path in YTDLManager._queue_files()
                 if not os.path.basename(path).startswith(YTDLManager._PENDING_PREFIX)]
        for current, path in enumerate(paths, 1):
            if cancelled():
                break
            video = Video(path)
            if not video.is_valid:
                report_failure(f'Invalid video metadata: {os.path.basename(path)}')
                continue
            if progress_callback:
                progress_callback('download', current, len(paths), video.title)
            success, error = YTDLManager.download_video(video, cancel_event=cancel_event)
            if cancelled():
                break
            if success:
                result.successful += 1
            else:
                report_failure(error)
        result.cancelled = cancelled()
        result.remaining = len(YTDLManager._queue_files())
        YTDLManager.cleanup_meta()
        return result

    @staticmethod
    def download_pending_videos(cancel_event: Optional[threading.Event] = None):
        result = YTDLManager.run_batch(cancel_event=cancel_event)
        print(f'Batch complete: {result.successful} successful, {result.failed} failed, '
              f'{result.remaining} pending.' + (' Cancelled.' if result.cancelled else ''))
        return result

    @staticmethod
    def cleanup_meta():
        if os.path.isdir(Config.META_DIR) and not os.listdir(Config.META_DIR):
            try:
                os.rmdir(Config.META_DIR)
                logging.info("Empty meta directory deleted.")
            except OSError as e:
                Logger.report_error(f"Error deleting empty meta directory.", ctx=ErrorContext(
                    exception=MetadataError(str(e)), extra={"Error": str(e)}))

    @staticmethod
    def update_self(cancel_event=None) -> bool:
        """Checks for updates and updates if necessary. (Simplified logic)"""
        if __version__ == "dev":
            logging.info("Dev version, skipping update check.")
            return False

        logging.info(f"Current version: {__version__}")
        try:
            repo = "minhung1126/YTDL"
            api_url = f"https://api.github.com/repos/{repo}/releases/latest"
            response = _http_get_with_retry(api_url, timeout=5, cancel_event=cancel_event)
            latest_version = response.json()["tag_name"]
            
            if latest_version != __version__:
                logging.info(f"New version found: {latest_version}. Updating...")
                updater_path = os.path.join(Config._APP_DIR, "self_update.py")
                if not re.fullmatch(r'v\d{4}\.\d{2}\.\d{2}\.\d{2}', latest_version):
                    raise ValueError('Release has an invalid version tag.')
                base_url = f"https://raw.githubusercontent.com/{repo}/{latest_version}/"
                resp = _http_get_with_retry(f"{base_url}self_update.py", timeout=15, cancel_event=cancel_event)
                with tempfile.NamedTemporaryFile(
                    mode="wb", delete=False, dir=Config._APP_DIR,
                    prefix=".self_update-", suffix=".tmp",
                ) as temporary_updater:
                    temporary_updater.write(resp.content)
                    temporary_updater_path = temporary_updater.name
                try:
                    compile(resp.content.decode("utf-8"), updater_path, "exec")
                    os.replace(temporary_updater_path, updater_path)
                except Exception:
                    try:
                        os.remove(temporary_updater_path)
                    except OSError:
                        pass
                    raise
                subprocess.Popen([
                    sys.executable,
                    '-B',
                    updater_path,
                    os.path.abspath(sys.argv[0]),
                    Config.DISCORD_REPORT_ENDPOINT,
                    Config._APP_DIR,
                    os.getcwd(),
                ], cwd=Config._APP_DIR,
                   env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'YTDL_UPDATE_TAG': latest_version})
                return True
            else:
                logging.info("You are using the latest version.")
                
            return False
        except InterruptedError:
            raise
        except Exception:
            Logger.report_error(traceback.format_exc(), ctx=ErrorContext(
                traceback_str=traceback.format_exc(), exception=UpdateError("Self-update failed")))
            return False

    @staticmethod
    def update_yt_dlp(cancel_event=None):
        """Checks for yt-dlp updates (dynamic nightly check)."""
        try:
            YTDLManager._check_maintenance_cancelled(cancel_event)
            channel = Config.YT_DLP_VERSION_CHANNEL
            logging.info(f"Checking for yt-dlp updates ({channel})...")
            # We use --update-to [channel] which automatically checks if a newer version is available
            subprocess.run([Config.EXECUTABLE, '--update-to', channel], check=True,
                           stdin=subprocess.DEVNULL, timeout=Config.UPDATE_TIMEOUT_SECONDS)
            YTDLManager._check_maintenance_cancelled(cancel_event)
        except InterruptedError:
            raise
        except Exception as e:
             logging.error(f"Failed to check/update yt-dlp: {e}")

    @staticmethod
    def _ensure_component_with_updater(
        status_check: Callable[[], Tuple[bool, str]],
        updater_flag: str,
        ready_message: str,
        repair_subject: str,
        output_label: str,
        verification_failure_message: str,
        repair_failure_message: str,
        on_ready: Optional[Callable[[], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> bool:
        """Use self_update.py to repair one portable dependency when needed."""
        YTDLManager._check_maintenance_cancelled(cancel_event)
        ready, reason = status_check()
        if ready:
            if on_ready:
                on_ready()
            logging.info(ready_message)
            return True

        logging.info("%s need repair: %s", repair_subject, reason)
        updater_path = os.path.join(Config._APP_DIR, "self_update.py")
        downloaded_updater = False
        try:
            if not os.path.isfile(updater_path):
                repo = "minhung1126/YTDL"
                ref = 'main' if __version__ == 'dev' else __version__
                updater_url = f"https://raw.githubusercontent.com/{repo}/{ref}/self_update.py"
                response = _http_get_with_retry(updater_url, timeout=15, cancel_event=cancel_event)
                compile(response.content.decode('utf-8'), updater_path, 'exec')
                temp_path = None
                try:
                    with tempfile.NamedTemporaryFile(mode='wb', delete=False, dir=Config._APP_DIR,
                                                     suffix='.tmp') as stream:
                        temp_path = stream.name
                        stream.write(response.content)
                    os.replace(temp_path, updater_path)
                finally:
                    if temp_path and os.path.isfile(temp_path):
                        os.remove(temp_path)
                downloaded_updater = True

            with open(updater_path, encoding='utf-8') as updater_source:
                tree = ast.parse(updater_source.read(), filename=updater_path)
            supports_cancel = any(
                isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and node.value.value is True
                and any(isinstance(target, ast.Name) and target.id == 'COOPERATIVE_CANCEL_SUPPORTED'
                        for target in node.targets) for node in tree.body
            )
            returncode, output = SubprocessRunner.run(
                [sys.executable, '-B', updater_path, updater_flag, Config.DISCORD_REPORT_ENDPOINT],
                cwd=Config._APP_DIR,
                cancel_event=cancel_event,
                timeout=Config.COMPONENT_TIMEOUT_SECONDS,
                cooperative_cancel=supports_cancel,
            )
            YTDLManager._check_maintenance_cancelled(cancel_event)
            output = output.strip()
            if output:
                logging.info("%s repair output:\n%s", output_label, output[-8000:])
            if returncode != 0:
                logging.error("%s repair exited with code %s.", output_label, returncode)
                return False
        except InterruptedError:
            raise
        except Exception:
            logging.error(repair_failure_message, traceback.format_exc())
            return False
        finally:
            if downloaded_updater:
                try:
                    os.remove(updater_path)
                except FileNotFoundError:
                    pass  # A production updater may already have removed itself.
                except OSError:
                    logging.warning("Unable to remove temporary updater: %s", updater_path)

        ready, reason = status_check()
        if ready:
            if on_ready:
                on_ready()
        else:
            logging.error(verification_failure_message, reason)
        return ready

    @staticmethod
    def ensure_ffmpeg(cancel_event=None):
        """Repair portable FFmpeg tools when either required binary is missing."""
        return YTDLManager._ensure_component_with_updater(
            Config.ffmpeg_status,
            "--ensure-ffmpeg",
            "Portable FFmpeg and FFprobe are ready.",
            "Portable FFmpeg tools",
            "FFmpeg",
            "FFmpeg repair completed but tools are not ready: %s",
            "Unable to repair portable FFmpeg tools.\n%s",
            Config.refresh_ffmpeg_binaries,
            cancel_event=cancel_event,
        )

    @staticmethod
    def ensure_deno(cancel_event=None):
        """Repair the portable Deno runtime used by yt-dlp JavaScript challenges."""
        return YTDLManager._ensure_component_with_updater(
            Config.deno_status,
            "--ensure-deno",
            "Portable Deno is ready.",
            "Portable Deno runtime",
            "Deno",
            "Deno repair completed but the runtime is not ready: %s",
            "Unable to repair portable Deno runtime.\n%s",
            on_ready=Config.invalidate_deno_status,
            cancel_event=cancel_event,
        )

    @staticmethod
    def _check_maintenance_cancelled(cancel_event):
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError('Maintenance cancelled.')

    @staticmethod
    def acquire_maintenance_lock(cancel_event=None) -> DownloadQueueLock:
        """Serialize binary maintenance even across different app directories."""
        lock = DownloadQueueLock(Config.get_yt_dlp_dir(), scope='maintenance')
        deadline = time.monotonic() + Config.MAINTENANCE_LOCK_TIMEOUT_SECONDS
        while True:
            YTDLManager._check_maintenance_cancelled(cancel_event)
            try:
                lock.acquire()
                return lock
            except QueueBusyError:
                if time.monotonic() >= deadline:
                    raise QueueBusyError('Another installation is maintaining the shared tools. Please try again later.')
                if cancel_event is not None:
                    cancel_event.wait(0.25)
                else:
                    time.sleep(0.25)

    @staticmethod
    def run_startup_maintenance(progress_callback: Optional[Callable[[str], None]] = None,
                                cancel_event=None) -> Dict[str, bool]:
        """Run the shared update and dependency checks required before downloading.

        Both the command-line and GUI entry points must use this method so a
        release cannot receive different update or portable-dependency
        behaviour depending on how it is launched.  Individual repair
        failures are logged and intentionally do not prevent yt-dlp from
        attempting its normal fallback behaviour.
        """
        def report_progress(message: str):
            if progress_callback is None:
                return
            try:
                progress_callback(message)
            except Exception:
                logging.warning("Unable to report startup progress.\n%s", traceback.format_exc())

        maintenance_lock = YTDLManager.acquire_maintenance_lock(cancel_event)
        try:
            report_progress("正在檢查程式更新…")
            if YTDLManager.update_self(cancel_event):
                return {'restart': True, 'deno': False, 'ffmpeg': False}
            YTDLManager._check_maintenance_cancelled(cancel_event)
            report_progress("正在檢查 yt-dlp nightly 更新…")
            YTDLManager.update_yt_dlp(cancel_event)
            YTDLManager._check_maintenance_cancelled(cancel_event)
            report_progress("正在檢查或修復 Deno JavaScript runtime…")
            Config.invalidate_deno_status()
            deno_ready = YTDLManager.ensure_deno(cancel_event)
            YTDLManager._check_maintenance_cancelled(cancel_event)
            report_progress("正在檢查或修復 FFmpeg 與 FFprobe…")
            ffmpeg_ready = YTDLManager.ensure_ffmpeg(cancel_event)
            YTDLManager._check_maintenance_cancelled(cancel_event)
            return {'restart': False, 'deno': deno_ready, 'ffmpeg': ffmpeg_ready}
        finally:
            maintenance_lock.release()

def main():
    Logger.setup()
    queue_lock = None
    try:
        queue_lock = YTDLManager.acquire_queue_lock()
        if YTDLManager.run_startup_maintenance().get('restart'):
            return
        while True:
            # Simple CLI Interaction
            if YTDLManager.has_pending_work():
                resp = input("Unfinished downloads: continue / later / discard? [Y/L/D] ").strip().lower()
                if resp in {'d', 'discard'}:
                    shutil.rmtree(Config.META_DIR)
                elif resp in {'y', 'continue'}:
                    YTDLManager.download_pending_videos()
                elif resp not in {'l', 'later'}:
                    return

            resp = input("Enter YouTube URL (or 'exit'): ")
            if resp.lower() == 'exit':
                sys.exit(0)
            
            if Config.is_youtube_url(resp):
                result = YTDLManager.run_batch([resp])
                print(f'Batch complete: {result.successful} successful, {result.failed} failed, '
                      f'{result.remaining} pending.')
            else:
                logging.warning("Invalid URL.")

    except KeyboardInterrupt:
        sys.exit(0)
    except QueueBusyError as e:
        logging.error("%s", e)
        print(f"ERROR: {e}")
    except Exception as e:
        Logger.report_error("Critical error in main loop", ctx=ErrorContext(
            traceback_str=traceback.format_exc(), exception=YTDLError(f"Critical: {e}")))
        input("Press ENTER to exit.")
    finally:
        if queue_lock is not None:
            queue_lock.release()

if __name__ == "__main__":
    main()
