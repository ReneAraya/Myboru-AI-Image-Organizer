from contextlib import closing
from importlib.util import find_spec
from sqlite3 import Error as SqlError
from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QComboBox, QFileDialog, QHBoxLayout, QLabel, QMessageBox, QPushButton, QVBoxLayout, QWidget

from .background import TaskPool, submit
from .database import connect
from .face_manual_ui import RegionDialog
from .face_store import eligible_targets
from .face_models import ASSETS, DIRECTORY, import_weights
from .face_review_ui import FaceReviewDialog


class FacePane(QWidget):
    """Local facial model settings and access to the shared review dialog."""
    idle = Signal()
    changed = Signal()
    person_requested = Signal(int)

    def __init__(self, paths, can_start):
        super().__init__()
        self.paths, self.can_start = paths, can_start
        self.importing = self.closing = self.marking = False
        self.pool = TaskPool(self)
        self.pool.setMaxThreadCount(1)
        layout = QVBoxLayout(self)
        self.model_status = QLabel(wordWrap=True)
        layout.addWidget(self.model_status)
        detail = QLabel("YuNet detecta rostros y SFace compara con referencias confirmadas. "
                        "La revisión y los ajustes por persona están en Análisis.", wordWrap=True)
        layout.addWidget(detail)
        settings = QHBoxLayout()
        self.device = QComboBox()
        self.device.setAccessibleName("Dispositivo para análisis facial")
        self.device.addItem("CPU", False)
        self.device.addItem("Preferir CUDA", True)
        settings.addWidget(self.device)
        self.import_button = QPushButton("Importar pesos locales…", clicked=self._choose_weights)
        settings.addWidget(self.import_button)
        settings.addStretch()
        layout.addLayout(settings)
        self.status = QLabel(wordWrap=True)
        layout.addWidget(self.status)
        self.refresh_models()

    def busy(self):
        return self.importing or self.marking

    def refresh_models(self):
        folder = self.paths.models / DIRECTORY
        weights = all((folder / asset[0]).is_file() for asset in ASSETS)
        runtime = find_spec("cv2") is not None
        self.model_status.setText(
            f"YuNet 2023mar + SFace 2021dec · {'Pesos locales presentes' if weights else 'Faltan pesos locales'} · "
            f"{'OpenCV disponible' if runtime else 'Falta OpenCV'}"
        )
        self.import_button.setEnabled(not self.importing and not self.closing)
        self.device.setEnabled(not self.importing and not self.closing)

    def _choose_weights(self):
        if self.closing or self.importing or not self.can_start():
            self.status.setText("Espera a que termine la operación activa.")
            return
        weights = []
        for name, _, _ in ASSETS:
            selected, _ = QFileDialog.getOpenFileName(self, f"Seleccionar {name}", "", "Modelos ONNX (*.onnx)")
            if not selected:
                return
            weights.append(Path(selected))
        if not self.can_start():
            self.status.setText("Espera a que termine la operación activa.")
            return
        self.importing = True
        self.status.setText("Verificando los pesos faciales locales…")
        self.refresh_models()

        def finish(message):
            self.importing = False
            self.status.setText(message)
            self.refresh_models()
            self.idle.emit()

        submit(self.pool, lambda: import_weights(self.paths, tuple(weights)),
               lambda _: finish("Pesos faciales locales verificados."),
               lambda error: finish(f"No se pudieron importar los pesos. {error}"))

    def review(self, group_id=None, *, person_id=None, image_ids=()):
        # The dialog can only edit references between complete analysis jobs.
        if self.closing or not self.can_start():
            self.window().statusBar().showMessage("Espera a que termine la operación activa.", 6000)
            return
        dialog = FaceReviewDialog(self.paths.database, self.window(), mark=self.mark)
        try:
            if group_id is not None:
                dialog.focus_group(group_id)
            elif person_id is not None:
                dialog.focus_person(person_id)
            elif image_ids:
                dialog.focus_images(image_ids)
            dialog.changed.connect(self.changed.emit)
            dialog.filter_requested.connect(self.person_requested.emit)
            dialog.exec()
        except (OSError, SqlError, ValueError) as error:
            self.window().statusBar().showMessage(str(error), 6500)
        finally:
            dialog.deleteLater()

    def mark_entry(self, entry):
        self.mark(entry.id, digest=entry.digest)

    def mark(self, image_id, *, parent=None, digest=None, group_id=None, person_id=None):
        window = self.window()
        if self.closing or not self.can_start():
            window.statusBar().showMessage("Espera a que termine la operación activa.", 6000)
            return
        try:
            with closing(connect(self.paths.database)) as conn:
                targets = eligible_targets(conn, (image_id,))
            if not targets or (digest is not None and targets[0].digest != digest):
                raise ValueError("La fotografía debe estar disponible y ser de Vida real o Sin clasificar.")
        except (OSError, SqlError, ValueError) as error:
            if parent is not None:
                QMessageBox.warning(parent, "Marcar rostro manualmente", str(error))
            else:
                window.statusBar().showMessage(str(error), 6500)
            return
        self.marking = True
        dialog = None
        try:
            dialog = RegionDialog(self.paths, self.pool, targets[0], parent or window,
                                  prefer_cuda=self.device.currentData(), group_id=group_id, person_id=person_id)
            dialog.changed.connect(self.changed.emit)
            dialog.exec()
        finally:
            if dialog is not None:
                dialog.deleteLater()
            self.marking = False
            self.idle.emit()

    def stop(self):
        self.closing = True
        self.refresh_models()
