"""Single background worker for a memory-card batch phase."""

from threading import Event, Lock

from PyQt6 import sip
from PyQt6.QtCore import QEvent, QObject, QThread, pyqtSignal, pyqtSlot
from PyQt6.QtWidgets import QApplication


_workspace_lock = Lock()


class BatchGuard(QObject):
    """Keep only one workspace active and cancel it when its owner closes."""

    def __init__(self, panel):
        app = QApplication.instance()
        super().__init__(app)
        self.closed = False
        self.worker = None
        self._watched = []
        if (getattr(app, "_memcard_existing_batches", None)
                or getattr(app, "_memcard_batch_move_active", False)
                or not _workspace_lock.acquire(blocking=False)):
            self.deleteLater()
            raise RuntimeError("Another memory-card batch workspace is already running.")
        if not hasattr(app, "_memcard_workspace_guards"):
            app._memcard_workspace_guards = set()
        app._memcard_workspace_guards.add(self)
        app.aboutToQuit.connect(self._owner_destroyed)
        for obj in (panel, panel.window()):
            if obj not in self._watched:
                obj.installEventFilter(self)
                obj.destroyed.connect(self._owner_destroyed)
                self._watched.append(obj)

    @pyqtSlot()
    def _owner_destroyed(self):
        self.closed = True
        if self.worker is not None:
            self.worker.cancel_event.set()

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.Type.Close, QEvent.Type.DeferredDelete):
            self._owner_destroyed()
        return False

    def release(self):
        for obj in self._watched:
            if not sip.isdeleted(obj):
                obj.removeEventFilter(self)
                obj.destroyed.disconnect(self._owner_destroyed)
        self._watched.clear()
        app = QApplication.instance()
        app.aboutToQuit.disconnect(self._owner_destroyed)
        app._memcard_workspace_guards.discard(self)
        _workspace_lock.release()
        self.deleteLater()


class BatchProgress(QObject):
    def __init__(self, dialog):
        super().__init__(dialog)
        self.dialog = dialog

    @pyqtSlot(object, int, int)
    def update(self, item, done, total):
        name = (getattr(item.item, "directory_id", None)
                or getattr(item.item, "save_id", None)
                or getattr(item.item, "source_path", ""))
        self.dialog.setLabelText(f"{name}: {item.status}\nCancellation stops between items.")
        self.dialog.setValue(done)


class BatchWorker(QThread):
    progress = pyqtSignal(object, int, int)

    def __init__(self, operation):
        super().__init__()
        self.operation = operation
        self.cancel_event = Event()
        self.result = None
        self.error = None

    def run(self):
        try:
            self.result = self.operation(self.cancel_event.is_set, self.progress.emit)
        except Exception as exc:
            self.error = exc
