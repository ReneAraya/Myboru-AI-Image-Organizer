"""Show detected faces and exclusions before saving a group or person association."""
from sqlite3 import Error as SqlError

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QHeaderView, QHBoxLayout, QLabel,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QMessageBox,
)

from .face_review_ui import _preview


class AssociationDialog(QDialog):
    def __init__(self, database, title, images, parent):
        super().__init__(parent)
        self.database, self.images = database, images
        self.choices = {}
        self.selected = ()
        self.setWindowTitle(f"Asociar rostros · {title}")
        self.resize(880, 420)
        layout = QVBoxLayout(self)
        note = QLabel("Selecciona el rostro correcto en cada foto. Las asociaciones de esta revisión "
                      "quedarán registradas y se podrán deshacer.", wordWrap=True)
        layout.addWidget(note)
        row = QHBoxLayout()
        self.list = QTableWidget(len(images), 3)
        self.list.setHorizontalHeaderLabels(("Fotografía", "Rostro", "Detalles"))
        self.list.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.list.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.list.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in (1, 2):
            self.list.horizontalHeader().setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        self.list.verticalHeader().hide()
        row.addWidget(self.list, 3)
        self.preview = QLabel(alignment=Qt.AlignmentFlag.AlignCenter, wordWrap=True)
        self.preview.setTextFormat(Qt.TextFormat.PlainText)
        self.preview.setMinimumWidth(260)
        row.addWidget(self.preview, 2)
        layout.addLayout(row, 1)
        self.status = QLabel(wordWrap=True)
        layout.addWidget(self.status)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.apply = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.apply.setText("Guardar asociaciones")
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        for index, image in enumerate(images):
            self.list.setItem(index, 0, QTableWidgetItem(image.name))
            if image.faces:
                choice = QComboBox(accessibleName=f"Rostro en {image.name}")
                choice.addItem("Omitir fotografía" if image.detected == 1 else "Elegir rostro…", None)
                for item in image.faces:
                    detail = f" · {item.name}" if item.name else (
                        f" · Grupo {item.group_id}" if item.group_id is not None else ""
                    )
                    label = "Vínculo de fotografía" if item.region_id is not None else f"Rostro {item.ordinal + 1}"
                    choice.addItem(label + detail, item)
                if image.detected == 1 and not image.faces[0].conflict:
                    choice.setCurrentIndex(1)
                self.choices[index] = choice
                self.list.setCellWidget(index, 1, choice)
                choice.currentIndexChanged.connect(lambda _, n=index: self._changed(n))
            self.list.setItem(index, 2, QTableWidgetItem(image.reason))
            self.list.item(index, 2).setToolTip(image.reason)
        self.list.currentCellChanged.connect(lambda current, *_: self._show_preview(current))
        if images:
            self.list.setCurrentCell(0, 0)
        self._update_status()

    def _changed(self, index):
        self.list.setCurrentCell(index, 0)
        self._show_preview(index)
        self._update_status()

    def _show_preview(self, index):
        choice = self.choices.get(index)
        face = choice.currentData() if choice is not None else None
        self.preview.clear()
        if face is None:
            self.preview.setText("Elige un rostro para revisar su posición.")
            return
        try:
            # Read coordinates from the active catalog by face ID.
            image = _preview(self.database, face.face_id, region_id=face.region_id)
            self.preview.setPixmap(QPixmap.fromImage(image).scaled(
                320, 280, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation,
            ))
        except (OSError, ValueError, RuntimeError, SqlError) as error:
            self.preview.setText(f"Vista previa no disponible. {error}")

    def _selected(self):
        return tuple(widget.currentData() for widget in self.choices.values() if widget.currentData() is not None)

    def _update_status(self):
        selected = len(self._selected())
        self.apply.setEnabled(bool(selected))
        self.status.setText(f"Fotografías a asociar · {selected}   |   Omitidas · {len(self.images) - selected}")

    def _accept(self):
        selected = self._selected()
        if not selected:
            return
        conflicts = tuple(choice for choice in selected if choice.conflict)
        if conflicts and QMessageBox.question(
            self, "Cambiar identidad", f"¿Sustituir la identidad de {len(conflicts)} rostros seleccionados?\n"
            "Las demás asociaciones de esas fotografías se conservan.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        self.selected = selected
        self.accept()
