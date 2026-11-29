"""One cancellable search worker; only the latest requested song reaches the UI."""
import logging
import threading

from PyQt6.QtCore import QThread, pyqtSignal

from .lyrics import LyricsFinder, SearchCancelled
from .styles import normalized_source_order

LOG = logging.getLogger("moonlyrics.lyrics")


class LyricsWorker(QThread):
    result_ready = pyqtSignal(int, object, str)
    candidates_ready = pyqtSignal(int, list)
    cache_cleared = pyqtSignal(bool)
    retry_delays = (2., 6.)

    def __init__(self, parent=None, cache_dir=None):
        super().__init__(parent)
        self.cache_dir = cache_dir
        self.clear_requested = False
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.latest = 0
        self.pending = None

    def request(self, request_id, track, storefront, force=False, source_order=None):
        args = (track, storefront, force, normalized_source_order(source_order))
        self._enqueue(request_id, "find" if track else None, args)

    def search_manual(self, request_id, keyword, source_order):
        self._enqueue(request_id, "search_manual", (keyword, normalized_source_order(source_order)))

    def select_candidate(self, request_id, track, storefront, source_order, choice):
        self._enqueue(request_id, "apply_candidate", (track, storefront, normalized_source_order(source_order), choice))

    def import_local(self, request_id, track, storefront, source_order, path):
        self._enqueue(request_id, "import_local_lyrics", (track, storefront, normalized_source_order(source_order), path))

    def _enqueue(self, request_id, command, args):
        with self.lock:
            self.latest = request_id
            self.pending = (request_id, command, args) if command else None
            self.wake.set()

    def stop(self):
        self.requestInterruption(); self.wake.set()

    def clear_cache(self):
        with self.lock:
            self.clear_requested = True
            self.pending = None
            self.wake.set()

    def _run_manual(self, finder, request_id, command, args, cancelled):
        try:
            result = getattr(finder, command)(*args, cancelled=cancelled)
        except SearchCancelled:
            return
        except Exception:
            LOG.exception("Manual lyric request failed: %s", command)
            if not cancelled():
                self.result_ready.emit(request_id, None, "歌词操作失败，请重试")
            return
        if cancelled():
            return
        if command == "search_manual":
            self.candidates_ready.emit(request_id, result)
        else:
            self.result_ready.emit(request_id, *result)

    def run(self):
        finder = LyricsFinder(cache_dir=self.cache_dir)
        try:
            while not self.isInterruptionRequested():
                self.wake.wait()
                with self.lock:
                    job, self.pending = self.pending, None
                    clear, self.clear_requested = self.clear_requested, False
                    self.wake.clear()
                if clear:
                    self.cache_cleared.emit(finder.clear_cache())
                if job is None:
                    continue
                request_id, command, args = job
                cancelled = lambda: self.isInterruptionRequested() or request_id != self.latest or self.clear_requested
                if command != "find":
                    if not cancelled():
                        self._run_manual(finder, request_id, command, args, cancelled)
                    continue
                track, storefront, force, source_order = args
                LOG.info("Lyric match started: request=%s duration=%.2f order=%s", request_id, track.duration, ">".join(source_order))
                for attempt, delay in enumerate((0.,) + self.retry_delays):
                    # A new song, manual retry or shutdown wakes this wait immediately.
                    if (delay and self.wake.wait(delay)) or cancelled():
                        break
                    try:
                        document, message = finder.find(track, storefront, cancelled, force and attempt == 0, source_order)
                    except SearchCancelled:
                        break
                    except Exception:
                        LOG.exception("Lyric search failed")
                        finder.retryable = True
                        document, message = None, "歌词匹配失败，可点击重新匹配"
                    if cancelled():
                        break
                    LOG.info("Lyric match result: request=%s attempt=%s found=%s source=%s lines=%s message=%s",
                             request_id, attempt + 1, document is not None, document.source if document else "",
                             len(document.lines) if document else 0, message)
                    if document is not None or not finder.retryable or attempt == len(self.retry_delays):
                        if document is None and attempt:
                            message += f"（已重试 {attempt} 次）"
                        self.result_ready.emit(request_id, document, message)
                        choices = getattr(finder, "last_choices", ())
                        self.candidates_ready.emit(request_id, list(choices) if isinstance(choices, (list, tuple)) else [])
                        break
                    self.result_ready.emit(request_id, None,
                                           f"{message}；{self.retry_delays[attempt]:g} 秒后自动重试（{attempt + 1}/{len(self.retry_delays)}）")
        finally:
            finder.close()
