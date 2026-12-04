from contextlib import ExitStack
from dataclasses import replace
from threading import Event
from time import monotonic, perf_counter_ns

from PySide6.QtCore import QIODevice, QSaveFile, QThread, QTimer, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QFileDialog, QGroupBox, QHBoxLayout, QInputDialog, QLabel, QMessageBox, QPlainTextEdit,
    QProgressBar, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from .ai_model import ModelUnavailable, PIXAI_PRECISIONS, load_options
from .analysis_jobs import AnalysisProgress
from .analysis_plan import AnalysisPlan, initial_steps, run_plan
from .analysis_report import ProgressMeasurements, format_report
from .analysis_timing import AnalysisTiming, ram_peak, span
from .analysis_steps import AnalysisSteps
from .operation_banners import show_details
from .database import connect
from .indexer import ScanCancelled, ScanControl
from .model_registry import model_bundle, open_model
from .siglip import SiglipModel
from .siglip_assets import installed_siglip
from .tag_store import MODEL_NAMES


class AnalysisWorker(QThread):
    progress = Signal(object)
    message = Signal(str)
    failed = Signal(str)
    confirmation_requested = Signal(object)

    def __init__(self, paths, plan, art_enabled, device, prefer_cuda, parent):
        super().__init__(parent)
        self.paths, self.plan, self.art_enabled = paths, plan, art_enabled
        self.device, self.prefer_cuda = device, prefer_cuda
        self.start_requested = Event()
        self.approved = False
        self.control = ScanControl()
        self.completed = False
        self.queued_ns = perf_counter_ns()
        self.latest_progress = AnalysisProgress(0)

    def confirm(self, approved):
        self.approved = approved
        self.start_requested.set()

    def cancel(self):
        self.control.cancel()
        self.confirm(False)

    def _confirm(self, counts):
        if not counts.eligible:
            return False
        self.confirmation_requested.emit(counts)
        self.start_requested.wait()
        return self.approved

    def _make_siglip(self):
        folder = installed_siglip(self.paths)
        if folder is None:
            raise ModelUnavailable("Instala SigLIP 2 en Configuración → Modelos locales.")
        return SiglipModel(folder, self.device)

    def _publish(self, state):
        self.latest_progress = state
        self.progress.emit(replace(state, emitted_ns=perf_counter_ns()))

    def run(self):
        trace = AnalysisTiming(queued_ns=self.queued_ns)
        failure = None
        with trace.activate():
            try:
                with ExitStack() as resources:
                    with span("setup"):
                        options = load_options(self.paths)
                        bundle = None
                        if self.art_enabled and self.plan.run_labels:
                            try:
                                bundle = model_bundle(self.paths, options.model)
                            except (OSError, ValueError, ModelUnavailable) as error:
                                self.message.emit(str(error))
                        conn = connect(self.paths.database)

                    def close_catalog():
                        with span("cleanup"):
                            conn.close()

                    resources.callback(close_catalog)
                    result = run_plan(
                        conn, self.paths, self.plan, self.control, self._publish, self.message.emit, self._confirm,
                        options=options, bundle=bundle, make_siglip=self._make_siglip, make_specialist=open_model,
                        art_enabled=self.art_enabled, prefer_cuda=self.prefer_cuda,
                    )
            except ScanCancelled:
                result = replace(self.latest_progress, phase="done", status="cancelled")
            except Exception as error:
                failure = str(error) or type(error).__name__
                trace.counts["", "errors"] += 1
                result = replace(self.latest_progress, phase="done", status="partial",
                                 errors=self.latest_progress.errors + 1)
        trace.peak("RAM proceso · Myboru", ram_peak())
        self.completed = result.status == "complete"
        self._publish(replace(result, timing=trace.snapshot()))
        if failure is not None:
            self.failed.emit(failure)


class AnalysisPane(QWidget):
    changed = Signal()
    idle = Signal()

    def __init__(self, paths, settings, can_start, selected_ids, art_enabled, device, faces, banners):
        super().__init__()
        self.paths, self.settings, self.can_start, self.selected_ids = paths, settings, can_start, selected_ids
        self.art_enabled, self.device, self.faces, self.banners = art_enabled, device, faces, banners
        self.worker = self.progress = self.started = None
        self.gui_timing = ProgressMeasurements()
        self.seconds = 0.0
        self.closing = self.cancelling = False
        self.timer = QTimer(self, interval=1000)
        self.timer.timeout.connect(self._show_bar)
        outer = QVBoxLayout(self)
        scroll = QScrollArea(widgetResizable=True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        page = QWidget()
        scroll.setWidget(page)
        outer.addWidget(scroll)
        layout = self.content = QVBoxLayout(page)

        source = QGroupBox("Análisis de origen")
        source_layout = QVBoxLayout(source)
        self.models = QLabel(wordWrap=True)
        source_layout.addWidget(self.models)
        self.threshold_profile = QLabel(wordWrap=True, textFormat=Qt.TextFormat.PlainText)
        self.threshold_profile.hide()
        source_layout.addWidget(self.threshold_profile)
        self.start = QPushButton("Analizar rutas de origen", clicked=self._launch)
        self.start.setObjectName("primary")
        self.source_faces = QCheckBox("Incluir análisis facial")
        self.source_faces.setToolTip("Procesa los rostros de Vida real y Sin clasificar.")
        self._row(source_layout, (self.start, self.source_faces))
        layout.addWidget(source)

        repeat = QGroupBox("Reanalizar imágenes")
        form = QVBoxLayout(repeat)
        self.states = {key: QCheckBox(title, checked=key == "unclassified") for key, title in (
            ("identified", "Identificadas"), ("review", "Requiere confirmación"),
            ("unclassified", "Sin clasificar"),
        )}
        self.roles = {key: QCheckBox(title, checked=True) for key, title in (
            ("source", "Rutas de origen"), ("destination", "Biblioteca"),
        )}
        self.repeat_type = QCheckBox("Tipo visual", checked=True)
        self.repeat_labels = QCheckBox("Etiquetas", checked=True)
        self.repeat_faces = QCheckBox("Incluir análisis facial")
        self._row(form, tuple(self.states.values()), "Estados")
        self._row(form, tuple(self.roles.values()), "Ubicaciones")
        self._row(form, (self.repeat_type, self.repeat_labels, self.repeat_faces), "Operaciones")
        self.states["unclassified"].setToolTip("Tipo visual pendiente. Sin identificar es un estado de organización.")
        self.reanalyze = QPushButton("Revisar alcance y reanalizar…", clicked=self._launch_repeat)
        form.addWidget(self.reanalyze, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(repeat)

        self.review_button = QPushButton("Revisar grupos y personas…", clicked=lambda: faces.review())
        self.selected_faces = QPushButton("Analizar rostros de una selección…", clicked=self._launch_faces)
        self._row(layout, (self.review_button, self.selected_faces))
        self.pause = QPushButton("Pausar", clicked=lambda: self.worker.control.pause())
        self.resume = QPushButton("Reanudar", clicked=lambda: self.worker.control.resume())
        self.cancel = QPushButton("Cancelar", clicked=self._cancel)
        self.technical = QPushButton("Resumen técnico…", clicked=self._technical_report)
        self.technical.setEnabled(False)
        self.save_report = QPushButton("Guardar informe…", clicked=self._save_technical_report)
        self.save_report.setEnabled(False)
        self._row(layout, (self.pause, self.resume, self.cancel, self.technical, self.save_report))
        self.status = QLabel(wordWrap=True)
        self.status.setObjectName("statusText")
        layout.addWidget(self.status)
        self.bar = QProgressBar()
        self.bar.setAccessibleName("Progreso y tiempo del análisis de imágenes")
        layout.addWidget(self.bar)
        self.steps = AnalysisSteps(banners.motion_reduced)
        layout.addWidget(self.steps)
        self.log = QPlainTextEdit(readOnly=True)
        self.log.setMaximumBlockCount(300)
        self.log.setPlaceholderText("Avisos y errores de imágenes.")
        self.log.setMinimumHeight(90)
        self.show_log = QCheckBox("Mostrar registro", checked=True)
        self.show_log.toggled.connect(self.log.setVisible)
        layout.addWidget(self.show_log, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(self.log, 1)

        self.settings.changed.connect(self.refresh_models)
        self.refresh_models()
        self._buttons()
        self._show_bar()

    def add_label_tools(self, tags):
        self.specialist_toggle = QPushButton("Herramientas de etiquetado", checkable=True)
        self.specialist_toggle.setToolTip("Completa SFW/NSFW o reanuda una sesión de etiquetado anterior.")
        self.specialist_toggle.toggled.connect(tags.setVisible)
        self.content.insertWidget(self.content.count() - 1, self.specialist_toggle,
                                  alignment=Qt.AlignmentFlag.AlignLeft)
        self.content.insertWidget(self.content.count() - 1, tags)
        tags.hide()

    @staticmethod
    def _row(layout, widgets, title=None):
        row = QHBoxLayout()
        if title:
            label = QLabel(title)
            label.setMinimumWidth(84)
            row.addWidget(label)
        for widget in widgets:
            row.addWidget(widget)
        row.addStretch()
        layout.addLayout(row)

    def refresh_models(self):
        specialist = MODEL_NAMES[self.settings.active_source] if self.art_enabled() else "Desactivado"
        self.models.setText(f"Tipo y Vida real · SigLIP 2   |   Arte digital · {specialist}")

    def _buttons(self):
        active = self.worker is not None
        state = self.progress.status if self.progress is not None else "running"
        waiting = active and self.worker.plan.needs_confirmation and not self.worker.start_requested.is_set()
        editable = (self.start, self.reanalyze, self.review_button, self.selected_faces, self.source_faces,
                    self.repeat_type, self.repeat_labels, self.repeat_faces, *self.roles.values(), *self.states.values())
        for widget in editable:
            widget.setEnabled(not active and not self.closing)
        self.pause.setEnabled(active and not waiting and not self.cancelling and state == "running")
        self.resume.setEnabled(active and not self.cancelling and state == "paused")
        self.cancel.setEnabled(active and not self.cancelling)

    def _can_launch(self):
        if self.worker is not None or self.closing:
            return False
        if not self.can_start():
            self.status.setText("Espera a que termine la operación activa.")
            return False
        return True

    def _launch(self):
        if self._can_launch():
            self._start_worker(AnalysisPlan(scan_sources=True, faces=self.source_faces.isChecked()))

    def _launch_repeat(self):
        if not self._can_launch():
            return
        roles = tuple(key for key, value in self.roles.items() if value.isChecked())
        states = tuple(key for key, value in self.states.items() if value.isChecked())
        run_type, run_labels, faces = (box.isChecked() for box in (
            self.repeat_type, self.repeat_labels, self.repeat_faces,
        ))
        if not roles or not states or not (run_type or run_labels or faces):
            self.status.setText("Selecciona al menos una ubicación, un estado y una operación.")
            return
        self._start_worker(AnalysisPlan(roles, states, run_type=run_type, run_labels=run_labels,
                                        faces=faces, repeat=True))

    def _launch_faces(self):
        if not self._can_launch():
            return
        available = {label: (role, self.selected_ids(role)) for role, label in (
            ("destination", "Biblioteca"), ("source", "Organizar"),
        )}
        names = [label for label, (_, ids) in available.items() if ids]
        if not names:
            self.status.setText("Selecciona imágenes en Biblioteca u Organizar.")
            return
        name, ok = QInputDialog.getItem(self, "Analizar rostros", "Vista de la selección", names, 0, False)
        if ok and self._can_launch():
            role, ids = available[name]
            self._start_worker(AnalysisPlan((role,), selection=tuple(ids), run_type=False, run_labels=False,
                                            faces=True, repeat=True))

    def launch_selection(self, entries, *, force):
        if not entries or not self._can_launch():
            return False
        self._start_worker(AnalysisPlan(("source", "destination"),
                                        selection=tuple(image_id for image_id, _, _ in entries), repeat=force))
        return True

    def _start_worker(self, plan):
        self.progress, self.seconds = None, 0.0
        self.gui_timing = ProgressMeasurements()
        self.technical.setEnabled(False)
        self.save_report.setEnabled(False)
        self.cancelling = False
        self.started = None if plan.needs_confirmation else monotonic()
        if self.started is not None:
            self.timer.start()
        self.log.clear()
        self.status.setText("Buscando imágenes elegibles…")
        self.steps.update_steps(tuple(initial_steps(plan).values()))
        self.banners.resolve("analysis")
        self.banners.process("analysis", "Análisis", "Preparando selección", cancel=self._cancel)
        worker = AnalysisWorker(self.paths, plan, self.art_enabled(), self.device(),
                                self.faces.device.currentData(), self)
        self.worker = worker
        worker.progress.connect(self._progress)
        worker.message.connect(self._append_log)
        worker.failed.connect(self._failed)
        worker.confirmation_requested.connect(self._confirm_plan)
        worker.finished.connect(self._finished)
        self._buttons()
        self._show_bar()
        worker.start()

    def _confirm_plan(self, counts):
        worker = self.worker
        if self.closing or worker is None or worker.start_requested.is_set():
            return
        models = []
        if counts.use_siglip:
            models.append("SigLIP 2")
        if counts.use_specialist:
            models.append(MODEL_NAMES[self.settings.active_source])
        if worker.plan.faces and (counts.facial or worker.plan.run_type):
            models.append("YuNet + SFace (según el tipo definitivo)")
        message = (f"Imágenes elegibles · {counts.eligible}\n"
                   f"Identificadas · {counts.identified}   |   Requiere confirmación · {counts.review}\n"
                   f"Sin clasificar (tipo visual) · {counts.unclassified}\n"
                   f"Sin identificar (organización) · {counts.unidentified}\n"
                   "Los recuentos de estado pueden solaparse.\n\n"
                   f"Análisis visual · {counts.visual}   |   Rostros pendientes según el tipo actual · {counts.facial}\n"
                   f"Modelos previstos · {', '.join(models)}\n"
                   "Las decisiones manuales se conservan. ¿Iniciar el análisis?")
        title = "Confirmar reanálisis"
        if worker.plan.selection is not None:
            if worker.plan.faces and not worker.plan.run_type and not worker.plan.run_labels:
                title = "Analizar rostros"
            else:
                title = "Volver a etiquetar imágenes seleccionadas" if worker.plan.repeat else "Analizar etiquetas"
        answer = QMessageBox.question(self, title, message,
                                     QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                     QMessageBox.StandardButton.No)
        worker.confirm(answer == QMessageBox.StandardButton.Yes and not self.closing)
        if worker.approved:
            self.started = monotonic()
            self.timer.start()
        self._buttons()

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
        indeterminate = not total and self.worker is not None and self.started is not None and not self.banners.motion_reduced
        self.bar.setRange(0, 0 if indeterminate else max(1, total))
        self.bar.setValue(processed)
        elapsed_text = f"{hours:02}:{minutes:02}:{seconds:02}"
        self.bar.setFormat(f"{processed} / {total} · {elapsed_text}" if total else elapsed_text)

    def _append_log(self, message):
        started = perf_counter_ns()
        self.log.appendPlainText(message)
        self.gui_timing.log_events += 1
        self.gui_timing.log_ns += perf_counter_ns() - started

    def _progress(self, progress):
        arrived = perf_counter_ns()
        self._apply_progress(progress)
        self.gui_timing.observe(progress.emitted_ns, arrived, perf_counter_ns())
        if progress.phase == "done" and progress.timing is not None:
            self.save_report.setEnabled(True)
            self.log.appendPlainText("\n" + self._report_text())

    def _apply_progress(self, progress):
        self.progress = progress
        self.steps.update_steps(progress.steps or self.steps.current, progress.status)
        if progress.status == "running" and self.started is None:
            self.started = monotonic()
            self.timer.start()
        elif progress.status != "running":
            self._pause_clock()
        if progress.phase == "done":
            self.banners.finish("analysis")
            self.technical.setEnabled(True)
            if progress.errors or progress.status == "partial":
                self._notice("Análisis con incidencias", "Algunas imágenes o etapas requieren revisión.")
            if progress.status == "empty":
                message = "0 imágenes elegibles para estas operaciones."
            else:
                title = {"complete": "Análisis finalizado", "cancelled": "Análisis cancelado",
                         "partial": "Análisis parcial"}[progress.status]
                message = (f"{title} · {progress.typed} tipos evaluados · "
                           f"{progress.general_labels} etiquetas generales · "
                           f"{progress.specialized} analizadas con el especialista · "
                           f"{progress.facial} imágenes con análisis facial, {progress.faces} rostros · "
                           f"{progress.reused} resultados reutilizados · {progress.errors} errores")
                if progress.pending_art:
                    message += f" · {progress.pending_art} pendientes del modelo de arte"
        else:
            phase = {"siglip": "SigLIP 2 · Tipo y etiquetas generales",
                     "specialist": "Etiquetado de Arte digital", "faces": "Detección y reconocimiento facial",
                     "save": "Guardando y finalizando resultados",
                     "index": f"Buscando en rutas de origen · {progress.indexed} imágenes indexadas"}[progress.phase]
            if progress.phase == "specialist" and progress.specialist_precision in PIXAI_PRECISIONS:
                phase += f" · PixAI {PIXAI_PRECISIONS[progress.specialist_precision]}"
            message = ("En pausa · " if progress.status == "paused" else "") + phase
            if self.worker is not None:
                paused = progress.status == "paused"
                self.banners.process("analysis", "Análisis", phase,
                                     status="cancelling" if self.cancelling else progress.status,
                                     count=progress.processed if progress.phase_total else None,
                                     total=progress.phase_total, pause=self.worker.control.resume if paused else self.worker.control.pause,
                                     cancel=self._cancel)
        if progress.phase == "done" and progress.timing is not None:
            message += f" · {progress.timing.total_ns / 1_000_000_000:.2f} s totales"
        self.status.setText(message)
        self._show_bar()
        self._buttons()

    def _report_text(self):
        progress = self.progress
        if progress.timing is not None:
            return format_report(progress.timing, progress.status, self.gui_timing)
        counts = (f"Imágenes indexadas {progress.indexed} · Tipos evaluados {progress.typed} · "
                  f"Etiquetas generales {progress.general_labels} · Especialista {progress.specialized} · "
                  f"Imágenes con análisis facial {progress.facial} · Errores {progress.errors}")
        timings = "\n".join(f"{model} · {seconds:.2f} s" for model, seconds in progress.model_times)
        text = f"{counts}\nTiempo activo de la operación {self.seconds:.2f} s"
        if timings:
            text += "\n\nTiempo por modelo\n" + timings
        return text

    def _technical_report(self):
        if self.progress is not None:
            show_details(self, "Resumen técnico del análisis", self._report_text())

    def _save_technical_report(self):
        if self.progress is None or self.progress.timing is None:
            return
        path, _ = QFileDialog.getSaveFileName(self, "Guardar informe de análisis", "myboru-analisis.txt",
                                             "Informe de texto (*.txt)")
        if not path:
            return
        payload = (self._report_text() + "\n").encode("utf-8")
        file = QSaveFile(path)
        if (not file.open(QIODevice.OpenModeFlag.WriteOnly) or file.write(payload) != len(payload)
                or not file.commit()):
            QMessageBox.warning(self, "Informe de análisis", "No se pudo guardar el informe.")

    def _notice(self, title, message):
        self.banners.problem("analysis", title, message,
                             details=lambda: show_details(self, title, self.log.toPlainText()))

    def _failed(self, error):
        self.status.setText(error)
        self.log.appendPlainText(error)
        self.steps.update_steps(tuple("error" if state in ("active", "paused") else state for state in self.steps.current))
        self.banners.finish("analysis")
        self._notice("Análisis interrumpido", "Consulta el registro para ver la etapa y el motivo.")

    def _cancel(self):
        if self.worker is not None:
            self.cancelling = True
            self.worker.cancel()
            self.banners.process("analysis", "Análisis", "Guardando avance", status="cancelling")
            self._buttons()

    def _finished(self):
        worker, self.worker = self.worker, None
        self.banners.finish("analysis")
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
