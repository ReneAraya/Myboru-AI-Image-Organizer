from contextlib import closing
from sqlite3 import Error as SqlError
from threading import Event
from time import monotonic

from PySide6.QtCore import QThread, QTimer, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit,
    QProgressBar, QPushButton, QSpinBox, QVBoxLayout, QWidget,
)

from .ai_model import ModelUnavailable, load_options
from .analysis_jobs import MAX_RETRY_BATCH, AnalysisJob, AnalysisProgress, count_unclassified
from .database import connect
from .image_types import DIGITAL_ART, REAL_LIFE, UNCLASSIFIED
from .indexer import ScanCancelled, ScanControl
from .model_registry import exclusive_inference, model_bundle, open_model
from .siglip import SiglipModel
from .siglip_assets import installed_siglip
from .tag_store import MODEL_NAMES


class AnalysisWorker(QThread):
    progress = Signal(object)
    message = Signal(str)
    failed = Signal(str)
    confirmation_requested = Signal(int)

    def __init__(self, paths, selection, force, art_enabled, device, parent, *, retry_limit=None, global_retry=False):
        super().__init__(parent)
        self.paths, self.selection, self.force = paths, selection, force
        self.art_enabled, self.device = art_enabled, device
        self.retry_limit = retry_limit
        self.global_retry = global_retry
        self.start_requested = Event()
        self.approved = False
        self.control = ScanControl()
        self.completed = False

    def confirm(self, approved):
        self.approved = approved
        self.start_requested.set()

    def cancel(self):
        self.control.cancel()
        self.confirm(False)

    def _make_siglip(self):
        folder = installed_siglip(self.paths)
        if folder is None:
            raise ModelUnavailable("Instala SigLIP 2 en Configuración → Modelos locales.")
        return SiglipModel(folder, self.device)

    def run(self):
        try:
            options = load_options(self.paths)
            bundle = None
            if self.art_enabled and self.retry_limit is None:
                try:
                    bundle = model_bundle(self.paths, options.model)
                except (OSError, ValueError, ModelUnavailable) as exc:
                    self.message.emit(str(exc))
            with exclusive_inference(), closing(connect(self.paths.database)) as conn:
                job = AnalysisJob(
                    conn, self.control, self.progress.emit, self.message.emit,
                    options=options, bundle=bundle, make_siglip=self._make_siglip, make_specialist=open_model,
                    art_enabled=self.art_enabled, selection=self.selection, force=self.force,
                    retry_limit=self.retry_limit, global_retry=self.global_retry,
                )
                total = job.prepare()
                if self.global_retry and total:
                    self.confirmation_requested.emit(total)
                    self.start_requested.wait()
                    if not self.approved:
                        self.progress.emit(AnalysisProgress(total, phase="done", status="cancelled"))
                        return
                result = job.run(total)
                self.completed = result.status == "complete"
        except ScanCancelled:
            self.progress.emit(AnalysisProgress(0, phase="done", status="cancelled"))
        except Exception as exc:
            self.failed.emit(str(exc) or type(exc).__name__)


class AnalysisPane(QWidget):
    changed = Signal()
    idle = Signal()

    def __init__(self, paths, settings, can_start, selected_ids, art_enabled, device):
        super().__init__()
        self.paths, self.settings, self.can_start, self.selected_ids = paths, settings, can_start, selected_ids
        self.art_enabled, self.device = art_enabled, device
        self.worker = self.progress = None
        self.started = None
        self.seconds = 0.0
        self.closing = False
        self.timer = QTimer(self, interval=1000)
        self.timer.timeout.connect(self._show_bar)

        layout = QVBoxLayout(self)
        self.models = QLabel()
        self.models.setWordWrap(True)
        layout.addWidget(self.models)
        scope = QHBoxLayout()
        scope.addWidget(QLabel("Alcance"))
        self.scope = QComboBox()
        self.scope.setAccessibleName("Alcance del análisis")
        self.scope.addItem("Pendientes de todas las ubicaciones", None)
        self.scope.addItem("Selección de Biblioteca", "destination")
        self.scope.addItem("Selección de Organización", "source")
        scope.addWidget(self.scope)
        self.force = QCheckBox("Volver a analizar la selección")
        self.force.setToolTip("Recalcula las predicciones y conserva las decisiones manuales.")
        scope.addWidget(self.force)
        scope.addStretch()
        layout.addLayout(scope)

        retry_row = QHBoxLayout()
        self.retry = QCheckBox("Reanalizar imágenes sin clasificar")
        self.retry.setToolTip("Incluye resultados previos de SigLIP 2 y conserva los tipos manuales.")
        retry_row.addWidget(self.retry)
        batch_label = QLabel("Máximo por lote")
        self.retry_limit = QSpinBox()
        self.retry_limit.setRange(1, MAX_RETRY_BATCH)
        self.retry_limit.setValue(100)
        self.retry_limit.setAccessibleName("Imágenes por lote de reanálisis")
        batch_label.setBuddy(self.retry_limit)
        retry_row.addWidget(batch_label)
        retry_row.addWidget(self.retry_limit)
        retry_row.addStretch()
        layout.addLayout(retry_row)

        actions = QHBoxLayout()
        self.start = QPushButton("Analizar imágenes")
        self.start.setObjectName("primary")
        self.pause = QPushButton("Pausar")
        self.resume = QPushButton("Reanudar")
        self.cancel = QPushButton("Cancelar")
        for button in (self.start, self.pause, self.resume, self.cancel):
            actions.addWidget(button)
        actions.addStretch()
        layout.addLayout(actions)
        self.retry_all = QPushButton("Reanalizar todas las imágenes sin clasificar")
        self.retry_all.setToolTip("Busca pendientes de origen y destino y pide confirmación antes de usar SigLIP 2.")
        layout.addWidget(self.retry_all, alignment=Qt.AlignmentFlag.AlignLeft)

        self.status = QLabel()
        self.status.setObjectName("statusText")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.bar = QProgressBar()
        self.bar.setAccessibleName("Progreso y tiempo del análisis de imágenes")
        layout.addWidget(self.bar)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(300)
        self.log.setPlaceholderText("Avisos y errores de imágenes.")
        layout.addWidget(self.log, 1)

        self.start.clicked.connect(self._launch)
        self.retry_all.clicked.connect(self._launch_global)
        self.pause.clicked.connect(lambda: self.worker.control.pause())
        self.resume.clicked.connect(lambda: self.worker.control.resume())
        self.cancel.clicked.connect(self._cancel)
        self.scope.currentIndexChanged.connect(self._buttons)
        self.retry.toggled.connect(self._buttons)
        self.settings.changed.connect(self.refresh_models)
        self.refresh_models()
        self._buttons()
        self._show_bar()

    def refresh_models(self):
        worker = self.worker
        siglip_only = (worker.retry_limit is not None or not worker.art_enabled) if worker else self.retry.isChecked()
        if siglip_only:
            self.models.setText("SigLIP 2 Base · Tipo visual y etiquetas de Vida real")
            return
        specialist = MODEL_NAMES[self.settings.active_source] if self.art_enabled() else "Desactivado en Configuración"
        self.models.setText(f"Tipo y Vida real · SigLIP 2 Base\nArte digital · {specialist}")

    def _buttons(self):
        active = self.worker is not None
        state = self.progress.status if self.progress is not None else "running"
        waiting = active and self.worker.global_retry and not self.worker.start_requested.is_set()
        self.start.setEnabled(not active and not self.closing)
        self.retry_all.setEnabled(not active and not self.closing)
        self.scope.setEnabled(not active)
        self.retry.setEnabled(not active)
        retry = self.retry.isChecked()
        self.retry_limit.setEnabled(not active and retry)
        self.force.setEnabled(not active and not retry and self.scope.currentData() is not None)
        self.refresh_models()
        self.pause.setEnabled(active and not waiting and state == "running")
        self.resume.setEnabled(active and state == "paused")
        self.cancel.setEnabled(active and state in ("running", "paused"))

    def _can_launch(self):
        if self.worker is not None or self.closing:
            return False
        if not self.can_start():
            self.status.setText("Espera a que termine la operación activa.")
            return False
        return True

    def _launch_global(self):
        if self._can_launch():
            self._start_worker(None, False, MAX_RETRY_BATCH, global_retry=True)

    def _launch(self):
        if not self._can_launch():
            return
        role = self.scope.currentData()
        selection = None if role is None else self.selected_ids(role)
        if selection == ():
            self.status.setText("Selecciona al menos una imagen en la vista elegida.")
            return
        retry_limit = self.retry_limit.value() if self.retry.isChecked() else None
        if retry_limit is not None:
            if not self._confirm_retry(selection, retry_limit):
                return
        elif role is None and QMessageBox.question(
            self, "Analizar imágenes pendientes",
            "¿Analizar las imágenes pendientes de las ubicaciones activas de origen y destino?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        force = retry_limit is None and role is not None and self.force.isChecked()
        self._start_worker(selection, force, retry_limit)

    def launch_selection(self, entries, *, force):
        if not self._can_launch() or not entries:
            return False
        can_use_art = any(kind == DIGITAL_ART or (not manual and (force or kind == UNCLASSIFIED))
                          for _, kind, manual in entries)
        use_art = self.art_enabled() and can_use_art
        title = "Volver a etiquetar imágenes seleccionadas" if force else "Analizar etiquetas"
        models = []
        if any(not manual or kind == REAL_LIFE for _, kind, manual in entries):
            models.append("SigLIP 2 · Tipo visual y etiquetas de Vida real según el tipo.")
        if use_art:
            specialist = MODEL_NAMES[self.settings.active_source]
            models.append(f"{specialist} · Si corresponde etiquetar Arte digital.")
        elif can_use_art:
            models.append("El análisis especializado de Arte digital está desactivado en Configuración.")
        if not models:
            models.append("Se conservarán los tipos confirmados manualmente.")
        message = "\n".join((f"Imágenes disponibles · {len(entries)}", "", *models))
        if force:
            message += "\n\nSe conservarán las etiquetas manuales y los resultados anteriores si el análisis falla."
        if QMessageBox.question(
            self, title, message, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes or not self._can_launch():
            return False
        self._start_worker(tuple(image_id for image_id, _, _ in entries), force, None, art_enabled=use_art)
        return True

    def _start_worker(self, selection, force, retry_limit, *, global_retry=False, art_enabled=None):
        self.progress, self.seconds = None, 0.0
        if not global_retry:
            self.started = monotonic()
            self.timer.start()
        self.log.clear()
        self.status.setText("Buscando imágenes pendientes…")
        if art_enabled is None:
            art_enabled = self.art_enabled()
        worker = AnalysisWorker(self.paths, selection, force, art_enabled, self.device(), self,
                                retry_limit=retry_limit, global_retry=global_retry)
        self.worker = worker
        worker.progress.connect(self._progress)
        worker.message.connect(self.log.appendPlainText)
        worker.failed.connect(self._failed)
        worker.confirmation_requested.connect(self._confirm_global)
        worker.finished.connect(self._finished)
        self._buttons()
        self._show_bar()
        worker.start()

    def _confirm_global(self, total):
        worker = self.worker
        if self.closing or worker is None or worker.start_requested.is_set():
            return
        first = min(total, MAX_RETRY_BATCH)
        answer = QMessageBox.question(
            self, "Reanalizar todas las imágenes sin clasificar",
            f"Imágenes elegibles y por procesar · {total}\n"
            f"Primer lote · {first} de {total}\n"
            "Modelo · SigLIP 2\n"
            "Algunas imágenes podrían permanecer sin clasificar. ¿Iniciar el reanálisis?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes and not self.closing:
            self.started = monotonic()
            self.timer.start()
            worker.confirm(True)
            self._buttons()
        else:
            worker.confirm(False)

    def _confirm_retry(self, selection, limit):
        try:
            with closing(connect(self.paths.database)) as conn:
                total = count_unclassified(conn, selection, limit)
        except (OSError, SqlError) as exc:
            self.status.setText(str(exc))
            return False
        if not total:
            self.status.setText("0 imágenes sin clasificar elegibles en este alcance.")
            return False
        items = "imagen sin clasificar" if total == 1 else "imágenes sin clasificar"
        return QMessageBox.question(
            self, "Reanalizar imágenes sin clasificar",
            f"SigLIP 2 reanalizará {total} {items}. ¿Iniciar este lote?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes

    def _pause_clock(self):
        if self.started is not None:
            self.seconds += monotonic() - self.started
            self.started = None
        self.timer.stop()

    def _show_bar(self):
        total = self.progress.phase_total if self.progress is not None else 0
        processed = self.progress.processed if self.progress is not None else 0
        elapsed = self.seconds if self.started is None else self.seconds + monotonic() - self.started
        hours, rest = divmod(int(elapsed), 3600)
        minutes, seconds = divmod(rest, 60)
        self.bar.setRange(0, max(1, total))
        self.bar.setValue(processed)
        elapsed_text = f"{hours:02}:{minutes:02}:{seconds:02}"
        if self.progress is not None and self.progress.batch:
            p = self.progress
            self.bar.setFormat(f"Total {processed} / {p.total} · Lote {p.batch} "
                               f"{p.batch_processed} / {p.batch_total} · {elapsed_text}")
        else:
            self.bar.setFormat(f"{processed} / {total} · {elapsed_text}")

    def _progress(self, progress):
        self.progress = progress
        if progress.status == "running" and self.started is None:
            self.started = monotonic()
            self.timer.start()
        elif progress.status != "running":
            self._pause_clock()
        if progress.phase == "done":
            if progress.status == "empty":
                message = "0 imágenes pendientes en este alcance."
            else:
                title = {"complete": "Análisis finalizado", "cancelled": "Análisis cancelado",
                         "partial": "Análisis parcial"}[progress.status]
                message = (f"{title} · {progress.typed} tipos evaluados · "
                           f"{progress.general_labels} etiquetas generales en {progress.general} imágenes · "
                           f"{progress.specialized} analizadas con el especialista · {progress.reused} reutilizadas · "
                           f"{progress.review} para revisión · {progress.errors} errores")
                if self.worker is not None and self.worker.global_retry:
                    message = (f"{title} · {progress.processed} procesadas · {progress.art} de Arte digital · "
                               f"{progress.real} de Vida real · {progress.review} sin clasificar · "
                               f"{progress.errors} errores")
                if progress.pending_art:
                    message += f" · {progress.pending_art} pendientes del modelo de arte"
        else:
            phase = "SigLIP 2 · Tipo y etiquetas generales" if progress.phase == "siglip" else (
                "Etiquetado especializado")
            prefix = "En pausa · " if progress.status == "paused" else ""
            message = f"{prefix}{phase} · {progress.phase_total} en esta fase · {progress.total} en total"
        self.status.setText(message)
        self._show_bar()
        self._buttons()

    def _failed(self, error):
        self.status.setText(error)
        self.log.appendPlainText(error)

    def _cancel(self):
        if self.worker is not None:
            self.worker.cancel()
            self.cancel.setEnabled(False)

    def _finished(self):
        worker, self.worker = self.worker, None
        self._pause_clock()
        self._show_bar()
        self._buttons()
        worker.deleteLater()
        if not self.closing:
            self.changed.emit()
            if worker.completed:
                self.settings.notify_completion()
        self.idle.emit()

    def stop(self):
        self.closing = True
        self._cancel()
