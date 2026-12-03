"""Window-wide progress and actionable errors for background operations."""
import os
from dataclasses import dataclass

from PySide6.QtCore import QEasingCurve, QPropertyAnimation, Qt
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFrame, QGraphicsOpacityEffect, QHBoxLayout, QLabel,
    QMenu, QPlainTextEdit, QProgressBar, QPushButton, QSizePolicy, QStackedLayout, QVBoxLayout, QWidget,
)


def reduced_motion():
    if os.name == "nt":
        import ctypes

        enabled = ctypes.c_int()
        if ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(enabled), 0):
            return not enabled.value
    return False


@dataclass(frozen=True)
class Notice:
    title: str
    message: str
    details: object
    solution: tuple | None = None


class OperationBanners(QWidget):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.active_key = self.error_key = None
        self.notices = {}
        self.motion_reduced = reduced_motion()
        self.pause = self.cancel = None
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(2)
        self.process_frame = QFrame(objectName="processBanner")
        layers = QStackedLayout(self.process_frame)
        layers.setContentsMargins(1, 1, 1, 1)
        layers.setStackingMode(QStackedLayout.StackingMode.StackAll)
        self.background = QProgressBar(objectName="fileBannerProgress", textVisible=False,
                                       accessibleName="Archivos completados")
        self.background.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.background.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        layers.addWidget(self.background)
        content = QWidget()
        layers.addWidget(content)
        layers.setCurrentWidget(content)
        process = QHBoxLayout(content)
        process.setContentsMargins(7, 1, 5, 1)
        process.setSpacing(4)
        self.process_text = QLabel(textFormat=Qt.TextFormat.PlainText, wordWrap=True)
        process.addWidget(self.process_text, 1)
        self.bar = QProgressBar(accessibleName="Progreso del proceso activo")
        self.bar.setMaximumWidth(195)
        process.addWidget(self.bar)
        self.pause_button = QPushButton(clicked=lambda: self.pause() if self.pause else None)
        self.cancel_button = QPushButton("Cancelar", clicked=lambda: self.cancel() if self.cancel else None)
        for button in (self.pause_button, self.cancel_button):
            button.setProperty("compact", True)
            process.addWidget(button)
        outer.addWidget(self.process_frame)
        self.process_frame.hide()

        self.error_frame = QFrame(objectName="errorBanner")
        error = QHBoxLayout(self.error_frame)
        error.setContentsMargins(7, 2, 5, 2)
        error.setSpacing(4)
        self.title = QLabel(objectName="errorTitle", textFormat=Qt.TextFormat.PlainText, wordWrap=True)
        self.message = QLabel(textFormat=Qt.TextFormat.PlainText, wordWrap=True)
        text = QVBoxLayout()
        text.setSpacing(1)
        text.addWidget(self.title)
        text.addWidget(self.message)
        error.addLayout(text, 1)
        self.details = QPushButton("Ver detalles", clicked=self._details)
        self.solve = QPushButton(clicked=self._solve)
        dismiss = QPushButton("Cerrar", accessibleName="Cerrar aviso", clicked=self._dismiss)
        for button in (self.details, self.solve, dismiss):
            button.setProperty("compact", True)
            error.addWidget(button)
        outer.addWidget(self.error_frame)
        self.error_frame.hide()
        self.effect = QGraphicsOpacityEffect(self.error_frame, opacity=1)
        self.error_frame.setGraphicsEffect(self.effect)
        self.animation = QPropertyAnimation(
            self.effect, b"opacity", self, duration=220, startValue=.48, endValue=1.0,
            easingCurve=QEasingCurve.Type.OutQuad,
        )
        self.history = QPushButton("Avisos…", clicked=self._show_history)
        self.history.setProperty("compact", True)
        window.statusBar().addPermanentWidget(self.history)
        self.history.hide()
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.hide()

    def process(self, key, name, stage, *, status="running", count=None, total=None, pause=None, cancel=None,
                fill=False):
        self.active_key, self.pause, self.cancel = key, pause, cancel
        suffix = {"paused": "En pausa", "cancelling": "Cancelando"}.get(status)
        progress = f"{count} / {total}" if total else str(count) if count is not None else ""
        if fill and progress:
            progress += " completadas"
        self.process_text.setText(" · ".join(part for part in (name, progress, stage, suffix) if part))
        bar = self.background if fill else self.bar
        self.background.setVisible(fill)
        self.bar.setVisible(not fill and (bool(total) or (status == "running" and not self.motion_reduced)))
        bar.setTextVisible(False)
        maximum = total or (int(status != "running") if fill else 0)
        bar.setRange(0, maximum)
        if maximum:
            bar.setValue(count or 0)
        self.pause_button.setText("Reanudar" if status == "paused" else "Pausar")
        self.pause_button.setVisible(pause is not None and status != "cancelling")
        self.cancel_button.setVisible(cancel is not None and status != "cancelling")
        self.process_frame.show()
        self.show()

    def finish(self, key):
        if self.active_key == key:
            self.active_key = None
            self.process_frame.hide()
            self._sync()

    def problem(self, key, title, message, *, details=None, solution=None):
        previous = self.notices.get(key)
        self.notices.pop(key, None)
        self.notices[key] = Notice(title, message, details if details is not None else message, solution)
        self.history.show()
        if previous is None or (previous.title, previous.message) != (title, message):
            self._show_error(key, animate=True)

    def resolve(self, key):
        self.notices.pop(key, None)
        if self.error_key == key:
            self._dismiss()
        self.history.setVisible(bool(self.notices))

    def _sync(self):
        self.setVisible(self.active_key is not None or self.error_key is not None)

    def _dismiss(self):
        self.error_key = None
        self.error_frame.hide()
        self._sync()

    def _show_error(self, key, *, animate=False):
        self.error_key = key
        notice = self.notices[key]
        self.title.setText(notice.title)
        self.message.setText(notice.message)
        self.solve.setVisible(notice.solution is not None)
        if notice.solution:
            self.solve.setText(notice.solution[0])
        self.error_frame.show()
        self._sync()
        if animate and not self.motion_reduced:
            self.animation.start()
        else:
            self.animation.stop()
            self.effect.setOpacity(1)

    def _details(self):
        if self.error_key is None:
            return
        notice = self.notices[self.error_key]
        if callable(notice.details):
            result = notice.details()
            if isinstance(result, str):
                show_details(self.window, notice.title, result)
        else:
            show_details(self.window, notice.title, notice.details)

    def _solve(self):
        if self.error_key is not None and (solution := self.notices[self.error_key].solution):
            solution[1]()

    def _show_history(self):
        menu = QMenu(self.history)
        for key, notice in reversed(tuple(self.notices.items())):
            menu.addAction(notice.title, lambda value=key: self._show_error(value) if value in self.notices else None)
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(self.history.mapToGlobal(self.history.rect().topLeft()))


def show_details(parent, title, text):
    dialog = QDialog(parent)
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    dialog.setWindowTitle(title)
    dialog.resize(650, 375)
    layout = QVBoxLayout(dialog)
    contents = QPlainTextEdit(readOnly=True)
    contents.setPlainText(text)
    layout.addWidget(contents)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
    buttons.rejected.connect(dialog.close)
    layout.addWidget(buttons)
    dialog.show()
