import sys
sys.dont_write_bytecode = True

import os
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import shutil
import traceback
import threading
import queue
import tkinter as tk
from tkinter import ttk, scrolledtext, messagebox
import YTDL 

# --- UI Text Dictionary ---
UI_TEXT = {
    "window_title": "YouTube 網址自動下載器 | YouTube URL Auto-Downloader",
    "instructions": "點擊「開始偵測」後，程式會自動尋找您複製的 YouTube 網址。\n網址會顯示在下方列表中，您可以隨時點擊「全部下載」。",
    "detected_urls": "偵測到的網址 | Detected URLs",
    "start_detecting": "開始偵測 | Start Detecting",
    "stop_detecting": "停止偵測 | Stop Detecting",
    "download_all": "全部下載 | Download All",
    "status_ready": "就緒。請點擊「開始偵測」。 | Ready. Click 'Start Detecting' to begin.",
    "status_stopped": "已停止。點擊「開始偵測」以繼續。 | Stopped. Click 'Start Detecting' to resume.",
    "status_watching": "正在偵測剪貼簿中的網址... | Detecting URLs in clipboard...",
    "status_starting_download": "開始下載流程... | Starting download process...",
    "status_processing_meta": "正在處理 {count} 個網址的元數據... | Processing {count} URLs for metadata...",
    "status_processing_meta_item": "正在取得元數據 ({i}/{total}): {title}... | Fetching metadata ({i}/{total}): {title}...",
    "status_meta_done": "元數據處理完畢，開始下載... | Metadata processed. Starting downloads...",
    "status_downloading": "正在下載 ({i}/{total}): {title}... | Downloading ({i}/{total}): {title}...",
    "status_downloading_live": "正在從頭下載直播 ({i}/{total}): {title}... | Downloading live from start ({i}/{total}): {title}...",
    "status_waiting_live_end": "直播已結束，等待回放就緒 ({i}/{total}): {title}... | Live ended; waiting for replay ({i}/{total}): {title}...",
    "status_downloading_vod_after_live": "直播已結束，改下載完整回放 ({i}/{total}): {title}... | Live ended; downloading VOD replay ({i}/{total}): {title}...",
    "status_all_done": "所有下載已完成！可開始新一輪任務。 | All downloads complete! Ready for next session.",
    "status_batch_done": "本次成功 {successful} 個，失敗 {failed} 個，仍待處理 {remaining} 個。 | Successful: {successful}; failed: {failed}; pending: {remaining}.",
    "status_batch_cancelled": "已停止；本次成功 {successful} 個，失敗 {failed} 個，仍待處理 {remaining} 個。 | Stopped; successful: {successful}; failed: {failed}; pending: {remaining}.",
    "status_startup": "正在準備執行環境… | Preparing download environment…",
    "status_stopping": "正在停止，等待目前程序安全結束… | Stopping; waiting for the current process to finish safely…",
    "status_error": "發生錯誤（錯誤代碼：{error_id}）。 | An error occurred (Error ID: {error_id}).",
    "status_clipboard_error": "錯誤：無法存取剪貼簿（錯誤代碼：{error_id}）。 | Error: Could not access clipboard (Error ID: {error_id}).",
    "msg_download_in_progress_title": "下載進行中 | Download In Progress",
    "msg_download_in_progress_body": "一個下載任務正在執行中。 | A download process is already running.",
    "msg_no_urls_title": "沒有網址 | No URLs",
    "msg_no_urls_body": "尚未偵測到任何網址。 | No URLs have been detected yet.",
    "msg_quit_title": "退出 | Quit",
    "msg_quit_body": "下載正在進行中，您確定要退出嗎？ | A download is in progress. Are you sure you want to quit?",
    "msg_startup_quit_body": "正在準備執行環境，您確定要停止並退出嗎？ | Environment setup is in progress. Stop and quit?",
    "msg_fatal_error_title": "嚴重錯誤 | Fatal Error",
    "msg_fatal_error_body": "啟動時發生嚴重錯誤。\n詳細錯誤：{detail}\n錯誤代碼：{error_id}\n\nA critical error occurred on startup.",
    "msg_download_error_body": "下載流程發生未預期的嚴重錯誤。\n詳細錯誤：{detail}\n錯誤代碼：{error_id}\n\nA critical error occurred during download.",
    "msg_discard_error_title": "清除佇列失敗 | Failed to Discard Queue",
    "msg_resume_download_title": "繼續下載 | Resume Download",
    "msg_resume_download_body": "偵測到未完成的下載任務。選擇「稍後」或關閉此視窗會保留任務；「捨棄任務」會刪除待處理佇列。 | Continue now, keep for later, or discard the pending queue?"
}

class ClipboardWatcherApp:
    MAX_CLIPBOARD_CONSECUTIVE_ERRORS = 3
    MAX_BATCH_ERROR_POPUPS = 3

    def __init__(self, master):
        self.master = master
        master.title(UI_TEXT["window_title"])
        master.geometry("750x550")
        master.resizable(False, False)

        self.is_watching = False
        self.detected_urls = {}
        self.clipboard_after_id = None
        self.download_thread = None
        self.startup_thread = None
        self._cancel_download = threading.Event()
        self._ui_events = queue.Queue()
        self._closing = False
        self._clipboard_backend = None
        self._clipboard_failures = 0
        self._batch_popup_count = 0
        self._suppressed_batch_errors = []
        self._queue_lock = YTDL.YTDLManager.acquire_queue_lock()

        try:
            self.setup_widgets()
            self.watch_button.config(state=tk.DISABLED)
            self.download_button.config(state=tk.DISABLED)
            self.status_var.set(UI_TEXT["status_startup"])
            self.master.protocol("WM_DELETE_WINDOW", self.on_closing)
            self.master.after(50, self._process_ui_events)
            self.master.after(0, self._start_startup_maintenance)
        except Exception:
            self._queue_lock.release()
            self._queue_lock = None
            raise

    def _start_startup_maintenance(self):
        if self._closing:
            return
        self.startup_thread = threading.Thread(target=self._startup_worker, daemon=True)
        self.startup_thread.start()

    def _startup_worker(self):
        try:
            result = YTDL.YTDLManager.run_startup_maintenance(
                lambda message: self._post_ui_event("status", message),
                cancel_event=self._cancel_download,
            )
            if result.get("restart"):
                self._post_ui_event("startup_restart")
                return
            if self._cancel_download.is_set():
                return
            self._post_ui_event("status", "正在檢查剪貼簿支援… | Checking clipboard support…")
            YTDL.DependencyManager.check_and_install(
                "pyperclip", cancel_event=self._cancel_download,
            )
            import pyperclip
            if self._cancel_download.is_set():
                return
            self._clipboard_backend = pyperclip
            self._post_ui_event("startup_done")
        except InterruptedError:
            pass
        except Exception as e:
            error_id = YTDL.Logger.report_error(
                f"A critical error occurred on startup: {e}",
                ctx=YTDL.ErrorContext(
                    operation="GUI startup",
                    traceback_str=traceback.format_exc(),
                    exception=e,
                ),
            )
            self._post_ui_event("startup_error", str(e), error_id)

    def check_and_handle_existing_meta(self):
        """Check if there are unfinished downloads and ask user if they want to continue."""
        if YTDL.YTDLManager.has_pending_work():
            self._replace_url_display(YTDL.YTDLManager.pending_urls())
            result = self._show_resume_dialog(
                UI_TEXT["msg_resume_download_title"],
                UI_TEXT["msg_resume_download_body"]
            )
            if result == "discard":
                try:
                    shutil.rmtree(YTDL.Config.META_DIR)
                    self._replace_url_display([])
                except Exception as e:
                    error_id = YTDL.Logger.report_error(
                        f"Failed to delete meta directory: {YTDL.Config.META_DIR}",
                        ctx=YTDL.ErrorContext(
                            operation="Discard pending queue",
                            traceback_str=traceback.format_exc(),
                            exception=YTDL.MetadataError(str(e)),
                            extra={"Directory": YTDL.Config.META_DIR},
                        ),
                    )
                    messagebox.showerror(
                        UI_TEXT["msg_discard_error_title"],
                        f"無法刪除暫存佇列。\n詳細錯誤：{e}\n錯誤代碼：{error_id}",
                        parent=self.master,
                    )
            elif result == "continue":
                # Resume: start downloading from existing meta files
                self.master.after(100, self._resume_from_meta)
    
    def _show_resume_dialog(self, title, message):
        dialog = tk.Toplevel(self.master)
        dialog.title(title)
        dialog.transient(self.master)
        dialog.grab_set()
        
        # Center the dialog
        dialog.geometry("560x200")
        dialog.resizable(False, False)
        
        # Message
        msg_label = ttk.Label(dialog, text=message, wraplength=510, justify=tk.CENTER, padding="20")
        msg_label.pack(expand=True)
        
        # Button frame
        btn_frame = ttk.Frame(dialog, padding="10")
        btn_frame.pack(side=tk.BOTTOM, fill=tk.X)
        
        result = ["later"]
        
        def on_later():
            result[0] = "later"
            dialog.destroy()
        
        def on_continue():
            result[0] = "continue"
            dialog.destroy()

        def on_discard():
            result[0] = "discard"
            dialog.destroy()
        
        continue_btn = ttk.Button(btn_frame, text="繼續 | Continue", command=on_continue)
        continue_btn.pack(side=tk.LEFT, padx=5, expand=True, fill=tk.X)
        
        later_btn = ttk.Button(btn_frame, text="稍後 | Later", command=on_later)
        later_btn.pack(side=tk.LEFT, padx=5, expand=True, fill=tk.X)
        discard_btn = ttk.Button(btn_frame, text="捨棄任務 | Discard Queue", command=on_discard)
        discard_btn.pack(side=tk.LEFT, padx=5, expand=True, fill=tk.X)
        
        continue_btn.focus_set()
        dialog.bind('<Return>', lambda e: on_continue())
        dialog.bind('<Escape>', lambda e: on_later())
        dialog.protocol("WM_DELETE_WINDOW", on_later)
        
        self.master.wait_window(dialog)
        return result[0]
    
    def setup_widgets(self):
        main_frame = ttk.Frame(self.master, padding="10")
        main_frame.pack(fill=tk.BOTH, expand=True)

        style = ttk.Style(self.master)
        style.configure("Instructions.TLabel", font=("Microsoft JhengHei UI", 10))

        instructions_label = ttk.Label(main_frame, text=UI_TEXT["instructions"], justify=tk.LEFT, relief=tk.RIDGE, padding="5", style="Instructions.TLabel")
        instructions_label.pack(fill=tk.X, pady=(0, 10))

        button_frame = ttk.Frame(main_frame)
        button_frame.pack(fill=tk.X, pady=5)

        self.watch_button = ttk.Button(button_frame, text=UI_TEXT["start_detecting"], command=self.toggle_watching)
        self.watch_button.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=5)

        self.download_button = ttk.Button(button_frame, text=UI_TEXT["download_all"], command=self.start_download)
        self.download_button.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=5)

        url_frame = ttk.LabelFrame(main_frame, text=UI_TEXT["detected_urls"])
        url_frame.pack(fill=tk.BOTH, expand=True, pady=5)

        self.url_text = scrolledtext.ScrolledText(url_frame, wrap=tk.WORD, height=15)
        self.url_text.pack(fill=tk.BOTH, expand=True, padx=5, pady=5)
        self.url_text.config(state=tk.DISABLED)

        self.status_var = tk.StringVar()
        self.status_var.set(UI_TEXT["status_ready"])
        status_bar = ttk.Label(self.master, textvariable=self.status_var, relief=tk.SUNKEN, anchor=tk.W, padding="2 5")
        status_bar.pack(side=tk.BOTTOM, fill=tk.X)

    def toggle_watching(self):
        if self.is_watching:
            self.is_watching = False
            if self.clipboard_after_id:
                self.master.after_cancel(self.clipboard_after_id)
            self.watch_button.config(text=UI_TEXT["start_detecting"])
            self.status_var.set(UI_TEXT["status_stopped"])
        else:
            self.is_watching = True
            self._clipboard_failures = 0
            try:
                self._clipboard_backend.copy('')  # Clear clipboard
            except Exception as e:
                YTDL.logging.warning("Unable to clear clipboard when starting watcher: %s", e)
            self.watch_button.config(text=UI_TEXT["stop_detecting"])
            self.status_var.set(UI_TEXT["status_watching"])
            self.poll_clipboard()

    def poll_clipboard(self):
        if not self.is_watching:
            return
        try:
            current_clipboard = self._clipboard_backend.paste()
            self._clipboard_failures = 0
            if current_clipboard:
                found_urls = YTDL.Config.extract_youtube_urls(current_clipboard)
                for url in found_urls:
                    if url not in self.detected_urls:
                        self.detected_urls[url] = None
                        self.update_url_display(url)
        except Exception as e:
            failures = getattr(self, "_clipboard_failures", 0) + 1
            self._clipboard_failures = failures
            if failures < self.MAX_CLIPBOARD_CONSECUTIVE_ERRORS:
                YTDL.logging.warning(
                    "Transient clipboard read failure (%s/%s): %s",
                    failures,
                    self.MAX_CLIPBOARD_CONSECUTIVE_ERRORS,
                    e,
                )
                self.clipboard_after_id = self.master.after(1000, self.poll_clipboard)
                return
            self.toggle_watching()
            error_id = YTDL.Logger.report_error(
                f"Failed to access clipboard after {failures} attempts: {e}",
                ctx=YTDL.ErrorContext(
                    operation="Poll clipboard",
                    traceback_str=traceback.format_exc(),
                    exception=e,
                ),
            )
            self.status_var.set(UI_TEXT["status_clipboard_error"].format(error_id=error_id))
            return
        self.clipboard_after_id = self.master.after(1000, self.poll_clipboard)

    def update_url_display(self, text):
        self.url_text.config(state=tk.NORMAL)
        seq_num = len(self.detected_urls)
        self.url_text.insert(tk.END, f"{seq_num}. {text}\n")
        self.url_text.see(tk.END)
        self.url_text.config(state=tk.DISABLED)

    def _replace_url_display(self, urls):
        self.detected_urls.clear()
        self.url_text.config(state=tk.NORMAL)
        self.url_text.delete(1.0, tk.END)
        self.url_text.config(state=tk.DISABLED)
        for url in urls:
            if url not in self.detected_urls:
                self.detected_urls[url] = None
                self.update_url_display(url)

    def _schedule_error_popup(self, error_msg):
        self._post_ui_event("error", error_msg)

    def _post_ui_event(self, event_type, *payload):
        """Send UI work from a worker thread to Tk's main event loop."""
        self._ui_events.put((event_type, payload))

    def _process_ui_events(self):
        try:
            while True:
                event_type, payload = self._ui_events.get_nowait()
                if event_type == "status" and not self._closing:
                    self.status_var.set(payload[0])
                elif event_type == "startup_done" and not self._closing:
                    self.watch_button.config(state=tk.NORMAL)
                    self.download_button.config(state=tk.NORMAL)
                    self.status_var.set(UI_TEXT["status_ready"])
                    self.check_and_handle_existing_meta()
                elif event_type == "startup_restart" and not self._closing:
                    self._closing = True
                    self._wait_for_download_then_close()
                elif event_type == "startup_error" and not self._closing:
                    detail = payload[0] if len(payload) > 0 else "Unknown error"
                    error_id = payload[1] if len(payload) > 1 else "N/A"
                    messagebox.showerror(
                        UI_TEXT["msg_fatal_error_title"],
                        UI_TEXT["msg_fatal_error_body"].format(detail=detail, error_id=error_id),
                        parent=self.master,
                    )
                    self._closing = True
                    self._wait_for_download_then_close()
                elif event_type == "error" and not self._closing:
                    popup_count = getattr(self, "_batch_popup_count", 0)
                    if popup_count < self.MAX_BATCH_ERROR_POPUPS:
                        self._batch_popup_count = popup_count + 1
                        messagebox.showwarning(
                            "下載失敗 | Download Failed",
                            f"錯誤原因 | Error Reason:\n{payload[0]}",
                            parent=self.master,
                        )
                    else:
                        if not hasattr(self, "_suppressed_batch_errors"):
                            self._suppressed_batch_errors = []
                        self._suppressed_batch_errors.append(str(payload[0]))
                elif event_type == "batch_result" and not self._closing:
                    result, pending_urls = payload
                    self._replace_url_display(pending_urls)
                    summary_key = "status_batch_cancelled" if result.cancelled else "status_batch_done"
                    self.status_var.set(UI_TEXT[summary_key].format(
                        successful=result.successful,
                        failed=result.failed,
                        remaining=result.remaining,
                    ))
                    suppressed = list(getattr(self, "_suppressed_batch_errors", ()))
                    self._batch_popup_count = 0
                    self._suppressed_batch_errors = []
                    if suppressed:
                        preview_lines = []
                        for item in suppressed[:10]:
                            lines = [line.strip() for line in item.splitlines() if line.strip()]
                            id_line = next((line for line in lines if "ERR-" in line), "")
                            summary = lines[0] if lines else item
                            if id_line and id_line != summary:
                                preview_lines.append(f"- {summary} ({id_line})")
                            else:
                                preview_lines.append(f"- {summary}")
                        if len(suppressed) > 10:
                            preview_lines.append(f"…另有 {len(suppressed) - 10} 筆錯誤")
                        messagebox.showwarning(
                            "其餘下載失敗摘要 | Additional Download Failures",
                            f"另有 {len(suppressed)} 項失敗未逐一彈窗顯示：\n" + "\n".join(preview_lines),
                            parent=self.master,
                        )
                elif event_type == "download_done" and not self._closing:
                    self.watch_button.config(state=tk.NORMAL)
                    self.download_button.config(state=tk.NORMAL)
        except queue.Empty:
            pass

        if not self._closing:
            self.master.after(50, self._process_ui_events)

    def _resume_from_meta(self):
        """Start downloading from existing meta files (resume flow)."""
        self.start_download()

    def start_download(self):
        if self._closing:
            return
        if self.download_thread and self.download_thread.is_alive():
            messagebox.showwarning(UI_TEXT["msg_download_in_progress_title"], UI_TEXT["msg_download_in_progress_body"])
            return
        if not self.detected_urls and not YTDL.YTDLManager.has_pending_work():
            messagebox.showinfo(UI_TEXT["msg_no_urls_title"], UI_TEXT["msg_no_urls_body"])
            return

        # Stop clipboard watching before clearing state to prevent re-detection
        if self.is_watching:
            self.is_watching = False
            if self.clipboard_after_id:
                self.master.after_cancel(self.clipboard_after_id)
            self.watch_button.config(text=UI_TEXT["start_detecting"])

        self.watch_button.config(state=tk.DISABLED)
        self.download_button.config(state=tk.DISABLED)
        self.status_var.set(UI_TEXT["status_starting_download"])
        self._cancel_download.clear()
        self._batch_popup_count = 0
        self._suppressed_batch_errors = []

        urls_to_download = list(self.detected_urls)

        self.download_thread = threading.Thread(target=self._download_worker, args=(urls_to_download,), daemon=True)
        self.download_thread.start()

    def _on_batch_progress(self, phase, current, total, title):
        phase_keys = {
            "metadata": "status_processing_meta_item",
            "download_live": "status_downloading_live",
            "waiting_live_end": "status_waiting_live_end",
            "download_vod_after_live": "status_downloading_vod_after_live",
        }
        key = phase_keys.get(phase, "status_downloading")
        self._post_ui_event("status", UI_TEXT[key].format(
            i=current, total=total, title=str(title)[:40],
        ))

    def _download_worker(self, urls):
        try:
            result = YTDL.YTDLManager.run_batch(
                urls=urls,
                cancel_event=self._cancel_download,
                progress_callback=self._on_batch_progress,
                error_callback=self._schedule_error_popup,
            )
            self._post_ui_event("batch_result", result, YTDL.YTDLManager.pending_urls())
        except Exception as e:
            error_id = YTDL.Logger.report_error(
                f"A critical error occurred during the download process: {e}",
                ctx=YTDL.ErrorContext(
                    operation="GUI download worker",
                    traceback_str=traceback.format_exc(),
                    exception=e,
                ),
            )
            self._post_ui_event("status", UI_TEXT["status_error"].format(error_id=error_id))
            self._post_ui_event("error", UI_TEXT["msg_download_error_body"].format(detail=e, error_id=error_id))
        finally:
            self._post_ui_event("download_done")

    def on_closing(self):
        if self._closing:
            return
        startup_active = self.startup_thread and self.startup_thread.is_alive()
        download_active = self.download_thread and self.download_thread.is_alive()
        if startup_active or download_active:
            body = UI_TEXT["msg_startup_quit_body"] if startup_active else UI_TEXT["msg_quit_body"]
            if not messagebox.askokcancel(UI_TEXT["msg_quit_title"], body, parent=self.master):
                return
        self._closing = True
        self._cancel_download.set()
        self.is_watching = False
        if self.clipboard_after_id:
            self.master.after_cancel(self.clipboard_after_id)
            self.clipboard_after_id = None
        self.watch_button.config(state=tk.DISABLED)
        self.download_button.config(state=tk.DISABLED)
        self.status_var.set(UI_TEXT["status_stopping"])
        self._wait_for_download_then_close()

    def _wait_for_download_then_close(self):
        workers = (self.startup_thread, self.download_thread)
        if any(worker is not None and worker.is_alive() for worker in workers):
            self.master.after(100, self._wait_for_download_then_close)
            return
        self._close_window()

    def _close_window(self):
        YTDL.Logger.flush_reports()
        if self._queue_lock is not None:
            self._queue_lock.release()
            self._queue_lock = None
        self.master.destroy()

if __name__ == "__main__":
    root = None
    app = None
    YTDL.Logger.setup()
    try:
        root = tk.Tk()
        app = ClipboardWatcherApp(root)
        root.mainloop()
    except YTDL.QueueBusyError as e:
        if root is not None:
            root.withdraw()
            messagebox.showwarning("下載佇列使用中 | Download Queue Busy", str(e), parent=root)
    except Exception as e:
        error_id = YTDL.Logger.report_error(
            f"A critical error occurred on startup: {e}",
            ctx=YTDL.ErrorContext(
                operation="GUI startup",
                traceback_str=traceback.format_exc(),
                exception=e,
            ),
        )
        YTDL.Logger.flush_reports()
        try:
            if root is None:
                root = tk.Tk()
            root.withdraw()
            messagebox.showerror(
                UI_TEXT["msg_fatal_error_title"],
                UI_TEXT["msg_fatal_error_body"].format(detail=e, error_id=error_id),
                parent=root,
            )
        finally:
            sys.exit(1)
    finally:
        if app is not None and app._queue_lock is not None:
            app._cancel_download.set()
            for worker in (app.startup_thread, app.download_thread):
                if worker is not None and worker.is_alive():
                    worker.join()
            YTDL.Logger.flush_reports()
            app._queue_lock.release()
            app._queue_lock = None
