from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler
import threading

# Event types that can change what's on disk (watchdog also emits opened/closed)
_CHANGE_EVENTS = {"created", "modified", "deleted", "moved"}

# How long a path must be quiet before it is re-indexed. Editors fire several
# events per save; this collapses them into one re-embed of the final content.
DEFAULT_DEBOUNCE_SECONDS = 0.5


class VaultWatcher:
    def __init__(self, vault_path, indexer, debounce_seconds=DEFAULT_DEBOUNCE_SECONDS):
        self.vault_path = vault_path
        self.indexer = indexer
        self.debounce_seconds = debounce_seconds
        self._observer = None

    def start(self):
        """Start watching in the background and return immediately."""
        self._observer = Observer()
        self._observer.schedule(
            VaultHandler(self.indexer, self.debounce_seconds),
            path=str(self.vault_path),
            recursive=True,
        )
        self._observer.start()
        print("Watcher started successfully.")

    def stop(self):
        if self._observer is not None:
            self._observer.stop()
            self._observer.join()
            self._observer = None


class VaultHandler(FileSystemEventHandler):
    """Turns filesystem events into debounced `indexer.sync_path` calls.

    Event types are deliberately not trusted: whatever happened to a path, the
    indexer re-checks the disk and reconciles. A move is just its two paths.
    """

    def __init__(self, indexer, debounce_seconds=DEFAULT_DEBOUNCE_SECONDS):
        self.indexer = indexer
        self.debounce_seconds = debounce_seconds
        self._timers = {}
        self._lock = threading.Lock()

    def on_any_event(self, event):
        if event.event_type not in _CHANGE_EVENTS:
            return
        paths = [event.src_path]
        if event.event_type == "moved":
            paths.append(event.dest_path)
        for path in paths:
            if self._is_relevant(path, event.is_directory):
                self._schedule(str(path))

    def _is_relevant(self, path, is_directory):
        # Folder events matter (a moved/deleted folder carries its notes with it),
        # but not hidden ones like .obsidian/
        if is_directory:
            return self.indexer.is_visible_path(path)
        return self.indexer.is_note_path(path)

    def _schedule(self, path):
        with self._lock:
            pending = self._timers.pop(path, None)
            if pending is not None:
                pending.cancel()
            timer = threading.Timer(self.debounce_seconds, self._fire, args=(path,))
            timer.daemon = True
            self._timers[path] = timer
            timer.start()

    def _fire(self, path):
        with self._lock:
            # A newer event may have replaced this timer as we fired; leave that one be
            if self._timers.get(path) is threading.current_thread():
                del self._timers[path]
        try:
            self.indexer.sync_path(path)
        except Exception as e:
            # One unreadable file must not kill the watcher
            print(f"Failed to re-index {path}: {e}")
