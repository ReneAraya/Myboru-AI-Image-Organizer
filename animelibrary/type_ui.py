from contextlib import closing
from sqlite3 import Error as SqlError
from time import monotonic

from PySide6.QtCore import QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox, QFormLayout, QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit,
    QProgressBar, QPushButton, QVBoxLayout, QWidget,
)

from .ai_model import ModelUnavailable
from .background import TaskPool, submit
from .database import connect
from .indexer import ScanControl
from .model_registry import exclusive_inference, missing_model_dependencies
from .siglip import METHOD, SiglipModel
from .siglip_assets import REAL_MODEL_NAMES, TOTAL_BYTES, install_siglip, installed_siglip
from .type_jobs import TypeJob, count_candidates


STATES = {
    "running": "Clasificando tipos de imagen",
    "paused": "Clasificación en pausa",
    "complete": "Clasificación finalizada",
    "cancelled": "Clasificación cancelada · avance guardado",
}


class TypeWorker(QThread):
    progress = Signal(object)
    message = Signal(str)
    failed = Signal(str)

    def __init__(self, paths, selection, device, parent):
        super().__init__(parent)
        self.paths, self.selection, self.device = paths, selection, device
        self.control = ScanControl()
        self.result = None

    def run(self):
        try:
            with exclusive_inference(), closing(connect(self.paths.database)) as conn:
                folder = installed_siglip(self.paths)
                if folder is None:
                    raise ModelUnavailable("Instala SigLIP 2 antes de clasificar.")
                result = TypeJob(
                    conn, self.selection, self.control, lambda: SiglipModel(folder, self.device),
                    self.progress.emit, self.message.emit,
                ).run()
            self.result = result
        except Exception as error:
            self.failed.emit(str(error) or type(error).__name__)


class TypePane(QWidget):
    changed = Signal()
    idle = Signal()
    download_percent = Signal(int)
    model_changed = Signal()

    def __init__(self, paths, can_start, selected_ids, notify, *, banners=None):
        super().__init__()
        self.banners = banners
        self.paths, self.can_start, self.selected_ids, self.notify = paths, can_start, selected_ids, notify
        self.worker = None
        self.installing = self.closing = self.paused = self.cancelling = False
        self.folder = None
        self.active_source = paths.load_real_model()
        self.installation_error = ""
        self.job_progress = None
        self.seconds, self.started = 0.0, None
        self.pool = TaskPool(self)
        self.timer = QTimer(self, interval=1000)
        self.timer.timeout.connect(self._show_bar)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.model = QLabel()
        self.model.setToolTip("Clasificador general seleccionado en Configuración → Perfil.")
        form.addRow("Clasificador general", self.model)
        self.device = QComboBox()
        self.device.addItem("Automático (CUDA si está disponible)", "auto")
        self.device.addItem("Solo CPU", "cpu")
        form.addRow("Dispositivo", self.device)
        self.selection_source = QComboBox()
        self.selection_source.addItem("Selección de Biblioteca", "destination")
        self.selection_source.addItem("Selección de Organizar", "source")
        form.addRow("Vista para la selección", self.selection_source)
        form.labelForField(self.selection_source).hide()
        self.selection_source.hide()
        layout.addLayout(form)

        asset_row = QHBoxLayout()
        self.installed_status = QLabel()
        self.installed_status.setWordWrap(True)
        asset_row.addWidget(self.installed_status, 1)
        self.install = QPushButton("Instalar SigLIP 2…")
        self.install.setToolTip("Descarga y verifica los pesos oficiales en la carpeta local de modelos.")
        self.install.clicked.connect(self._install)
        asset_row.addWidget(self.install)
        layout.addLayout(asset_row)

        actions = QHBoxLayout()
        self.pending = QPushButton("Clasificar pendientes…")
        self.selected = QPushButton("Clasificar selección…")
        self.pause = QPushButton("Pausar")
        self.resume = QPushButton("Reanudar")
        self.cancel = QPushButton("Cancelar")
        self.pending.setToolTip("Clasifica las imágenes disponibles cuyo tipo está pendiente de análisis.")
        self.selected.setToolTip("Vuelve a analizar la selección. Conserva las decisiones manuales.")
        self.pause.setToolTip("Pausa después de guardar el resultado de la imagen en curso.")
        self.resume.setToolTip("Continúa el análisis en pausa.")
        self.cancel.setToolTip("Detiene el análisis y conserva el avance guardado.")
        self.pending.clicked.connect(lambda: self._launch(None))
        self.selected.clicked.connect(lambda: self._launch(self.selected_ids(self.selection_source.currentData())))
        self.pause.clicked.connect(self._pause)
        self.resume.clicked.connect(self._resume)
        self.cancel.clicked.connect(self._cancel)
        for button in (self.pending, self.selected, self.pause, self.resume, self.cancel):
            actions.addWidget(button)
            button.hide()
        actions.addStretch()
        layout.addLayout(actions)

        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setObjectName("statusText")
        layout.addWidget(self.status)
        self.bar = QProgressBar()
        self.bar.setObjectName("taggingProgress")
        self.bar.setAccessibleName("Progreso y tiempo de clasificación del tipo")
        self.bar.setRange(0, 1)
        self.bar.setValue(0)
        self.bar.setFormat("Sin clasificación")
        layout.addWidget(self.bar)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(300)
        layout.addWidget(self.log, 1)
        self.log.hide()
        self.bar.hide()
        self.download_percent.connect(self.bar.setValue)
        self.refresh_model_status()

    def busy(self):
        return self.installing or self.worker is not None

    def select_model(self, source):
        self.paths.save_real_model(source)
        self.active_source = source
        self.refresh_model_status()

    def refresh_model_status(self):
        self.model.setText(f"{REAL_MODEL_NAMES[self.active_source]} · criterio {METHOD.rsplit('-', 1)[-1]}")
        self.installable = False
        self.installation_error = ""
        try:
            self.folder = installed_siglip(self.paths)
            self.installable = self.folder is None
            message = "Modelo pendiente de instalar" if self.folder is None else "Modelo instalado y verificado"
            if self.folder is not None and (missing := missing_model_dependencies(self.active_source)):
                message += " · Faltan dependencias: " + ", ".join(missing)
        except (OSError, ValueError) as error:
            self.folder = None
            self.installation_error = message = str(error)
        self.installed_status.setText(message)
        self._buttons()
        self.model_changed.emit()

    def _buttons(self):
        active = self.worker is not None
        ready = self.folder is not None and not self.busy() and not self.closing
        self.install.setEnabled(self.installable and not self.busy() and not self.closing)
        self.bar.setVisible(self.installing)
        self.pending.setEnabled(ready)
        self.selected.setEnabled(ready)
        self.pause.setEnabled(active and not self.paused and not self.cancelling)
        self.resume.setEnabled(active and self.paused and not self.cancelling)
        self.cancel.setEnabled(active and not self.cancelling)

    def _allow(self):
        if self.closing or self.busy() or not self.can_start():
            self.status.setText("Espera a que terminen las operaciones activas.")
            return False
        return True

    def _install(self):
        if not self._allow() or not self.installable:
            return
        size = f"{TOTAL_BYTES / 1e9:.2f}".replace(".", ",")
        if QMessageBox.question(
            self, "Instalar SigLIP 2", f"¿Descargar {size} GB de los archivos oficiales en data/models?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes or not self._allow():
            return
        self.installing = True
        self.status.setText("Descargando y verificando SigLIP 2…")
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        self.bar.setFormat("Instalación · %p%")
        self._buttons()

        def work():
            previous = -1

            def report(received, total):
                nonlocal previous
                percent = received * 100 // total
                if percent != previous:
                    self.download_percent.emit(percent)
                    previous = percent

            return install_siglip(self.paths, report)

        def finish(message):
            self.installing = False
            self.status.setText(message)
            self.bar.setRange(0, 1)
            self.bar.setValue(0)
            self.bar.setFormat("Sin clasificación")
            self.refresh_model_status()
            self.idle.emit()

        submit(self.pool, work, lambda _: finish("SigLIP 2 está instalado y verificado."),
               lambda error: finish(f"No se pudo instalar SigLIP 2. {error}"))

    def _launch(self, selection):
        if not self._allow() or self.folder is None:
            return
        if selection is not None and not selection:
            self.status.setText("Selecciona imágenes en la vista elegida.")
            return
        try:
            with closing(connect(self.paths.database)) as conn:
                total = count_candidates(conn, selection)
        except (OSError, SqlError) as error:
            self.status.setText(str(error))
            return
        if not total:
            self.status.setText("No hay imágenes disponibles para analizar. Se conservan las decisiones manuales.")
            return
        detail = f"¿Clasificar el tipo de {total:,} imágenes?".replace(",", ".")
        if selection is not None and len(selection) > total:
            detail += f"\nSe omitirán {len(selection) - total} imágenes no disponibles o con el tipo confirmado."
        if QMessageBox.question(
            self, "Clasificar tipo de imagen", detail,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes or not self._allow():
            return
        self.log.clear()
        self.job_progress = None
        self.seconds = 0.0
        self.started = monotonic()
        self.timer.start()
        self.status.setText("Preparando SigLIP 2…")
        if self.banners is not None:
            self.banners.resolve("type")
            self.banners.process("type", "Clasificación visual", "Preparando SigLIP 2", cancel=self._cancel)
        self.bar.setRange(0, max(1, total))
        self.bar.setValue(0)
        self._show_bar()
        self.worker = TypeWorker(self.paths, selection, self.device.currentData(), self)
        self.worker.progress.connect(self._progress)
        self.worker.message.connect(self.log.appendPlainText)
        self.worker.failed.connect(self._failed)
        self.worker.finished.connect(self._finished)
        self._buttons()
        self.worker.start()

    def _show_bar(self):
        elapsed = int(self.seconds + (monotonic() - self.started if self.started is not None else 0))
        hours, seconds = divmod(elapsed, 3600)
        minutes, seconds = divmod(seconds, 60)
        amount = (f"{self.job_progress.processed:,} / {self.job_progress.total:,}"
                  if self.job_progress is not None else f"0 / {self.bar.maximum():,}")
        self.bar.setFormat(f"{amount} · {hours:02}:{minutes:02}:{seconds:02}".replace(",", "."))

    def _stop_time(self):
        if self.started is not None:
            self.seconds += monotonic() - self.started
            self.started = None
        self.timer.stop()
        self._show_bar()

    def _progress(self, progress):
        self.job_progress = progress
        self.bar.setMaximum(max(1, progress.total))
        self.bar.setValue(progress.processed)
        if progress.status != "running":
            self._stop_time()
        elif self.started is None and not self.cancelling:
            self.started = monotonic()
            self.timer.start()
        if not self.cancelling or progress.status in ("complete", "cancelled"):
            device = f" · {progress.device}" if progress.device else ""
            self.status.setText(
                f"{STATES[progress.status]}{device} · {progress.art} arte · {progress.real} vida real"
                f" · {progress.review} para revisión · {progress.errors} errores"
            )
        self._show_bar()
        if self.banners is not None:
            if progress.status in ("running", "paused"):
                self.banners.process("type", "Clasificación visual", "SigLIP 2",
                                     status="cancelling" if self.cancelling else progress.status,
                                     count=progress.processed, total=progress.total,
                                     pause=self._resume if progress.status == "paused" else self._pause, cancel=self._cancel)
            else:
                self.banners.finish("type")
                if progress.errors:
                    self.banners.problem("type", "Clasificación parcial",
                                         f"{progress.errors} imágenes requieren revisión.", details=self.log.toPlainText)

    def _pause(self):
        if self.worker is not None and not self.cancelling:
            self.paused = True
            self.worker.control.pause()
            self._buttons()

    def _resume(self):
        if self.worker is not None and self.paused:
            self.paused = False
            self.worker.control.resume()
            self._buttons()

    def _cancel(self):
        if self.worker is not None:
            self.cancelling = True
            self.worker.control.cancel()
            self.status.setText("Guardando avance…")
            self._buttons()

    def _failed(self, error):
        self._stop_time()
        self.status.setText("La clasificación se interrumpió.")
        self.log.appendPlainText(error)
        if self.banners is not None:
            self.banners.finish("type")
            self.banners.problem("type", "Clasificación interrumpida",
                                 "Consulta el motivo en los detalles.", details=error)

    def _finished(self):
        worker, self.worker = self.worker, None
        if self.banners is not None:
            self.banners.finish("type")
        if worker is None:
            return
        self._stop_time()
        self.paused = self.cancelling = False
        self._buttons()
        if not self.closing:
            self.changed.emit()
            if worker.result is not None and worker.result.status == "complete" and worker.result.processed:
                self.notify()
        worker.deleteLater()
        self.idle.emit()

    def stop(self):
        self.closing = True
        self._cancel()
        self._buttons()
