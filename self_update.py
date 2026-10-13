import sys
sys.dont_write_bytecode = True
import os
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
import io
import json
import ast
import re
import time
import ctypes
import hashlib
import importlib.util
import subprocess
import traceback
import platform
import shutil
import tempfile
import threading
from datetime import datetime, timezone
from uuid import uuid4
from zipfile import ZipFile
from typing import Optional

MAX_DIAGNOSTIC_BYTES = 8 * 1024 * 1024
DEFAULT_DISCORD_REPORT_ENDPOINT = "https://webhook.ymin.io/discord"
COOPERATIVE_CANCEL_SUPPORTED = True
_CANCEL_EVENT = threading.Event()
_COMMIT_EVENT = threading.Event()


class _UpdateCancelled(InterruptedError):
    """A requested cancellation, rather than an interrupted filesystem call."""

try:
    import requests
except ImportError:
    print("[FATAL] requests library not found. Cannot proceed with update.", file=sys.stderr)
    sys.exit(1)

def _check_cancelled():
    if _CANCEL_EVENT.is_set():
        raise _UpdateCancelled("Portable dependency repair was cancelled.")


def _start_cancellation_listener():
    if os.environ.get("YTDL_COOPERATIVE_CANCEL") != "1":
        return

    def listen():
        try:
            print('YTDL_COOPERATIVE_CANCEL_READY', flush=True)
            for line in sys.stdin:
                if line.strip().lower() == "cancel":
                    _CANCEL_EVENT.set()
                    return
                if line.strip().lower() == 'commit':
                    _COMMIT_EVENT.set()
        except (OSError, ValueError):
            pass
        _CANCEL_EVENT.set()

    threading.Thread(target=listen, name="updater-cancellation", daemon=True).start()


def _begin_transaction():
    """Require the parent to protect a commit before any installed file changes."""
    _check_cancelled()
    if os.environ.get('YTDL_COOPERATIVE_CANCEL') == '1':
        _COMMIT_EVENT.clear()
        print('YTDL_COMMIT_READY', flush=True)
        while not _COMMIT_EVENT.wait(0.1):
            _check_cancelled()
        _check_cancelled()


def _end_transaction():
    if os.environ.get('YTDL_COOPERATIVE_CANCEL') == '1':
        print('YTDL_COMMIT_DONE', flush=True)


class _DownloadedResponse:
    def __init__(self, content):
        self.content = content

    def json(self):
        return json.loads(self.content)


def _http_get_with_retry(url, max_retries=3, **kwargs):
    """GET request with exponential backoff retry."""
    last_exc = None
    for attempt in range(max_retries):
        _check_cancelled()
        try:
            if os.environ.get('YTDL_COOPERATIVE_CANCEL') == '1':
                timeout = kwargs.get('timeout', (10, 10))
                if not isinstance(timeout, tuple):
                    timeout = (timeout, timeout)
                kwargs['timeout'] = tuple(min(value, 10) for value in timeout)
            resp = requests.get(url, stream=True, **kwargs)
            try:
                resp.raise_for_status()
                chunks = []
                for chunk in resp.iter_content(chunk_size=65536):
                    _check_cancelled()
                    if chunk:
                        chunks.append(chunk)
                _check_cancelled()
                return _DownloadedResponse(b''.join(chunks))
            finally:
                resp.close()
        except requests.RequestException as e:
            last_exc = e
            if attempt < max_retries - 1:
                _CANCEL_EVENT.wait(2 ** attempt)
                _check_cancelled()
    raise last_exc

def report_error_updater(message: str, discord_endpoint: str, operation: str = "Self-update") -> str:
    """
    Report an updater failure with an ID that is shared by its console output,
    local output, and Discord relay notification.
    """
    error_id = f"UPD-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:6].upper()}"
    environment = f"OS: {platform.system()} {platform.release()}"

    print(
        f"[ERROR] {error_id} | {operation}\n{environment}\n{message}",
        file=sys.stderr,
    )
    
    if discord_endpoint:
        try:
            diagnostic_bytes = message.encode("utf-8")
            if len(diagnostic_bytes) > MAX_DIAGNOSTIC_BYTES:
                marker = (
                    b"[Diagnostic output exceeded 8 MiB; the beginning was omitted. "
                    b"The remainder below is the most recent output.]\n\n"
                )
                diagnostic_bytes = marker + diagnostic_bytes[-(MAX_DIAGNOSTIC_BYTES - len(marker)):]
            content = (
                f"🚨 **YTDL Updater Error** `{error_id}`\n"
                f"**Operation:** {operation}\n"
                f"**Environment:** {environment}\n"
                "**Diagnostic:** attached `updater_error.txt`\n"
                f"**Error:**\n```\n{message}\n```"
            )
            content_limit = 1900
            if len(content) > content_limit:
                suffix = "\n…訊息過長，完整內容請見附加的診斷檔。"
                content = content[:content_limit - len(suffix)] + suffix
            response = requests.post(
                discord_endpoint,
                data={"payload_json": json.dumps({"content": content})},
                files={"file": ("updater_error.txt", io.BytesIO(diagnostic_bytes), "text/plain")},
                timeout=10,
            )
            response.raise_for_status()
        except Exception as e:
            print(f"[CRITICAL] {error_id} | Failed to send updater error report to Discord relay: {e}", file=sys.stderr)

    return error_id

def _ffmpeg_build_date(executable_path: str) -> Optional[int]:
    """Return an FFmpeg build's YYYYMMDD extra-version, if it is runnable."""
    try:
        result = subprocess.run(
            [executable_path, "-version"],
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"--extra-version=(\d{8})", result.stdout)
    return int(match.group(1)) if result.returncode == 0 and match else None


def _replace_staged_files(stage_dir, target_dir, backup_dir, filenames, replaced_files, original_files):
    """Back up every original before attempting any replacement."""
    for filename in filenames:
        target_path = os.path.join(target_dir, filename)
        if os.path.isfile(target_path):
            shutil.copy2(target_path, os.path.join(backup_dir, filename))
            original_files.add(filename)
    for filename in filenames:
        # Record the attempt first so an interruption after os.replace can roll
        # back the target even before the next Python instruction runs.
        replaced_files.append(filename)
        os.replace(os.path.join(stage_dir, filename), os.path.join(target_dir, filename))


def _rollback_replaced_files(target_dir, backup_dir, replaced_files, original_files):
    """Restore targets while retaining the originals if any restoration fails."""
    errors = []
    for filename in reversed(replaced_files):
        target_path = os.path.join(target_dir, filename)
        try:
            if filename in original_files:
                backup_path = os.path.join(backup_dir, filename)
                restore_path = os.path.join(backup_dir, f".restore-{filename}")
                shutil.copy2(backup_path, restore_path)
                os.replace(restore_path, target_path)
            elif os.path.exists(target_path):
                os.remove(target_path)
        except Exception as error:
            errors.append(f"{filename}: {error}")
    return errors


def update_ffmpeg(YTDL_module, discord_endpoint: str, minimum_build_date: str = None):
    """Repair portable FFmpeg tools below the verified minimum build date."""
    stage_dir = None
    backup_dir = None
    target_dir = None
    replaced_files = []
    original_files = set()
    discard_backup = True
    transaction_started = False
    try:
        _check_cancelled()
        # 1. Configuration
        configured_minimum = minimum_build_date
        if not configured_minimum:
            if hasattr(YTDL_module, 'Config'):
                configured_minimum = getattr(YTDL_module.Config, 'FFMPEG_MIN_BUILD_DATE', None)

        if not isinstance(configured_minimum, str) or not re.fullmatch(r"\d{8}", configured_minimum):
            report_error_updater(
                "FFMPEG_MIN_BUILD_DATE must be an eight-digit YYYYMMDD value in YTDL.py.",
                discord_endpoint,
                "FFmpeg update",
            )
            return False
        try:
            datetime.strptime(configured_minimum, "%Y%m%d")
        except ValueError:
            report_error_updater(
                "FFMPEG_MIN_BUILD_DATE must contain a valid calendar date in YTDL.py.",
                discord_endpoint,
                "FFmpeg update",
            )
            return False
        minimum_build_date_value = int(configured_minimum)

        # 2. Target Directory
        target_dir = _portable_target_dir(YTDL_module)

        ffmpeg_exe = os.path.join(target_dir, 'yt-dlp-ffmpeg.exe')
        ffprobe_exe = os.path.join(target_dir, 'yt-dlp-ffprobe.exe')
        
        # 3. Availability and verified-build-date check
        should_update = False
        missing_binaries = [
            name for name, path in (("FFmpeg", ffmpeg_exe), ("FFprobe", ffprobe_exe))
            if not os.path.isfile(path)
        ]
        if missing_binaries:
            print(f"{' and '.join(missing_binaries)} not found. Downloading...")
            should_update = True
        else:
            build_dates = {
                "FFmpeg": _ffmpeg_build_date(ffmpeg_exe),
                "FFprobe": _ffmpeg_build_date(ffprobe_exe),
            }
            _check_cancelled()
            unreadable = [name for name, build_date in build_dates.items() if build_date is None]
            outdated = [
                f"{name} ({build_date} < {minimum_build_date_value})"
                for name, build_date in build_dates.items()
                if build_date is not None and build_date < minimum_build_date_value
            ]
            if unreadable or outdated:
                details = unreadable + outdated
                print(f"Portable FFmpeg tools need repair: {', '.join(details)}.")
                should_update = True
            else:
                print(
                    "Portable FFmpeg tools meet the verified minimum build date "
                    f"({minimum_build_date_value})."
                )
        
        if not should_update:
            return True

        # 4. Download and Extract
        print(
            "Downloading the latest FFmpeg build "
            f"(minimum verified build date: {minimum_build_date_value})..."
        )
        
        download_tag = "latest"
        zip_url = f"https://github.com/yt-dlp/FFmpeg-Builds/releases/download/{download_tag}/ffmpeg-master-{download_tag}-win64-gpl.zip"
        
        print(f"Download URL: {zip_url}")
        resp = _http_get_with_retry(zip_url, timeout=(10, 300))
        _check_cancelled()
        stage_dir = tempfile.mkdtemp(prefix=".ytdl-ffmpeg-update-", dir=target_dir)
        
        print("Extracting FFmpeg binaries...")
        with ZipFile(io.BytesIO(resp.content)) as z:
            extracted_binaries = set()
            for member in z.namelist():
                _check_cancelled()
                # Extract all .exe files in 'bin/'
                if '/bin/' in member and member.endswith('.exe'):
                    filename = os.path.basename(member)
                    if not filename: continue
                    
                    # Rename to yt-dlp- prefix
                    if filename.lower() == 'ffmpeg.exe':
                        new_filename = 'yt-dlp-ffmpeg.exe'
                    elif filename.lower() == 'ffprobe.exe':
                        new_filename = 'yt-dlp-ffprobe.exe'
                    else:
                        continue # Skip other files if any
                    
                    if new_filename in extracted_binaries:
                        raise RuntimeError(f"Downloaded FFmpeg archive contains duplicate {filename}.")
                    target_path = os.path.join(stage_dir, new_filename)
                    
                    with z.open(member) as source, open(target_path, 'wb') as target:
                        shutil.copyfileobj(source, target)
                    extracted_binaries.add(new_filename)

        expected_binaries = {'yt-dlp-ffmpeg.exe', 'yt-dlp-ffprobe.exe'}
        if extracted_binaries != expected_binaries:
            raise RuntimeError(
                "Downloaded FFmpeg archive is missing required binaries: "
                f"{', '.join(sorted(expected_binaries - extracted_binaries))}"
            )
        installed_build_dates = {
            "FFmpeg": _ffmpeg_build_date(os.path.join(stage_dir, "yt-dlp-ffmpeg.exe")),
            "FFprobe": _ffmpeg_build_date(os.path.join(stage_dir, "yt-dlp-ffprobe.exe")),
        }
        _check_cancelled()
        invalid_binaries = [
            name for name, build_date in installed_build_dates.items()
            if build_date is None or build_date < minimum_build_date_value
        ]
        if invalid_binaries:
            raise RuntimeError(
                "Downloaded FFmpeg archive did not meet the verified minimum build date "
                f"{minimum_build_date_value}: {', '.join(invalid_binaries)}"
            )

        backup_dir = tempfile.mkdtemp(prefix=".ytdl-ffmpeg-backup-", dir=target_dir)
        _check_cancelled()
        _begin_transaction()
        transaction_started = True
        discard_backup = False
        _replace_staged_files(
            stage_dir, target_dir, backup_dir,
            ("yt-dlp-ffmpeg.exe", "yt-dlp-ffprobe.exe"), replaced_files, original_files,
        )
        discard_backup = True
        print(f"FFmpeg update completed. Binaries placed in {target_dir}")

        return True

    except _UpdateCancelled:
        # Cancellation is observed before the transaction starts. Commit and
        # rollback finish uninterrupted, so the installed pair stays together.
        print("FFmpeg repair cancelled.")
        return False
    except BaseException as error:
        error_message = f"FFmpeg update failed: {error}\n{traceback.format_exc()}"
        if backup_dir:
            rollback_errors = _rollback_replaced_files(
                target_dir, backup_dir, replaced_files, original_files,
            )
            discard_backup = not rollback_errors
            if rollback_errors:
                error_message += (
                    f"\nRollback failed: {'; '.join(rollback_errors)}"
                    f"\nOriginal binaries are retained in {backup_dir}."
                )
        report_error_updater(error_message, discord_endpoint, "FFmpeg update")
        if not isinstance(error, Exception):
            raise
        return False
    finally:
        if stage_dir:
            shutil.rmtree(stage_dir, ignore_errors=True)
        if backup_dir and discard_backup:
            shutil.rmtree(backup_dir, ignore_errors=True)
        if transaction_started:
            _end_transaction()

def _config_value(YTDL_module, name, default=None):
    config = getattr(YTDL_module, "Config", YTDL_module)
    return getattr(config, name, default)


def _portable_target_dir(YTDL_module) -> str:
    executable = _config_value(YTDL_module, "EXECUTABLE", "yt-dlp")
    yt_dlp_path = shutil.which(executable)
    if yt_dlp_path:
        return os.path.dirname(os.path.abspath(yt_dlp_path))
    return os.path.abspath(_config_value(YTDL_module, "_APP_DIR", os.getcwd()))


def _installed_deno_version(deno_path: str) -> Optional[str]:
    if not os.path.isfile(deno_path):
        return None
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
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"^deno\s+(\S+)", result.stdout, re.MULTILINE)
    return match.group(1) if result.returncode == 0 and match else None


def ensure_portable_deno(YTDL_module, discord_endpoint: str) -> Optional[str]:
    """Install the pinned Deno executable next to yt-dlp without touching PATH."""
    deno_version = _config_value(YTDL_module, "DENO_VERSION")
    if not deno_version:
        report_error_updater("DENO_VERSION not found in YTDL.py.", discord_endpoint, "Deno update")
        return None
    if platform.system() != "Windows":
        report_error_updater(
            f"Portable Deno auto-installation is only supported on Windows. Your OS: {platform.system()}",
            discord_endpoint,
            "Deno update",
        )
        return None

    target_dir = _portable_target_dir(YTDL_module)
    deno_path = os.path.join(target_dir, "deno.exe")
    stage_dir = None
    transaction_started = False
    try:
        _check_cancelled()
        installed_version = _installed_deno_version(deno_path)
        _check_cancelled()
        if installed_version == deno_version:
            print(f"Portable Deno is up to date ({deno_version}).")
            return deno_path
        stage_dir = tempfile.mkdtemp(prefix=".ytdl-deno-", dir=target_dir)
        deno_zip_url = (
            "https://github.com/denoland/deno/releases/download/"
            f"v{deno_version}/deno-x86_64-pc-windows-msvc.zip"
        )
        print(f"Downloading portable Deno {deno_version}...")
        response = _http_get_with_retry(deno_zip_url, timeout=(10, 120))
        _check_cancelled()
        stage_deno = os.path.join(stage_dir, "deno.exe")
        with ZipFile(io.BytesIO(response.content)) as archive:
            with archive.open("deno.exe") as source, open(stage_deno, "wb") as destination:
                shutil.copyfileobj(source, destination)
        if _installed_deno_version(stage_deno) != deno_version:
            _check_cancelled()
            raise RuntimeError("Downloaded deno.exe did not report the requested version.")
        _check_cancelled()
        _begin_transaction()
        transaction_started = True
        os.replace(stage_deno, deno_path)
        print(f"Portable Deno installed at {deno_path}")
        return deno_path
    except _UpdateCancelled:
        print("Deno repair cancelled.")
        return None
    except Exception:
        report_error_updater(
            f"Failed to download and install portable Deno.\n{traceback.format_exc()}",
            discord_endpoint,
            "Deno update",
        )
        return None
    finally:
        if stage_dir:
            shutil.rmtree(stage_dir, ignore_errors=True)
        if transaction_started:
            _end_transaction()


def remove_legacy_pot_provider_files(YTDL_module) -> None:
    """Remove obsolete PO Provider artifacts from yt-dlp's portable directory."""
    # TODO(Sakamoto): Remove this temporary compatibility cleanup after legacy
    # installations have had sufficient time to migrate away from PO Provider.
    target_dir = _portable_target_dir(YTDL_module)
    provider_dir = os.path.join(target_dir, "bgutil-ytdlp-pot-provider")
    plugin_path = os.path.join(
        target_dir, "yt-dlp-plugins", "bgutil-ytdlp-pot-provider.zip"
    )
    try:
        if os.path.isdir(provider_dir):
            shutil.rmtree(provider_dir)
            print(f"Removed obsolete PO Provider directory: {provider_dir}")
        if os.path.isfile(plugin_path):
            os.remove(plugin_path)
            print(f"Removed obsolete PO Provider plugin: {plugin_path}")
    except OSError as e:
        print(f"Unable to remove obsolete PO Provider artifacts: {e}", file=sys.stderr)


class _UpdateLock:
    """Share the main application's named mutex without importing old code."""
    def __init__(self, target_dir, scope="queue"):
        normalized_dir = os.path.normcase(os.path.abspath(target_dir))
        target_id = hashlib.sha256(normalized_dir.encode("utf-8")).hexdigest()[:24]
        self._name = f"Local\\YTDL-{scope}-{target_id}"
        self._handle = None

    def acquire(self, timeout=60):
        if platform.system() != "Windows":
            raise RuntimeError("Application update locking is only supported on Windows.")
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p)
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
        kernel32.CloseHandle.restype = ctypes.c_bool
        deadline = time.monotonic() + timeout
        while True:
            handle = kernel32.CreateMutexW(None, False, self._name)
            if not handle:
                raise OSError(f"Unable to create the updater lock (Win32 error {ctypes.get_last_error()}).")
            if ctypes.get_last_error() != 183:
                self._handle = handle
                return
            kernel32.CloseHandle(handle)
            if time.monotonic() >= deadline:
                raise TimeoutError("Another YTDL process is still using the application or its portable tools.")
            time.sleep(0.1)

    def release(self):
        if self._handle is None:
            return
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
            kernel32.CloseHandle.restype = ctypes.c_bool
            kernel32.CloseHandle(self._handle)
        finally:
            self._handle = None


def _load_updated_ytdl(app_dir):
    """Execute the installed source, bypassing cached modules and bytecode."""
    module_path = os.path.join(app_dir, "YTDL.py")
    spec = importlib.util.spec_from_file_location("YTDL", module_path)
    module = importlib.util.module_from_spec(spec)
    previous_module = sys.modules.get("YTDL")
    sys.modules["YTDL"] = module
    try:
        with open(module_path, "rb") as source:
            exec(compile(source.read(), module_path, "exec"), module.__dict__)
    except BaseException:
        if previous_module is None:
            sys.modules.pop("YTDL", None)
        else:
            sys.modules["YTDL"] = previous_module
        raise
    return module


def _cleanup_production_updater(app_dir):
    """Discard the temporary updater once a production update has completed."""
    app_dir = os.path.abspath(app_dir)
    if os.path.exists(os.path.join(app_dir, ".gitignore")):
        return
    updater_path = os.path.join(app_dir, "self_update.py")
    try:
        os.remove(updater_path)
        print("Removed temporary self_update.py.")
    except FileNotFoundError:
        pass
    except OSError as error:
        print(f"Unable to remove temporary self_update.py: {error}", file=sys.stderr)


def program_files_update(discord_endpoint: str, app_dir: str):
    """Validate a release in a staging directory before replacing app files."""
    app_dir = os.path.abspath(app_dir)
    if not os.path.isdir(app_dir):
        report_error_updater(f"Application directory does not exist: {app_dir}", discord_endpoint)
        return False
    api_url = "https://api.github.com/repos/minhung1126/YTDL"
    stage_dir = None
    backup_dir = None
    replaced_files = []
    original_files = set()
    discard_backup = True
    queue_lock = None
    maintenance_lock = None

    try:
        print("Fetching latest release information...")
        selected_tag = os.environ.get('YTDL_UPDATE_TAG')
        if selected_tag and not re.fullmatch(r'v\d{4}\.\d{2}\.\d{2}\.\d{2}', selected_tag):
            raise ValueError('Invalid selected release tag.')
        release_path = f'tags/{selected_tag}' if selected_tag else 'latest'
        resp = _http_get_with_retry(f"{api_url}/releases/{release_path}", timeout=10)
        release_data = resp.json()
        expected_tag = selected_tag or release_data['tag_name']
        if not isinstance(expected_tag, str) or not re.fullmatch(r'v\d{4}\.\d{2}\.\d{2}\.\d{2}', expected_tag):
            raise ValueError('Release metadata has no valid version tag.')
        if selected_tag and release_data.get('tag_name') != selected_tag:
            raise ValueError('Release metadata does not match the selected tag.')
        zipfile_url = release_data['zipball_url']
        print(f'Release zip url: {zipfile_url}')

        print("Downloading latest release zip...")
        zipfile_content_resp = _http_get_with_retry(zipfile_url, timeout=(10, 60))
        zipfile_content = io.BytesIO(zipfile_content_resp.content)

        to_extract_filenames = ["YTDL.py", "YTDL_mul.py"]
        final_extract_list = [f for f in to_extract_filenames if os.path.exists(os.path.join(app_dir, f))]
        if "YTDL.py" not in final_extract_list:
            final_extract_list.append("YTDL.py")

        stage_dir = tempfile.mkdtemp(prefix=".ytdl-program-update-", dir=app_dir)
        backup_dir = tempfile.mkdtemp(prefix=".ytdl-program-backup-", dir=app_dir)
        print("Validating updated program files...")
        with ZipFile(zipfile_content, 'r') as zipfile:
            archive_members = zipfile.infolist()
            for filename in final_extract_list:
                matches = [
                    member for member in archive_members
                    if not member.is_dir() and os.path.basename(member.filename) == filename
                ]
                if len(matches) != 1:
                    raise RuntimeError(
                        f"Release archive must contain exactly one {filename}; found {len(matches)}."
                    )
                file_content = zipfile.read(matches[0])
                compile(file_content.decode("utf-8"), filename, "exec")
                if filename == 'YTDL.py' and expected_tag:
                    tree = ast.parse(file_content, filename=filename)
                    versions = [node.value.value for node in tree.body
                                if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
                                and any(isinstance(target, ast.Name) and target.id == '__version__'
                                        for target in node.targets)]
                    if versions != [expected_tag]:
                        raise ValueError('Downloaded program version does not match the selected release tag.')
                with open(os.path.join(stage_dir, filename), "wb") as staged_file:
                    staged_file.write(file_content)

        queue_lock = _UpdateLock(app_dir)
        queue_lock.acquire()
        print("Replacing program files...")
        discard_backup = False
        _replace_staged_files(
            stage_dir, app_dir, backup_dir, final_extract_list, replaced_files, original_files,
        )
        YTDL = _load_updated_ytdl(app_dir)
        maintenance_lock = _UpdateLock(_portable_target_dir(YTDL), scope="maintenance")
        maintenance_lock.acquire()
        remove_legacy_pot_provider_files(YTDL)
        ensure_portable_deno(YTDL, discord_endpoint)
        update_ffmpeg(YTDL, discord_endpoint)
        discard_backup = True
    except BaseException as error:
        error_message = f"Failed to install or initialize program files.\n{traceback.format_exc()}"
        if backup_dir:
            rollback_errors = _rollback_replaced_files(
                app_dir, backup_dir, replaced_files, original_files,
            )
            discard_backup = not rollback_errors
            if rollback_errors:
                error_message += (
                    f"\nRollback failed: {'; '.join(rollback_errors)}"
                    f"\nOriginal program files are retained in {backup_dir}."
                )
        report_error_updater(error_message, discord_endpoint)
        if not isinstance(error, Exception):
            raise
        return False
    finally:
        if stage_dir:
            shutil.rmtree(stage_dir, ignore_errors=True)
        if backup_dir and discard_backup:
            shutil.rmtree(backup_dir, ignore_errors=True)
        if maintenance_lock:
            maintenance_lock.release()
        if queue_lock:
            queue_lock.release()
    
    # --- Final Cleanup ---
    print("==================================================")
    print("Update process completed.")
    print("Non-critical errors might have occurred. Please check the log.")
    print("==================================================")

    print("Cleaning up...")
    pycache_dir = os.path.join(app_dir, "__pycache__")
    if os.path.exists(pycache_dir):
        try:
            shutil.rmtree(pycache_dir)
            print("Removed __pycache__ directory.")
        except OSError as e:
            print(f"Error removing __pycache__: {e}")

    _cleanup_production_updater(app_dir)
    return True

def main():
    _start_cancellation_listener()
    if len(sys.argv) > 1 and sys.argv[1] == "--ensure-ffmpeg":
        discord_endpoint = sys.argv[2] if len(sys.argv) > 2 else DEFAULT_DISCORD_REPORT_ENDPOINT
        try:
            import YTDL
        except Exception:
            report_error_updater(
                f"Failed to import YTDL.py for FFmpeg repair.\n{traceback.format_exc()}",
                discord_endpoint,
                "FFmpeg update",
            )
            sys.exit(1)
        succeeded = update_ffmpeg(YTDL, discord_endpoint)
        if succeeded:
            _cleanup_production_updater(_config_value(YTDL, "_APP_DIR", os.path.dirname(os.path.abspath(__file__))))
        sys.exit(0 if succeeded else 1)

    if len(sys.argv) > 1 and sys.argv[1] == "--ensure-deno":
        discord_endpoint = sys.argv[2] if len(sys.argv) > 2 else DEFAULT_DISCORD_REPORT_ENDPOINT
        try:
            import YTDL
        except Exception:
            report_error_updater(
                f"Failed to import YTDL.py for Deno setup.\n{traceback.format_exc()}",
                discord_endpoint,
                "Deno update",
            )
            sys.exit(1)
        succeeded = bool(ensure_portable_deno(YTDL, discord_endpoint))
        if succeeded:
            _cleanup_production_updater(_config_value(YTDL, "_APP_DIR", os.path.dirname(os.path.abspath(__file__))))
        sys.exit(0 if succeeded else 1)

    caller_script_path = sys.argv[1] if len(sys.argv) > 1 else None
    discord_endpoint = sys.argv[2] if len(sys.argv) > 2 else DEFAULT_DISCORD_REPORT_ENDPOINT
    app_dir = sys.argv[3] if len(sys.argv) > 3 else os.path.dirname(
        os.path.abspath(caller_script_path or __file__)
    )
    launch_cwd = sys.argv[4] if len(sys.argv) > 4 else app_dir

    update_succeeded = program_files_update(discord_endpoint, app_dir)

    if not update_succeeded:
        print("Update failed. The application will not be restarted.")
        input("Press ENTER to exit.")
        sys.exit(1)

    print("Update complete. Restarting application...")
    if caller_script_path and os.path.exists(caller_script_path):
        try:
            restart_cwd = launch_cwd if os.path.isdir(launch_cwd) else app_dir
            restart_env = os.environ.copy()
            restart_env["PYTHONDONTWRITEBYTECODE"] = "1"
            subprocess.Popen([sys.executable, "-B", caller_script_path], cwd=restart_cwd, env=restart_env)
            sys.exit(0)
        except Exception:
            error_message = f"Failed to restart the application at {caller_script_path}.\n{traceback.format_exc()}"
            report_error_updater(error_message, discord_endpoint)
            input("Press ENTER to exit.")
    else:
        error_message = f"Could not restart application: Invalid path provided ('{caller_script_path}')."
        report_error_updater(error_message, discord_endpoint)
        input("Press ENTER to exit.")

if __name__ == "__main__":
    main()
