import json
from contextlib import closing
from sqlite3 import Error as SqlError

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QInputDialog, QLabel, QMessageBox, QPushButton, QVBoxLayout, QWidget,
)

from . import catalog_admin as admin
from .background import TaskPool, submit
from .database import connect
from .locations import ACTIVE_IMAGES


class CatalogDataPane(QWidget):
    operating = Signal(bool)
    cleaned = Signal(str)
    replaced = Signal()

    def __init__(self, paths, available, selected_ids, reanalyze, open_aliases=None):
        super().__init__()
        self.paths, self.available = paths, available
        self.selected_ids, self.reanalyze = selected_ids, reanalyze
        self.pool = TaskPool(self)
        self.pool.setMaxThreadCount(1)
        layout = QVBoxLayout(self)
        title = QLabel("Datos de la biblioteca")
        title.setObjectName("sectionTitle")
        layout.addWidget(title)

        self.selection_source = QComboBox()
        self.selection_source.addItem("Selección de Biblioteca", "destination")
        self.selection_source.addItem("Selección de Organizar", "source")
        self.selection_source.setToolTip("Elige la vista que contiene las imágenes que quieres reanalizar.")
        layout.addWidget(self.selection_source)
        self.reanalysis_button = self._button(
            layout, "Reanalizar con PixAI…", "Actualiza las predicciones PixAI de las imágenes seleccionadas.",
            self._reanalyze,
        )
        if open_aliases is not None:
            self._button(layout, "Administrar nombres y alias…",
                         "Consulta y edita los nombres de anime y personaje del catálogo.", open_aliases)
        self._button(layout, "Crear respaldo SQLite…", "Guarda una copia verificable del catálogo en data/backups.",
                     self._backup)
        descriptions = {
            "wd": "Retira las predicciones y el estado de etiquetado de WD SwinV2.",
            "automatic": "Retira las predicciones de modelos y conserva las decisiones manuales.",
            "all": "Retira las predicciones y las etiquetas y clasificaciones asignadas a las imágenes.",
        }
        for mode, label in admin.CLEANUPS.items():
            self._button(layout, label + "…", descriptions[mode], lambda mode=mode: self._cleanup(mode))
        self.reset_button = self._button(
            layout, "Reiniciar catálogo completo…",
            "Verifica un respaldo y reemplaza el catálogo por uno vacío para indexar de nuevo.", self._reset,
        )
        self._reset_tooltip = self.reset_button.toolTip()
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        layout.addStretch(1)

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_reset()

    def _sync_reset(self):
        try:
            self.paths.prepare()
            with closing(connect(self.paths.database)) as conn:
                admin.check_reset(conn)
        except (SqlError, OSError, ValueError) as error:
            self.reset_button.setEnabled(False)
            self.reset_button.setToolTip(str(error))
            self.status.setText(str(error))
        else:
            self.reset_button.setEnabled(True)
            self.reset_button.setToolTip(self._reset_tooltip)

    @staticmethod
    def _button(layout, name, tip, action):
        button = QPushButton(name)
        button.setToolTip(tip)
        button.clicked.connect(lambda: action())
        layout.addWidget(button)
        return button

    def set_art_enabled(self, enabled, *, art_visible=True):
        self.reanalysis_button.setVisible(art_visible)
        self.selection_source.setVisible(art_visible)
        self.reanalysis_button.setEnabled(enabled)
        self.selection_source.setEnabled(enabled)

    def _available(self):
        if self.available():
            return True
        self.status.setText("Espera a que terminen las operaciones activas y vuelve a intentar.")
        return False

    def _read(self, query):
        try:
            with closing(connect(self.paths.database)) as conn:
                return query(conn)
        except (SqlError, OSError, ValueError) as error:
            self.status.setText(str(error))

    @staticmethod
    def _counts_text(counts):
        return "\n".join(f"{name} · {count:,}".replace(",", ".") for name, count in counts.items())

    def _run(self, work, success):
        if not self._available():
            return
        self.operating.emit(True)
        self.status.setText("Operación en curso…")

        def ready(result):
            self.operating.emit(False)
            success(result)

        def failed(message):
            self.operating.emit(False)
            self.status.setText(f"No se completó la operación. {message}")

        submit(self.pool, work, ready, failed)

    def _backup(self):
        self._run(lambda: admin.backup_catalog(self.paths),
                  lambda snapshot: self.status.setText(f"Respaldo verificado guardado en {snapshot}"))

    def _reanalyze(self):
        if not self.reanalysis_button.isEnabled() or not self._available():
            return
        role = self.selection_source.currentData()
        ids = self.selected_ids(role)
        selection = self._read(lambda conn: tuple((row["id"], row["sha256"]) for row in conn.execute(
            f"""SELECT i.id,i.sha256 FROM images i WHERE {ACTIVE_IMAGES}
                AND i.image_type='digital_art' AND i.id IN (SELECT value FROM json_each(?))
                AND i.location_id IN (SELECT id FROM locations WHERE role=?) ORDER BY i.id""",
            (json.dumps(ids), role),
        )))
        if selection is None:
            return
        if not selection:
            self.status.setText("Selecciona imágenes disponibles en la vista elegida.")
            return
        images = "1 imagen disponible" if len(selection) == 1 else f"{len(selection):,} imágenes disponibles"
        message = f"¿Actualizar las predicciones PixAI de {images} de la selección?".replace(",", ".")
        if unavailable := len(ids) - len(selection):
            message += f"\nImágenes no disponibles o fuera de Arte digital: {unavailable}."
        message += "\nSe conservarán las confirmaciones manuales y los archivos originales."
        box = QMessageBox(
            QMessageBox.Icon.Question, "Reanalizar con PixAI", message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, self,
        )
        box.setDefaultButton(QMessageBox.StandardButton.No)
        if box.exec() == QMessageBox.StandardButton.Yes and self._available() and self.reanalyze(selection):
            self.status.setText("Reanálisis iniciado en Etiquetas.")

    def _cleanup(self, mode):
        if not self._available():
            return
        counts = self._read(lambda conn: admin.cleanup_counts(conn, mode))
        if counts is None:
            return
        if not any(counts.values()):
            self.status.setText("No hay registros que limpiar con esta operación.")
            return
        protection = "Se conservarán las rutas, las huellas, el historial de movimientos y los originales."
        if mode == "all":
            protection = "Se perderán las etiquetas y clasificaciones manuales de las imágenes.\n" + protection
        box = QMessageBox(
            QMessageBox.Icon.Warning, admin.CLEANUPS[mode],
            self._counts_text(counts) + "\n\n" + protection,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, self,
        )
        box.setDefaultButton(QMessageBox.StandardButton.No)
        backup = QCheckBox("Crear un respaldo SQLite verificado antes de limpiar")
        backup.setChecked(True)
        box.setCheckBox(backup)
        if box.exec() != QMessageBox.StandardButton.Yes:
            return
        make_backup = backup.isChecked()

        def done(snapshot):
            self.status.setText("Limpieza completada." + (f" Respaldo verificado en {snapshot}" if snapshot else ""))
            self.cleaned.emit(mode)

        self._run(lambda: admin.cleanup(self.paths, mode, counts, make_backup=make_backup), done)

    def _reset(self):
        if not self._available():
            return
        counts = self._read(admin.reset_counts)
        if counts is None:
            return
        code, accepted = QInputDialog.getText(
            self, "Reiniciar catálogo completo",
            self._counts_text(counts) +
            "\n\nSe guardará un respaldo verificado y se abrirá un catálogo vacío la próxima vez."
            "\nConservarás los archivos originales. Escribe REINICIAR para confirmar.",
        )
        if not accepted:
            return
        if code != "REINICIAR":
            self.status.setText("La confirmación no coincide. Se conserva el catálogo actual.")
            return

        def done(snapshot):
            QMessageBox.information(
                self, "Catálogo reiniciado",
                f"Respaldo verificado en {snapshot}\n\nVuelve a abrir Myboru para usar el catálogo vacío.",
            )
            self.replaced.emit()

        self._run(lambda: admin.reset_catalog(self.paths, counts), done)
