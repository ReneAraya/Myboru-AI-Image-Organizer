from contextlib import closing
from importlib.util import find_spec
from pathlib import Path
from sqlite3 import Error as SqlError

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (
    QComboBox, QFileDialog, QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit,
    QProgressBar, QPushButton, QVBoxLayout, QWidget,
)

from .database import connect
from .face_jobs import analyze_selection
from .face_models import ASSETS, DIRECTORY, import_weights
from .face_store import eligible_targets
from .indexer import ScanControl


class FaceWorker(QThread):
    progress = Signal(object)
    message = Signal(str)
    failed = Signal(str)

    def __init__(self, paths, parent, *, targets=(), prefer_cuda=False, weights=None):
        super().__init__(parent)
        self.paths = paths
        self.targets = targets
        self.prefer_cuda = prefer_cuda
        self.weights = weights
        self.control = ScanControl()
        self.completed = False

    def run(self):
        try:
            if self.weights is not None:
                import_weights(self.paths, self.weights)
                self.message.emit("Pesos faciales locales verificados.")
            else:
                with closing(connect(self.paths.database)) as conn:
                    result = analyze_selection(
                        conn, self.paths, self.targets, self.control, self.progress.emit,
                        self.message.emit, prefer_cuda=self.prefer_cuda,
                    )
                self.completed = result.status == "complete"
        except Exception as error:
            self.failed.emit(str(error) or type(error).__name__)


class FacePane(QWidget):
    idle = Signal()

    def __init__(self, paths, can_start, selected_ids, notify):
        super().__init__()
        self.paths, self.can_start, self.selected_ids, self.notify = paths, can_start, selected_ids, notify
        self.worker = None
        self.closing = False

        layout = QVBoxLayout(self)
        self.model_status = QLabel()
        self.model_status.setWordWrap(True)
        layout.addWidget(self.model_status)
        settings = QHBoxLayout()
        self.scope = QComboBox()
        self.scope.setAccessibleName("Selección para análisis facial")
        self.scope.addItem("Selección de Biblioteca", ("destination",))
        self.scope.addItem("Selección de Organización", ("source",))
        self.scope.addItem("Selecciones de ambas vistas", ("source", "destination"))
        settings.addWidget(self.scope)
        self.device = QComboBox()
        self.device.setAccessibleName("Dispositivo para análisis facial")
        self.device.addItem("CPU", False)
        self.device.addItem("Preferir CUDA", True)
        settings.addWidget(self.device)
        self.import_button = QPushButton("Importar pesos locales…")
        self.import_button.clicked.connect(self._choose_weights)
        settings.addWidget(self.import_button)
        settings.addStretch()
        layout.addLayout(settings)

        actions = QHBoxLayout()
        self.start = QPushButton("Analizar rostros…")
        self.start.clicked.connect(self._launch)
        self.cancel_button = QPushButton("Cancelar")
        self.cancel_button.clicked.connect(self._cancel)
        actions.addWidget(self.start)
        actions.addWidget(self.cancel_button)
        actions.addStretch()
        layout.addLayout(actions)

        self.bar = QProgressBar()
        self.bar.setRange(0, 1)
        self.bar.setValue(0)
        self.bar.setTextVisible(False)
        layout.addWidget(self.bar)
        self.status = QLabel("Selecciona imágenes de Vida real o Sin clasificar en la vista correspondiente.")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.log = QPlainTextEdit(readOnly=True)
        self.log.setAccessibleName("Registro del análisis facial")
        self.log.setMaximumBlockCount(200)
        layout.addWidget(self.log)
        self._controls()

    def busy(self):
        return self.worker is not None

    def _controls(self):
        active = self.busy()
        folder = self.paths.models / DIRECTORY
        weights = all((folder / asset[0]).is_file() for asset in ASSETS)
        runtime = find_spec("cv2") is not None
        self.model_status.setText(
            f"YuNet + SFace · {'Pesos presentes' if weights else 'Faltan pesos locales'} · "
            f"{'OpenCV disponible' if runtime else 'Falta OpenCV'}"
        )
        for widget in (self.scope, self.device, self.start, self.import_button):
            widget.setEnabled(not active and not self.closing)
        self.cancel_button.setEnabled(active and self.worker.weights is None and not self.closing)

    def _ready(self):
        if self.closing or self.busy():
            return False
        if not self.can_start():
            self.status.setText("Espera a que termine la operación activa.")
            return False
        return True

    def _choose_weights(self):
        if not self._ready():
            return
        weights = []
        for name, _, _ in ASSETS:
            selected, _ = QFileDialog.getOpenFileName(self, f"Seleccionar {name}", "", "Modelos ONNX (*.onnx)")
            if not selected:
                return
            weights.append(Path(selected))
        if self._ready():
            self.status.setText("Verificando los pesos faciales locales…")
            self._start_worker(FaceWorker(self.paths, self, weights=tuple(weights)))

    def _launch(self):
        if not self._ready():
            return
        selected = {image for role in self.scope.currentData() for image in self.selected_ids(role)}
        if not selected:
            self.status.setText("Selecciona al menos una imagen en la vista elegida.")
            return
        try:
            with closing(connect(self.paths.database)) as conn:
                targets = eligible_targets(conn, selected)
        except SqlError as error:
            self._failed(str(error))
            return
        if not targets:
            self.status.setText("La selección no contiene imágenes activas de Vida real o Sin clasificar.")
            return
        omitted = len(selected) - len(targets)
        if QMessageBox.question(
            self, "Analizar rostros",
            f"Archivos elegibles · {len(targets)}\nOmitidos · {omitted}\n\n¿Iniciar el análisis local?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes and self._ready():
            self.bar.setRange(0, len(targets))
            self.bar.setValue(0)
            self.status.setText("Preparando análisis facial…")
            self._start_worker(FaceWorker(self.paths, self, targets=targets, prefer_cuda=self.device.currentData()))

    def _start_worker(self, worker):
        self.log.clear()
        self.worker = worker
        worker.progress.connect(self._show_progress)
        worker.message.connect(self.log.appendPlainText)
        worker.failed.connect(self._failed)
        worker.finished.connect(self._finished)
        self._controls()
        worker.start()

    def _show_progress(self, progress):
        self.bar.setValue(progress.processed)
        title = {"running": "Análisis facial", "complete": "Análisis facial terminado",
                 "cancelled": "Análisis facial cancelado"}[progress.status]
        device = f" · {progress.device}" if progress.device else ""
        self.status.setText(
            f"{title}{device} · {progress.processed}/{progress.total} · {progress.faces} rostros · "
            f"{progress.cached} ya analizados · {progress.errors} errores"
        )

    def _failed(self, message):
        self.status.setText("La operación facial no se pudo completar.")
        self.log.appendPlainText(message)

    def _cancel(self):
        if self.worker is not None:
            self.worker.control.cancel()
            self.cancel_button.setEnabled(False)
            self.status.setText("Cancelando análisis facial…")

    def _finished(self):
        worker = self.worker
        self.worker = None
        worker.deleteLater()
        self._controls()
        if worker.weights is not None and self.status.text() == "Verificando los pesos faciales locales…":
            self.status.setText("Pesos faciales locales verificados.")
        if worker.completed and not self.closing:
            self.notify()
        self.idle.emit()

    def stop(self):
        self.closing = True
        if self.worker is not None and self.worker.weights is None:
            self._cancel()
        self._controls()
