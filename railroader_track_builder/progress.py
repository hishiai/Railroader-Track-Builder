from time import monotonic

from qgis.core import Qgis, QgsApplication, QgsFeedback, QgsGeometry, QgsProxyProgressTask
from qgis.gui import QgsMapToolExtent, QgsRubberBand
from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import QApplication, QProgressDialog

from . import PLUGIN_NAME
from .exporter.terrain import ExportCancelled


class Progress:
    def __init__(self, parent, title, inline=None):
        self.feedback = QgsFeedback()
        self.inline = inline
        self.dialog = None
        self.task = None
        self.start = 0
        self.end = 100
        self.last_update = 0.0
        if inline is None:
            self.dialog = QProgressDialog(title, "キャンセル", 0, 100, parent)
            self.dialog.setWindowTitle(PLUGIN_NAME)
            self.dialog.setWindowModality(Qt.ApplicationModal)
            self.dialog.setAutoClose(False)
            self.dialog.setAutoReset(False)
            self.dialog.canceled.connect(self.feedback.cancel)
            self.task = QgsProxyProgressTask(title, True)
            self.task.canceled.connect(self.feedback.cancel)
            QgsApplication.taskManager().addTask(self.task)
            self.dialog.show()
        else:
            self.set_label(title)

    def _update(self, value):
        if self.dialog is not None:
            self.task.setProxyProgress(value)
            self.dialog.setValue(value)

    def phase(self, label, start, end):
        self.start, self.end = start, end
        self.set_label(label)
        self._update(start)
        self.check(force=True)

    def span(self, start, end):
        return ProgressSpan(self, start, end)

    def set_label(self, label):
        if self.inline is not None:
            self.inline.setText(label)
        else:
            self.dialog.setLabelText(label)

    def check(self, index=None, count=None, *, force=False):
        now = monotonic()
        if force or now - self.last_update > 0.05:
            self.last_update = now
            if index is not None and count:
                self._update(self.start + int((self.end - self.start) * index / count))
            QApplication.processEvents()
        if self.feedback.isCanceled() or (self.dialog is not None and self.dialog.wasCanceled()):
            raise ExportCancelled()

    def confirm(self, question):
        if self.dialog is not None:
            self.dialog.hide()
        try:
            if not question():
                raise ExportCancelled()
        finally:
            if self.dialog is not None:
                self.dialog.show()

    def finish(self, success):
        if self.dialog is None:
            return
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

    def __init__(self, canvas):
        super().__init__(canvas)
        self.outline = QgsRubberBand(canvas, Qgis.GeometryType.Polygon)
        self.outline.setStrokeColor(QColor("#007c91"))
        self.outline.setFillColor(QColor(0, 124, 145, 25))
        self.outline.setWidth(2)

    def show_outline(self, extent):
        self.outline.reset(Qgis.GeometryType.Polygon)
        if extent is not None:
            rectangle, crs = extent
            self.outline.setToGeometry(QgsGeometry.fromRect(rectangle), crs)

    def dispose(self):
        self.canvas().scene().removeItem(self.outline)
        self.deleteLater()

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


