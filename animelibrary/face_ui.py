from importlib.util import find_spec
from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QComboBox, QFileDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from .background import TaskPool, submit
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
        self.importing = self.closing = False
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
        return self.importing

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

    def review(self, group_id=None):
        # The dialog can only edit references between complete analysis jobs.
        if self.closing or not self.can_start():
            self.window().statusBar().showMessage("Espera a que termine la operación activa.", 6000)
            return
        dialog = FaceReviewDialog(self.paths.database, self.window())
        if group_id is not None:
            dialog.focus_group(group_id)
        dialog.changed.connect(self.changed.emit)
        dialog.filter_requested.connect(self.person_requested.emit)
        dialog.exec()
        dialog.deleteLater()

    def stop(self):
        self.closing = True
        self.refresh_models()
