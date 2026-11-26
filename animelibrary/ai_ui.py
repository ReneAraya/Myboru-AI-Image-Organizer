import winsound
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QThread, QTimer, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QPlainTextEdit, QProgressBar, QPushButton, QTabWidget, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget, QAbstractItemView, QHeaderView,
)

from .ai_jobs import InferenceJob, InferenceProgress, latest_session
from .ai_model import AiOptions, PIXAI_THRESHOLDS, load_options, save_options
from .background import TaskPool, submit
from .database import connect
from .files import open_original, signature
from .indexer import ScanControl
from .model_registry import exclusive_inference, import_model, installed_bundle, model_bundle, open_model
from .pixai_assets import PIXAI_FOLDER, WEIGHTS
from .profiles import REAL_UNAVAILABLE
from .tag_store import AI_SOURCE, MODEL_NAMES, PIXAI_SOURCE, add_aliases, catalog_entries


STATES = {
    "running": "Etiquetando",
    "paused": "Etiquetado en pausa",
    "cancelled": "Etiquetado cancelado · avance guardado",
    "interrupted": "Etiquetado interrumpido · avance guardado",
    "complete": "Etiquetado finalizado",
}


class AiWorker(QThread):
    progress = Signal(object)
    message = Signal(str)
    failed = Signal(str)
    model_state = Signal(str, str)

    def __init__(self, paths, resume, parent, *, ratings_only=False, selection=None):
        super().__init__(parent)
        self.paths, self.resume = paths, resume
        self.ratings_only = ratings_only
        self.selection = selection
        self.control = ScanControl()
        self.completed = False

    def run(self):
        source = AI_SOURCE
        last_status = None
        try:
            options = load_options(self.paths)
            if self.ratings_only or self.selection is not None:
                options = replace(options, model=PIXAI_SOURCE)
            source = options.model
            bundle = installed_bundle(self.paths, source)

            def report(update):
                nonlocal last_status
                last_status = update.status
                if update.device:
                    self.model_state.emit(source, f"Último dispositivo · {update.device}")
                elif update.status == "complete":
                    self.model_state.emit(source, "Sin imágenes pendientes")
                self.progress.emit(update)

            with exclusive_inference(), closing(connect(self.paths.database)) as conn:
                self.model_state.emit(source, "Preparando el modelo…")
                scope = {} if self.selection is None else {"selection": self.selection}
                InferenceJob(
                    conn, options, bundle, self.control, report, self.message.emit, open_model,
                    ratings_only=self.ratings_only, **scope,
                ).run(self.resume)
            self.completed = last_status == "complete"
        except Exception as error:
            message = str(error) or type(error).__name__
            self.model_state.emit(source, message)
            self.failed.emit(message)


class AiSettingsPane(QWidget):
    changed = Signal()
    idle = Signal()

    def __init__(self, paths, *, art_enabled=True):
        super().__init__()
        self.paths = paths
        self.art_enabled = art_enabled
        self.importing = False
        self.testing = False
        self.can_test = lambda: True
        self.pool = TaskPool(self)
        self.pool.setMaxThreadCount(1)
        self.bundle = None
        self.active_source = AI_SOURCE
        self.observations = {}
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 15, 18, 15)
        self.art_model_panel = QWidget()
        layout = QVBoxLayout(self.art_model_panel)
        layout.setContentsMargins(0, 0, 0, 0)
        root.addWidget(self.art_model_panel)
        self.real_model_note = QLabel(REAL_UNAVAILABLE)
        self.real_model_note.setWordWrap(True)
        self.real_model_note.hide()
        root.addWidget(self.real_model_note)
        heading = QLabel("Modelos de IA local")
        heading.setObjectName("sectionTitle")
        layout.addWidget(heading)
        model_row = QFormLayout()
        self.source = QComboBox()
        self.source.setToolTip("Elige el modelo local que usará el etiquetado general.")
        for key, title in MODEL_NAMES.items():
            self.source.addItem(title, key)
        model_row.addRow("Modelo para etiquetado", self.source)
        layout.addLayout(model_row)
        self.model_status = QLabel()
        self.model_status.setTextFormat(Qt.TextFormat.PlainText)
        self.model_status.setWordWrap(True)
        layout.addWidget(self.model_status)
        import_row = QHBoxLayout()
        self.import_button = QPushButton("Importar modelo local…")
        self.import_button.setToolTip("Selecciona los archivos del modelo instalado en tu equipo.")
        self.import_button.clicked.connect(self._pick_model)
        import_row.addWidget(self.import_button)
        self.test_button = QPushButton("Probar una imagen…")
        self.test_button.setToolTip("Ejecuta una inferencia local de prueba sobre una imagen elegida.")
        self.test_button.clicked.connect(self._test)
        import_row.addWidget(self.test_button)
        import_row.addStretch()
        layout.addLayout(import_row)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        self.hint.setProperty("muted", True)
        layout.addWidget(self.hint)

        form = QFormLayout()
        self.device = QComboBox()
        self.device.setToolTip("Elige el dispositivo que usará la inferencia local.")
        self.device.addItem("Automático (CUDA si está disponible)", "auto")
        self.device.addItem("Solo CPU", "cpu")
        form.addRow("Dispositivo", self.device)
        layout.addLayout(form)
        self.wd_fields = QWidget()
        wd_form = QFormLayout(self.wd_fields)
        wd_form.setContentsMargins(0, 0, 0, 0)
        self.general = self._threshold()
        self.character = self._threshold()
        wd_form.addRow("Umbral general", self.general)
        wd_form.addRow("Umbral de personajes", self.character)
        self.batch = QComboBox()
        self.batch.setToolTip("Ajusta el tamaño de los lotes del modelo que admite este control.")
        for count in (1, 2, 4):
            self.batch.addItem(str(count), count)
        wd_form.addRow("Imágenes por lote de guardado", self.batch)
        layout.addWidget(self.wd_fields)

        self.pixai_fields = QWidget()
        threshold_row = QHBoxLayout(self.pixai_fields)
        threshold_row.setContentsMargins(0, 0, 0, 0)
        forms = QFormLayout(), QFormLayout()
        for form in forms:
            threshold_row.addLayout(form, 1)
        names = {"general": "General", "character": "Personaje", "copyright": "Anime o franquicia",
                 "style": "Estilo", "meta": "Metadatos", "rating": "Clasificación"}
        self.thresholds = {}
        for index, category in enumerate(PIXAI_THRESHOLDS):
            widget = self._threshold()
            self.thresholds[category] = widget
            forms[index // 3].addRow(names[category], widget)
        layout.addWidget(self.pixai_fields)

        save_row = QHBoxLayout()
        save = QPushButton("Guardar ajustes")
        save.setToolTip("Conserva el modelo, dispositivo y umbrales elegidos.")
        save.clicked.connect(self._save)
        save_row.addWidget(save)
        save_row.addStretch()
        layout.addLayout(save_row)
        layout = root
        self.completion_sound = QCheckBox("Reproducir sonido al finalizar procesos")
        self.completion_sound.setToolTip("Reproduce una notificación breve al finalizar el etiquetado o el escaneo de Ubicaciones.")
        self.completion_sound.setChecked(paths.load_completion_sound())
        self.completion_sound.toggled.connect(self._save_completion_sound)
        layout.addWidget(self.completion_sound)
        self.notice = QLabel()
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)
        layout.addStretch(1)
        try:
            options = load_options(paths)
        except Exception as error:
            options = AiOptions(model=PIXAI_SOURCE)
            self.notice.setText(f"No se pudo leer la configuración. {error}")
        self.active_source = options.model
        self.source.setCurrentIndex(self.source.findData(options.model))
        self.device.setCurrentIndex(self.device.findData(options.device))
        for category, value in options.pixai_thresholds.items():
            self.thresholds[category].setValue(value)
        self.general.setValue(options.general)
        self.character.setValue(options.character)
        self.batch.setCurrentIndex(self.batch.findData(options.batch))
        self.source.currentIndexChanged.connect(self._show_bundle)
        self._show_bundle()

    def set_profile(self, profile):
        self.art_model_panel.setVisible(profile != "real")
        self.real_model_note.setVisible(profile == "real")
        self._show_bundle()

    @staticmethod
    def _threshold():
        widget = QDoubleSpinBox()
        widget.setRange(0.01, 0.99)
        widget.setDecimals(2)
        widget.setSingleStep(0.05)
        return widget

    def _show_bundle(self):
        source = self.source.currentData()
        entries = []
        bundles = {}
        for key, title in MODEL_NAMES.items():
            try:
                bundles[key] = model_bundle(self.paths, key)
                state = "Instalado" if bundles[key] else "Pendiente de importar"
            except Exception as error:
                bundles[key] = None
                state = str(error)
            active = " · seleccionado para etiquetar" if key == self.active_source else ""
            observed = self.observations.get(key)
            entries.append(f"{title} · {state}{active}" + (f" · {observed}" if observed else ""))
        if not self.art_enabled:
            entries.insert(0, "Análisis de arte desactivado en Perfil.")
        self.model_status.setText("\n".join(entries))
        self.bundle = bundles[self.active_source]
        pixai = source == PIXAI_SOURCE
        self.wd_fields.setVisible(not pixai)
        self.pixai_fields.setVisible(pixai)
        self.hint.setText(
            "PixAI procesa una imagen por vez en FP32. Importa model.safetensors o verifica el archivo local."
            if pixai else "Importa la carpeta con model.onnx y selected_tags.csv de WD."
        )
        busy = self.importing or self.testing
        self.import_button.setEnabled(not busy and bundles[source] is None)
        self.test_button.setEnabled(self.art_enabled and not busy and bundles[source] is not None)

    def record_observation(self, source, message):
        if self.observations.get(source) != message:
            self.observations[source] = message
            self._show_bundle()

    def _pick_model(self):
        source = self.source.currentData()
        if source == PIXAI_SOURCE:
            target = self.paths.models / PIXAI_FOLDER / WEIGHTS
            if target.is_file():
                chosen = str(target)
            else:
                chosen, _ = QFileDialog.getOpenFileName(
                    self, "Pesos oficiales de PixAI v1.0", "", "Safetensors (*.safetensors)"
                )
        else:
            chosen = QFileDialog.getExistingDirectory(self, "Carpeta de WD SwinV2 Tagger v3")
        if not chosen:
            return
        self.importing = True
        self._show_bundle()
        self.notice.setText("Verificando y preparando los archivos del modelo…")
        submit(self.pool, lambda: import_model(self.paths, source, Path(chosen)),
               self._imported, self._import_error)

    def _imported(self, _):
        self.notice.setText("Archivos importados. Puedes iniciar el etiquetado desde Etiquetas.")
        self._finish_import()

    def _import_error(self, message):
        self.notice.setText(f"No se pudo importar el modelo. {message}")
        self._finish_import()

    def _finish_import(self):
        self.importing = False
        self._show_bundle()
        self.changed.emit()
        self.idle.emit()

    def _options(self):
        return AiOptions(
            device=self.device.currentData(), general=self.general.value(), character=self.character.value(),
            batch=self.batch.currentData(), model=self.source.currentData(),
            **{f"pixai_{key}": widget.value() for key, widget in self.thresholds.items()},
        )

    def _test(self):
        if not self.art_enabled:
            self.notice.setText("Activa el análisis de arte en Perfil.")
            return
        if self.testing or self.importing or not self.can_test():
            self.notice.setText("Espera a que termine la operación activa.")
            return
        filename, _ = QFileDialog.getOpenFileName(
            self, "Probar una imagen local", "",
            "Imágenes (*.png *.jpg *.jpeg *.webp *.gif *.bmp *.tif *.tiff *.avif *.ico)",
        )
        if not filename:
            return
        options = self._options()
        self.testing = True
        self.notice.setText("Cargando el modelo para la prueba local…")
        self._show_bundle()
        submit(self.pool, lambda: self._probe(Path(filename), options),
               lambda result: self._finish_test(options.model, result),
               lambda error: self._finish_test(options.model, f"Error de prueba. {error}"))

    def _probe(self, path, options):
        with exclusive_inference():
            with open_original(path) as (_, record):
                expected = signature(record)
            bundle = installed_bundle(self.paths, options.model)
            model = open_model(bundle, options)
            try:
                labels, _ = model.predict(path, expected)
                detail = f"{model.device} · {len(labels)} etiquetas detectadas"
                if elapsed := getattr(model, "last_elapsed_ms", None):
                    detail += f" · {elapsed / 1000:.2f} s".replace(".", ",")
                return detail
            finally:
                model.close()

    def _finish_test(self, source, message):
        self.testing = False
        self.record_observation(source, message)
        self._show_bundle()
        self.notice.setText(message)
        self.idle.emit()

    def notify_completion(self):
        if not self.completion_sound.isChecked():
            return
        try:
            winsound.PlaySound(
                "SystemNotification",
                winsound.SND_ALIAS | winsound.SND_ASYNC | winsound.SND_NODEFAULT | winsound.SND_SYSTEM,
            )
        except RuntimeError:
            pass  # Windows may have no sound configured for this event.

    def _save_completion_sound(self, enabled):
        try:
            self.paths.save_completion_sound(enabled)
        except OSError as error:
            self.notice.setText(f"No se pudo guardar la preferencia de sonido. {error}")

    def _save(self):
        try:
            options = self._options()
            save_options(self.paths, options)
            self.active_source = options.model
            self._show_bundle()
            self.changed.emit()
            self.notice.setText("Modelo y ajustes guardados para el siguiente etiquetado.")
        except (ValueError, OSError) as error:
            self.notice.setText(f"No se pudieron guardar los ajustes. {error}")


class TagsPane(QWidget):
    changed = Signal()
    idle = Signal()

    def __init__(self, paths, settings):
        super().__init__()
        self.paths, self.settings = paths, settings
        self.can_start = lambda: True
        self.worker = None
        self.latest = None
        self.loaded_source = settings.active_source
        self.ratings_only = False
        self.reanalysis = False
        self._shown_progress = None
        self._elapsed_seconds = None
        self._elapsed_started = None
        self.elapsed_timer = QTimer(self, interval=1000)
        self.elapsed_timer.timeout.connect(self._show_progress_text)
        self.paused = False
        self.cancelling = False
        self.closing = False
        layout = QVBoxLayout(self)
        self.analysis_tabs = QTabWidget()
        self.analysis_tabs.addTab(self._job_tab(), "Etiquetado y revisión")
        self.analysis_tabs.addTab(self._catalog_tab(), "Nombres y alias")
        self.real_tab = QLabel(REAL_UNAVAILABLE)
        self.real_tab.setMargin(12)
        self.real_tab.setWordWrap(True)
        self.real_tab.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.analysis_tabs.addTab(self.real_tab, "Vida real")
        self.analysis_tabs.setTabVisible(2, False)
        layout.addWidget(self.analysis_tabs)
        self.settings.changed.connect(self._model_changed)
        self._load_latest()
        self._buttons()
        self._catalog_refresh()

    def add_type_classification(self, pane):
        self.analysis_tabs.addTab(pane, "Clasificar tipo de imagen")

    def set_profile(self, profile):
        real = profile == "real"
        was_real = self.analysis_tabs.currentWidget() is self.real_tab
        self.analysis_tabs.setTabVisible(2, real)
        self.analysis_tabs.setTabVisible(0, not real)
        if real or was_real:
            self.analysis_tabs.setCurrentIndex(2 if real else 0)
        self._buttons()

    def _job_tab(self):
        widget = QWidget()
        layout = QVBoxLayout(widget)
        action = QHBoxLayout()
        self.start = QPushButton("Etiquetar biblioteca")
        self.start.setToolTip("Etiqueta las imágenes de Arte digital pendientes con el modelo seleccionado.")
        self.start.setObjectName("primary")
        self.pause = QPushButton("Pausar")
        self.pause.setToolTip("Suspende el procesamiento cuando llegue al siguiente punto seguro.")
        self.resume = QPushButton("Reanudar")
        self.resume.setToolTip("Continúa el proceso pausado o la sesión de etiquetado guardada.")
        self.cancel = QPushButton("Cancelar")
        self.cancel.setToolTip("Detiene la inferencia y guarda el trabajo ya completado.")
        self.complete_ratings = QPushButton("Completar clasificación de Biblioteca")
        self.complete_ratings.setToolTip("Usa PixAI para completar SFW/NSFW en imágenes de Arte digital ordenadas.")
        self.complete_ratings.clicked.connect(lambda: self._launch(False, ratings_only=True))
        self.start.clicked.connect(lambda: self._launch(False))
        self.pause.clicked.connect(self._pause)
        self.resume.clicked.connect(self._resume)
        self.cancel.clicked.connect(self._cancel)
        for button in (self.start, self.complete_ratings, self.pause, self.resume, self.cancel):
            action.addWidget(button)
        action.addStretch()
        layout.addLayout(action)
        self.status = QLabel()
        self.status.setObjectName("statusText")
        layout.addWidget(self.status)
        self.bar = QProgressBar()
        self.bar.setObjectName("taggingProgress")
        self.bar.setAccessibleName("Progreso y tiempo de etiquetado")
        self.bar.setMinimumHeight(22)
        self.bar.setValue(0)
        self.bar.setFormat("Sin etiquetado")
        layout.addWidget(self.bar)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(300)
        self.log.setPlaceholderText("Aquí aparecen los avisos y errores de IA.")
        layout.addWidget(self.log, 1)
        return widget

    def _catalog_tab(self):
        widget = QWidget()
        layout = QVBoxLayout(widget)
        form = QFormLayout()
        self.kind = QComboBox()
        self.kind.addItem("Anime", "anime")
        self.kind.addItem("Personaje", "character")
        form.addRow("Categoría", self.kind)
        self.name = QLineEdit()
        self.name.setMaxLength(240)
        self.name.setPlaceholderText("Nombre canónico")
        form.addRow("Nombre", self.name)
        self.aliases = QLineEdit()
        self.aliases.setPlaceholderText("Alias separados por comas")
        form.addRow("Alias", self.aliases)
        layout.addLayout(form)
        first = QHBoxLayout()
        add = QPushButton("Guardar nombre y alias")
        add.setToolTip("Añade los nombres alternativos al catálogo para encontrarlos en las búsquedas.")
        add.clicked.connect(self._save_catalog_entry)
        first.addWidget(add)
        first.addStretch()
        layout.addLayout(first)
        self.catalog_note = QLabel()
        self.catalog_note.setWordWrap(True)
        layout.addWidget(self.catalog_note)
        self.prefix = QLineEdit()
        self.prefix.setPlaceholderText("Filtrar nombres y alias")
        self.prefix.returnPressed.connect(self._catalog_refresh)
        self.kind.currentIndexChanged.connect(self._catalog_refresh)
        layout.addWidget(self.prefix)
        self.entries = QTableWidget(0, 2)
        self.entries.setHorizontalHeaderLabels(["Nombre", "Términos de búsqueda"])
        self.entries.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.entries.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.entries.cellDoubleClicked.connect(self._use_catalog_row)
        layout.addWidget(self.entries, 1)
        return widget

    def _use_catalog_row(self, row, _):
        self.name.setText(self.entries.item(row, 0).text())

    def _catalog_refresh(self):
        try:
            with closing(connect(self.paths.database)) as conn:
                results = catalog_entries(conn, self.kind.currentData(), self.prefix.text())
            self.entries.setRowCount(len(results))
            for row, item in enumerate(results):
                for column, value in enumerate(item):
                    self.entries.setItem(row, column, QTableWidgetItem(value))
        except Exception as error:
            self.catalog_note.setText(str(error))

    def _save_catalog_entry(self):
        try:
            with closing(connect(self.paths.database)) as conn:
                add_aliases(
                    conn, self.kind.currentData(), self.name.text(),
                    tuple(value.strip() for value in self.aliases.text().split(",") if value.strip()),
                )
            self.catalog_note.setText("Nombre y alias guardados.")
            self.aliases.clear()
            self._catalog_refresh()
            self.changed.emit()
        except Exception as error:
            self.catalog_note.setText(str(error))

    def _model_changed(self):
        if self.worker is None:
            self.loaded_source = self.settings.active_source
            self.ratings_only = self.reanalysis = False
            self.latest = self._shown_progress = None
            self._elapsed_seconds = None
            self.log.clear()
            self.bar.setValue(0)
            self._show_progress_text()
            self._load_latest()
        self._buttons()

    def _load_latest(self):
        try:
            with closing(connect(self.paths.database)) as conn:
                row = latest_session(conn, self.settings.active_source)
                if row is None:
                    return
                self._show(InferenceProgress(
                    row["id"], row["status"], row["total"], row["processed"], row["errors"]
                ))
                if row["errors"]:
                    log = conn.execute(
                        """SELECT i.name, e.message FROM tag_errors e JOIN images i ON i.id = e.image_id
                           WHERE e.session_id = ? ORDER BY e.image_id DESC LIMIT 40""",
                        (row["id"],),
                    ).fetchall()
                    for item in reversed(log):
                        self.log.appendPlainText(f'{item["name"]} · {item["message"]}')
        except Exception as error:
            self.log.appendPlainText(str(error))

    def _buttons(self):
        ready = self.settings.bundle is not None
        active = self.worker is not None
        resumable = self.latest is not None and self.latest.status != "complete"
        art_enabled = self.settings.art_enabled
        self.start.setEnabled(art_enabled and ready and not active and not self.closing)
        self.complete_ratings.setEnabled(art_enabled and not active and not self.closing)
        self.resume.setEnabled(art_enabled and not self.closing and (
            (active and self.paused and not self.cancelling) or (not active and ready and resumable)
        ))
        self.pause.setEnabled(active and not self.paused and not self.cancelling)
        self.cancel.setEnabled(active and not self.cancelling)
        if not active and self._elapsed_seconds is None:
            if not art_enabled:
                self.status.setText("Activa el análisis de arte en Perfil para ejecutar modelos.")
            elif not ready:
                self.status.setText(f"Importa {MODEL_NAMES[self.settings.active_source]} en Configuración.")
            elif self.latest is None:
                self.status.setText(f"{MODEL_NAMES[self.settings.active_source]} listo para etiquetar.")

    def reanalyze(self, selection):
        return self._launch(False, selection=selection)

    def _launch(self, resume, *, ratings_only=False, selection=None):
        if self.worker is not None or self.closing:
            return
        if not self.settings.art_enabled:
            self.status.setText("Activa el análisis de arte en Perfil para ejecutar modelos.")
            return
        if not self.can_start():
            self.status.setText("Espera a que termine la operación de archivos.")
            return
        self.paused = self.cancelling = False
        if not resume:
            self.log.clear()
        self.ratings_only = ratings_only
        self.reanalysis = selection is not None
        if not resume or self._shown_progress is not self.latest:
            self._elapsed_seconds = None
        self._elapsed_seconds = self._elapsed_seconds or 0.0
        self._shown_progress = self.latest if resume else None
        if not resume:
            self.bar.setValue(0)
        self._show_progress_text()
        if self.reanalysis:
            message = "Preparando reanálisis con PixAI…"
        elif ratings_only:
            message = "Preparando clasificación de contenido…"
        else:
            message = "Preparando etiquetado…"
        self.status.setText(message)
        worker = AiWorker(self.paths, resume, self, ratings_only=ratings_only, selection=selection)
        self.worker = worker
        worker.progress.connect(self._show)
        worker.message.connect(self.log.appendPlainText)
        worker.failed.connect(self._problem)
        worker.model_state.connect(self.settings.record_observation)
        worker.finished.connect(self._finished)
        self._buttons()
        self._start_elapsed_time()
        worker.start()
        return True

    def _pause(self):
        if self.worker is not None:
            self.paused = True
            self.worker.control.pause()
            self.status.setText("Guardando avance para pausar…")
            self._buttons()

    def _resume(self):
        if self.worker is None:
            self._launch(True)
        else:
            self.paused = False
            self.worker.control.resume()
            self._buttons()

    def _cancel(self):
        if self.worker is not None:
            self.cancelling = True
            self.worker.control.cancel()
            self.status.setText("Guardando avance para cancelar…")
            self._buttons()

    def _start_elapsed_time(self):
        if self._elapsed_started is None:
            self._elapsed_started = monotonic()
            self.elapsed_timer.start()

    def _stop_elapsed_time(self):
        if self._elapsed_started is not None:
            self._elapsed_seconds += monotonic() - self._elapsed_started
            self._elapsed_started = None
            self.elapsed_timer.stop()

    def _show_progress_text(self):
        parts = []
        if (progress := self._shown_progress) is not None:
            parts.append(f"{progress.processed:,} / {progress.total:,}".replace(",", "."))
        if (elapsed := self._elapsed_seconds) is not None:
            if self._elapsed_started is not None:
                elapsed += monotonic() - self._elapsed_started
            hours, seconds = divmod(int(elapsed), 3600)
            minutes, seconds = divmod(seconds, 60)
            parts.append(f"{hours:02}:{minutes:02}:{seconds:02}")
        if progress is not None and progress.errors:
            label = "error" if progress.errors == 1 else "errores"
            parts.append(f"{progress.errors:,} {label}".replace(",", "."))
        self.bar.setFormat(" · ".join(parts) if parts else "Sin etiquetado")

    def _show(self, progress):
        self._shown_progress = progress
        if not self.ratings_only and not self.reanalysis:
            self.latest = progress
        if self.worker is not None:
            if progress.status == "running":
                self._start_elapsed_time()
            else:
                self._stop_elapsed_time()
        device = f" · {progress.device}" if progress.device else ""
        if not self.cancelling or progress.status in ("cancelled", "complete", "interrupted"):
            if self.reanalysis:
                activity = "Reanálisis con PixAI · "
            else:
                activity = "Clasificación de contenido · " if self.ratings_only else ""
            self.status.setText(activity + STATES[progress.status] + device)
        self.bar.setMaximum(max(1, progress.total))
        value = self.bar.maximum() if progress.status == "complete" else progress.processed
        self.bar.setValue(min(value, self.bar.maximum()))
        self._show_progress_text()

    def _problem(self, message):
        self._stop_elapsed_time()
        self._show_progress_text()
        self.status.setText(message)
        self.log.appendPlainText(message)

    def _finished(self):
        worker, self.worker = self.worker, None
        if worker is None:
            return
        worker.deleteLater()
        self._stop_elapsed_time()
        self._show_progress_text()
        self.paused = self.cancelling = False
        if self.loaded_source != self.settings.active_source:
            self._model_changed()
        else:
            self._buttons()
        if worker.completed and not self.closing:
            self.settings.notify_completion()
        self.changed.emit()
        self.idle.emit()

    def stop(self):
        self.closing = True
        self._cancel()
        self._buttons()
