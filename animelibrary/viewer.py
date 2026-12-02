from PySide6.QtCore import QEvent, QSize, Qt, Signal
from PySide6.QtGui import QImage, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QPushButton, QScrollArea, QSplitter, QVBoxLayout, QWidget,
)

from .background import submit
from .image_io import movie_for, preview
from .image_types import REAL_LIFE, UNCLASSIFIED
from .locations import STATUS
from .library_widgets import ImageLabelBar, SearchChips
from .tag_editor import TagEditor


class ImageSurface(QScrollArea):
    def __init__(self):
        super().__init__()
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setWidgetResizable(False)
        self.label = QLabel()
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setWidget(self.label)
        self.picture = QImage()
        self.zoom = 1.0
        self.drag = None
        self.viewport().installEventFilter(self)

    def replace(self, image, reset: bool = False):
        self.picture = image
        if reset:
            self.zoom = 1.0
            self.horizontalScrollBar().setValue(0)
            self.verticalScrollBar().setValue(0)
        self._render()

    def _render(self):
        if self.picture.isNull():
            self.label.clear()
            self.label.resize(1, 1)
            return
        fit = self.picture.size().scaled(
            (self.viewport().size() - QSize(4, 4)).expandedTo(QSize(1, 1)),
            Qt.AspectRatioMode.KeepAspectRatio,
        )
        extent = (fit * self.zoom).expandedTo(QSize(1, 1))
        if max(extent.width(), extent.height()) > 4096:
            extent = extent.scaled(QSize(4096, 4096), Qt.AspectRatioMode.KeepAspectRatio)
        frame = self.picture.scaled(
            extent, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
        )
        self.label.setPixmap(QPixmap.fromImage(frame))
        self.label.resize(frame.size())

    def eventFilter(self, watched, event):
        if watched != self.viewport() or self.picture.isNull():
            return super().eventFilter(watched, event)
        kind = event.type()
        if kind == QEvent.Type.Resize:
            self._render()
        elif kind == QEvent.Type.Wheel:
            self.set_zoom(self.zoom * (1.2 if event.angleDelta().y() > 0 else 1 / 1.2))
            return True
        elif kind == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
            self.drag = event.position()
            self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
            return True
        elif kind == QEvent.Type.MouseMove and self.drag is not None:
            current = event.position()
            delta = current - self.drag
            self.drag = current
            for scrollbar, change in (
                (self.horizontalScrollBar(), delta.x()), (self.verticalScrollBar(), delta.y()),
            ):
                scrollbar.setValue(scrollbar.value() - round(change))
            return True
        elif kind == QEvent.Type.MouseButtonRelease and self.drag is not None:
            self.drag = None
            self.viewport().unsetCursor()
            return True
        return super().eventFilter(watched, event)

    def set_zoom(self, factor: float):
        self.zoom = min(5.0, max(0.35, factor))
        self._render()


class Viewer(QWidget):
    back = Signal()
    move = Signal(bool)
    tags_changed = Signal()
    search_tag = Signal(str)
    remove_search_tag = Signal(str)
    context_at = Signal(object)
    mark_face_requested = Signal(object)

    def __init__(self, database, pool, *, content_rating=False, anime_assignment=False, selected_ids=None):
        super().__init__()
        self.pool = pool
        self.entry = None
        self._token = 0
        self._movie = None
        self._stream = None
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        layout = QVBoxLayout(self)
        action = QHBoxLayout()
        back = QPushButton("Volver a la cuadrícula")
        back.setToolTip("Pulsa Escape o este botón para volver a la página de miniaturas.")
        back.clicked.connect(self.back)
        self.previous = QPushButton("← Anterior")
        self.previous.setToolTip("Abre la imagen anterior de los resultados. También puedes pulsar Flecha izquierda.")
        self.next = QPushButton("Siguiente →")
        self.next.setToolTip("Abre la siguiente imagen de los resultados. También puedes pulsar Flecha derecha.")
        self.previous.clicked.connect(lambda: self.move.emit(False))
        self.next.clicked.connect(lambda: self.move.emit(True))
        for button in (back, self.previous, self.next):
            action.addWidget(button)
        action.addStretch()
        smaller = QPushButton("−")
        smaller.setToolTip("Reduce el zoom. También puedes usar la rueda del ratón.")
        larger = QPushButton("+")
        larger.setToolTip("Aumenta el zoom. También puedes usar la rueda del ratón.")
        fit = QPushButton("Ajustar")
        fit.setToolTip("Ajusta la imagen al área visible del visor.")
        smaller.setAccessibleName("Reducir zoom")
        larger.setAccessibleName("Aumentar zoom")
        smaller.clicked.connect(lambda: self.surface.set_zoom(self.surface.zoom / 1.2))
        larger.clicked.connect(lambda: self.surface.set_zoom(self.surface.zoom * 1.2))
        fit.clicked.connect(lambda: self.surface.set_zoom(1.0))
        for button in (smaller, larger, fit):
            action.addWidget(button)
        self.mark_face_button = QPushButton("Marcar rostro manualmente…", clicked=self._mark_face)
        self.mark_face_button.hide()
        action.addWidget(self.mark_face_button)
        layout.addLayout(action)
        self.search_chips = SearchChips()
        self.search_chips.removed.connect(self.remove_search_tag)
        layout.addWidget(self.search_chips)

        split = QSplitter()
        self.surface = ImageSurface()
        self.surface.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.surface.customContextMenuRequested.connect(
            lambda point: self.context_at.emit(self.surface.viewport().mapToGlobal(point))
        )
        split.addWidget(self.surface)
        sidebar = QWidget()
        sidebar.setMinimumWidth(235)
        details = QVBoxLayout(sidebar)
        details.setContentsMargins(10, 3, 3, 3)
        self.name = QLabel()
        self.name.setObjectName("sectionTitle")
        self.resolution = QLabel()
        self.path = QLabel()
        self.status = QLabel()
        for label in (self.name, self.resolution, self.path, self.status):
            label.setWordWrap(True)
            label.setTextFormat(Qt.TextFormat.PlainText)
            details.addWidget(label)
        self.path.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.editor = TagEditor(database, content_rating=content_rating)
        self.editor.changed.connect(self.tags_changed)
        self.editor.search_tag.connect(self.search_tag)
        details.addWidget(self.editor, 1)
        split.addWidget(sidebar)
        split.setStretchFactor(0, 1)
        split.setStretchFactor(1, 0)
        split.setCollapsible(1, False)
        layout.addWidget(split, 1)
        self.label_bar = ImageLabelBar(anime_assignment=anime_assignment, selected_ids=selected_ids)
        self._label_entry = None
        self._proposals = ()
        self.editor.presentation_changed.connect(self._show_labels)
        layout.addWidget(self.label_bar)

        self.shortcuts = []
        for key, callback in (
            (Qt.Key.Key_Left, lambda: self.move.emit(False)),
            (Qt.Key.Key_Right, lambda: self.move.emit(True)),
            (Qt.Key.Key_Escape, self.back.emit),
        ):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(callback)
            self.shortcuts.append(shortcut)

    def _show_labels(self, entry):
        self._label_entry = entry
        self.label_bar.set_entry(entry, self._proposals)

    def set_proposals(self, proposals):
        self._proposals = proposals
        self.label_bar.set_entry(self._label_entry, proposals)

    def open_entry(self, entry, *, proposals=()):
        self.release()
        self._proposals = proposals
        self.entry = entry
        self.mark_face_button.setVisible(entry.availability == "available" and entry.image_type in (REAL_LIFE, UNCLASSIFIED))
        self.name.setText(entry.name)
        dimensions = f"{entry.width} × {entry.height} px" if entry.width and entry.height else "Dimensiones pendientes"
        self.resolution.setText(dimensions)
        self.path.setText(str(entry.path))
        self.path.setToolTip(str(entry.path))
        self.status.setText("Abriendo imagen…")
        self.editor.set_entry(entry)
        if entry.availability != "available":
            self.status.setText(f"{STATUS[entry.availability]} · {entry.path}")
            return
        token = self._token
        image_format = (entry.format or entry.path.suffix.lstrip(".")).upper()

        if image_format in ("GIF", "WEBP", "PNG", "APNG", "AVIF"):
            animation = movie_for(entry.path, self)
            if animation is not None:
                self._movie, self._stream = animation
                self._movie.frameChanged.connect(self._frame)
                self._movie.start()
                self.status.clear()
                return

        submit(
            self.pool, lambda: preview(entry.path),
            lambda result: self._ready(token, result),
            lambda error: self._error(token, error),
        )

    def _mark_face(self):
        if self.entry is not None:
            self.mark_face_requested.emit(self.entry)

    def _frame(self, _):
        if self._movie is not None:
            self.surface.replace(self._movie.currentImage())

    def _ready(self, token, image):
        if token == self._token:
            self.surface.replace(image, reset=True)
            self.status.clear()

    def _error(self, token, error):
        if token == self._token:
            self.status.setText(error)

    def release(self):
        self._token += 1
        self.pool.clear()
        if self._movie is not None:
            self._movie.stop()
            self._movie.setDevice(None)
            self._movie.deleteLater()
            self._movie = None
            self._stream.close()
            self._stream = None
        self.surface.replace(QImage(), reset=True)
        self.entry = None
        self._proposals = ()
        self.editor.set_entry(None)
        self.mark_face_button.hide()
