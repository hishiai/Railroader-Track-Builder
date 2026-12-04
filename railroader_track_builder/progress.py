from time import monotonic

from qgis.core import QgsApplication, QgsFeedback, QgsProxyProgressTask
from qgis.gui import QgsMapToolExtent
from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtWidgets import QApplication, QProgressDialog

from . import PLUGIN_NAME
from .exporter.terrain import ExportCancelled


class Progress:
    def __init__(self, parent, title):
        self.feedback = QgsFeedback()
        self.dialog = QProgressDialog(title, "キャンセル", 0, 100, parent)
        self.dialog.setWindowTitle(PLUGIN_NAME)
        self.dialog.setWindowModality(Qt.ApplicationModal)
        self.dialog.setAutoClose(False)
        self.dialog.setAutoReset(False)
        self.dialog.canceled.connect(self.feedback.cancel)
        self.task = QgsProxyProgressTask(title, True)
        self.task.canceled.connect(self.feedback.cancel)
        QgsApplication.taskManager().addTask(self.task)
        self.start = 0
        self.end = 100
        self.last_update = 0.0
        self.dialog.show()

    def _update(self, value):
        self.task.setProxyProgress(value)
        self.dialog.setValue(value)

    def phase(self, label, start, end):
        self.start, self.end = start, end
        self.dialog.setLabelText(label)
        self._update(start)
        self.check(force=True)

    def span(self, start, end):
        return ProgressSpan(self, start, end)

    def set_label(self, label):
        self.dialog.setLabelText(label)

    def check(self, index=None, count=None, *, force=False):
        now = monotonic()
        if force or now - self.last_update > 0.05:
            self.last_update = now
            if index is not None and count:
                self._update(self.start + int((self.end - self.start) * index / count))
            QApplication.processEvents()
        if self.feedback.isCanceled() or self.dialog.wasCanceled():
            raise ExportCancelled()

    def finish(self, success):
        if success:
            self.task.setProxyProgress(100)
        self.task.finalize(success)
        self.dialog.reset()
        self.dialog.deleteLater()


class ProgressSpan:
    def __init__(self, progress, start, end):
        self.progress = progress
        self.start, self.end = start, end
        self.feedback = progress.feedback

    def _percent(self, value):
        return self.start + (self.end - self.start) * value / 100

    def phase(self, label, start, end):
        self.progress.phase(label, int(self._percent(start)), int(self._percent(end)))

    def span(self, start, end):
        return ProgressSpan(self.progress, self._percent(start), self._percent(end))

    def check(self, *args, **kwargs):
        self.progress.check(*args, **kwargs)

    def set_label(self, label):
        self.progress.set_label(label)


class RectangleTool(QgsMapToolExtent):
    canceled = pyqtSignal()

    def canvasPressEvent(self, event):
        if event.button() == Qt.RightButton:
            self.canceled.emit()
        else:
            super().canvasPressEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.canceled.emit()
        else:
            super().keyPressEvent(event)


