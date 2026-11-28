"""Draw, review and edit normalized regions over a read-only photo."""
from contextlib import closing
from sqlite3 import Error as SqlError

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QInputDialog, QLabel, QListWidget, QListWidgetItem,
    QMessageBox, QPushButton, QVBoxLayout, QWidget,
)

from . import face_manual as manual
from .background import submit
from .database import connect
from .face_review_ui import choose_person
from .files import open_original, signature
from .raster import reduced_image


ROLE = Qt.ItemDataRole.UserRole


def _drawing_image(target):
    with open_original(target.path, locked=True) as (stream, record):
        if signature(record) != target.signature:
            raise OSError("La fotografía cambió. Vuelve a indexarla.")
        with reduced_image(stream, record.size, (1250, 900), orient=True) as source, source.convert("RGB") as image:
            return QImage(image.tobytes(), image.width, image.height, image.width * 3,
                          QImage.Format.Format_RGB888).copy()


class RegionSurface(QWidget):
    selected = Signal(object)

    def __init__(self):
        super().__init__(accessibleName="Dibujar rectángulo sobre el rostro")
        self.image = QImage()
        self.box = self.start = None
        self.setMinimumSize(420, 290)
        self.setCursor(Qt.CursorShape.CrossCursor)

    def image_rect(self):
        size = self.image.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio)
        return QRectF((self.width() - size.width()) / 2, (self.height() - size.height()) / 2,
                      size.width(), size.height())

    def set_box(self, box):
        self.box = box
        self.update()

    def paintEvent(self, _):
        if self.image.isNull():
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        frame = self.image_rect()
        painter.drawImage(frame, self.image)
        if self.box is not None:
            x0, y0, x1, y1 = self.box
            shape = QRectF(frame.x() + frame.width() * x0, frame.y() + frame.height() * y0,
                           frame.width() * (x1 - x0), frame.height() * (y1 - y0))
            painter.setBrush(QColor(45, 255, 216, 45))
            painter.setPen(QPen(QColor("#49f0d8"), 2))
            painter.drawRect(shape)

    def _normalized(self, position):
        frame = self.image_rect()
        return QPointF(min(1, max(0, (position.x() - frame.x()) / frame.width())),
                       min(1, max(0, (position.y() - frame.y()) / frame.height())))

    def mousePressEvent(self, event):
        if (event.button() == Qt.MouseButton.LeftButton and not self.image.isNull()
                and self.image_rect().contains(event.position())):
            self.start = self._normalized(event.position())
            self.set_box(None)
            self.selected.emit(None)
            event.accept()

    def mouseMoveEvent(self, event):
        if self.start is None:
            return
        region = QRectF(self.start, self._normalized(event.position())).normalized()
        self.set_box((region.left(), region.top(), region.right(), region.bottom()))

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton or self.start is None:
            return
        self.mouseMoveEvent(event)
        self.start = None
        a, b, c, d = self.box
        if (c - a) * self.image.width() < 8 or (d - b) * self.image.height() < 8:
            self.set_box(None)
        self.selected.emit(self.box)
        event.accept()


class RegionDialog(QDialog):
    changed = Signal()

    def __init__(self, paths, pool, target, parent, *, prefer_cuda=False, group_id=None, person_id=None):
        super().__init__(parent)
        self.paths, self.pool, self.target = paths, pool, target
        self.prefer_cuda, self.group_id, self.person_id = prefer_cuda, group_id, person_id
        self.working = True
        self.replaces = None
        self.setWindowTitle("Marcar rostro manualmente")
        self.resize(850, 580)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(target.path.name, textFormat=Qt.TextFormat.PlainText))
        content = QHBoxLayout()
        self.surface = RegionSurface()
        self.surface.selected.connect(self._sync)
        content.addWidget(self.surface, 3)
        self.list = QListWidget(accessibleName="Regiones faciales guardadas")
        self.list.currentItemChanged.connect(self._show_region)
        content.addWidget(self.list, 1)
        layout.addLayout(content, 1)
        self.status = QLabel("Cargando fotografía…", wordWrap=True, textFormat=Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        actions = QHBoxLayout()
        self.new = QPushButton("Nueva región", clicked=self._new)
        self.edit = QPushButton("Editar región", clicked=self._edit)
        self.delete = QPushButton("Retirar región…", clicked=self._remove)
        self.save = QPushButton("Analizar región…", clicked=self._probe)
        self.close_button = QPushButton("Cerrar", clicked=self.reject)
        for button in (self.new, self.edit, self.delete, self.save, self.close_button):
            actions.addWidget(button)
        layout.addLayout(actions)
        self._refresh()
        submit(pool, lambda: _drawing_image(target), self._image_ready, self._failed)

    def reject(self):
        if not self.working:
            super().reject()

    def closeEvent(self, event):
        if self.working:
            event.ignore()
        else:
            super().closeEvent(event)

    def _row(self):
        item = self.list.currentItem()
        return item.data(ROLE) if item else None

    def _refresh(self):
        try:
            with closing(connect(self.paths.database)) as conn:
                rows = manual.regions(conn, self.target.image_id)
        except (OSError, SqlError) as error:
            self.status.setText(str(error))
            rows = ()
        self.list.clear()
        for row in rows:
            title = row["name"] or ("Rostro verificado" if row["face_id"] else "Asociación de fotografía")
            item = QListWidgetItem(title)
            item.setData(ROLE, dict(row))
            self.list.addItem(item)
        self._new()

    def _image_ready(self, image):
        self.surface.image = image
        self.surface.update()
        self.working = False
        self.status.setText("Dibuja un rectángulo ajustado alrededor del rostro visible.")
        self._sync()

    def _failed(self, message):
        self.working = False
        self.status.setText(message)
        self._sync()

    def _sync(self, *_):
        ready = not self.working and not self.surface.image.isNull()
        picked = self._row()
        self.list.setEnabled(ready)
        self.new.setEnabled(ready)
        self.edit.setEnabled(ready and picked is not None)
        self.delete.setEnabled(ready and picked is not None)
        drawing = picked is None or self.replaces is not None
        self.surface.setEnabled(ready and drawing)
        self.save.setEnabled(ready and drawing and self.surface.box is not None)
        self.close_button.setEnabled(not self.working)

    def _new(self):
        self.list.setCurrentRow(-1)
        self.replaces = None
        self.surface.set_box(None)
        self._sync()

    def _show_region(self, *_):
        self.replaces = None
        row = self._row()
        self.surface.set_box(tuple(row[key] for key in ("x0", "y0", "x1", "y1")) if row else None)
        self._sync()

    def _edit(self):
        self.replaces = self._row()["id"]
        self.status.setText("Ajusta el rectángulo y analiza la región de nuevo.")
        self._sync()

    def _remove(self):
        row = self._row()
        if QMessageBox.question(
            self, "Retirar región", "¿Retirar esta región y su asociación? Puedes deshacerlo desde la revisión.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        try:
            with closing(connect(self.paths.database)) as conn:
                manual.remove_region(conn, row["id"])
        except (OSError, SqlError, ValueError) as error:
            self._failed(str(error))
            return
        self.changed.emit()
        self._refresh()
        self.status.setText("Región retirada.")

    def _probe(self):
        box = self.surface.box
        self.working = True
        self.status.setText("Buscando y alineando un rostro en la región…")
        self._sync()
        submit(self.pool, lambda: manual.probe(self.paths, self.target, box, self.prefer_cuda),
               self._save, self._failed)

    def _save(self, result):
        self.working = False
        self._sync()
        group = "Elegir grupo…"
        existing = "Conservar asociación"
        person = "Elegir o crear persona…"
        picked = self._row() if self.replaces is not None else None
        group_id = (picked.get("group_id") if picked else self.group_id) if result.face else None
        person_id = (picked.get("visible_person") if picked else self.person_id)
        options = [person]
        if result.face:
            options.append(group)
        if group_id is not None or person_id is not None:
            options.insert(0, existing)
        message = ("Se verificó un rostro. Elige su asociación." if result.face else
                   f"{result.note}\nPuedes vincular la fotografía a una persona.")
        choice, ok = QInputDialog.getItem(self, "Asociar región", message, options, 0, False)
        if not ok:
            return
        options = {}
        if choice == existing:
            options = {"group_id": group_id} if group_id is not None else {"person_id": person_id}
        elif choice == group:
            identifier, ok = QInputDialog.getInt(self, "Grupo facial", "Número de grupo", self.group_id or 1, 1)
            if not ok:
                return
            options = {"group_id": identifier}
        else:
            options = choose_person(self.paths.database, self)
            if options is None:
                return
        try:
            with closing(connect(self.paths.database)) as conn:
                manual.save_region(conn, result, replaces=self.replaces, **options)
        except (OSError, SqlError, ValueError) as error:
            self._failed(str(error))
            return
        self.changed.emit()
        self._refresh()
        self.status.setText("Rostro verificado y guardado." if result.face else "Fotografía asociada manualmente.")
