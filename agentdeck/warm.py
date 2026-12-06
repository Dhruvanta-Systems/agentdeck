"""Background warm-up: read the transcripts once, at start, so the first page load does not pay for it.

A big history (thousands of transcripts, gigabytes) takes tens of seconds to read the first time. Doing that
inside the first requests made every poll start its own read and none finish. Instead ONE thread makes ONE pass
over the files the pages use, and until it ends the data endpoints answer at once with how far it has got.
After it, only files that changed are read, and only the bytes added since (see transcripts.summarize_file).
"""
import threading

from . import transcripts as T


class Warmup(object):
    def __init__(self, store):
        self.store = store
        self.done = 0
        self.total = 0
        self.finished = False
        self._thread = None
        self._lock = threading.Lock()

    def start(self):
        """Start the single pass. Calling it again does nothing: there is never a second pass."""
        with self._lock:
            if self._thread is not None:
                return False
            self._thread = threading.Thread(target=self._run, name="agentdeck-warmup", daemon=True)
        self._thread.start()
        return True

    def _run(self):
        try:
            files = self.store.warm_files()
            T.reserve(len(files))  # make room first, or the pass would evict its own start
            self.total = len(files)
            for path in files:
                T.summarize_file(path)
                self.done += 1
        except Exception:  # a broken file must not leave the page waiting for ever
            pass
        finally:
            self.finished = True

    def state(self):
        return {"indexing": not self.finished, "done": self.done, "total": self.total}
