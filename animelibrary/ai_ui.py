import winsound
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QSignalBlocker, QThread, QTimer, Qt, Signal
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDoubleSpinBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMenu,
    QPlainTextEdit, QProgressBar, QPushButton, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget, QAbstractItemView, QHeaderView,
)

from .ai_jobs import InferenceJob, InferenceProgress, latest_session
from .ai_model import AiOptions, PIXAI_PRECISIONS, PIXAI_THRESHOLDS, load_options, save_options
from .background import TaskPool, submit
from .database import connect
from .files import open_original, signature
from .indexer import ScanControl
from .model_registry import (
    exclusive_inference, import_model, installed_bundle, missing_model_dependencies, model_bundle, open_model,
)
from .organization_reanalysis import pixai_outcome, pixai_work
from .pixai_assets import PIXAI_FOLDER, WEIGHTS
from .tag_store import AI_SOURCE, MODEL_NAMES, PIXAI_SOURCE, add_aliases, catalog_entries


STATES = {
    "running": "Etiquetando",
    "paused": "Etiquetado en pausa",
    "cancelled": "Etiquetado cancelado · avance guardado",
    "interrupted": "Etiquetado interrumpido · avance guardado",
    "complete": "Etiquetado finalizado",
    "empty": "0 imágenes elegibles para etiquetar",
}


class AiWorker(QThread):
    progress = Signal(object)
    message = Signal(str)
    failed = Signal(str)
    model_state = Signal(str, str)

    def __init__(self, paths, resume, parent, *, ratings_only=False, selection=None, organization_run=None):
        super().__init__(parent)
        self.paths, self.resume = paths, resume
        self.ratings_only = ratings_only
        self.selection = selection
        self.organization_run = organization_run
        self.control = ScanControl()
        self.completed = False

    def run(self):
        source = AI_SOURCE
        last_status = None
        try:
            options = load_options(self.paths)
            if self.ratings_only or self.selection is not None or self.organization_run is not None:
                options = replace(options, model=PIXAI_SOURCE)
            source = options.model
            bundle = installed_bundle(self.paths, source)

            def report(update):
                nonlocal last_status
                last_status = update.status
                if update.device:
                    self.model_state.emit(source, f"Último dispositivo · {update.device}")
                elif update.status == "empty":
                    self.model_state.emit(source, "0 imágenes elegibles para el modelo")
                self.progress.emit(update)

            with exclusive_inference(), closing(connect(self.paths.database)) as conn:
                self.model_state.emit(source, "Preparando el modelo…")
                scope = {} if self.selection is None else {"selection": self.selection}
                resume = self.resume
                if self.organization_run is not None:
                    selection, session = pixai_work(conn, self.organization_run)
                    if not selection:
                        raise ValueError("Ya no quedan imágenes en este alcance.")
                    scope = {"selection": selection, "organization_run": self.organization_run, "organization_session": session}
                    resume = session is not None
                    self.message.emit(f"Alcance aprobado · {len(selection)} imágenes · "
                                      f"Precisión solicitada · {PIXAI_PRECISIONS[options.pixai_precision]}")
                job = InferenceJob(
                    conn, options, bundle, self.control, report, self.message.emit, open_model,
                    ratings_only=self.ratings_only, **scope,
                )
                try:
                    job.run(resume)
                finally:
                    if self.organization_run is not None:
                        totals = job.precision_totals
                        self.message.emit(f"Resultados guardados en esta pasada · FP32 {totals['fp32']} · FP16 mixto {totals['fp16']} · "
                                          f"Recuperaciones a FP32 {job.precision_fallbacks}")
                        stored, identified, review, unknown = pixai_outcome(conn, self.organization_run)
                        self.message.emit(f"Alcance PixAI · {stored}/{len(selection)} guardadas · {identified} identificadas · "
                                          f"{review} en revisión · {unknown} sin identificar")
                    if job.inference_seconds:
                        self.message.emit(f"Tiempo de llamadas a {MODEL_NAMES[source]} · {job.inference_seconds:.2f} s")
            self.completed = last_status == "complete"
        except Exception as error:
            message = str(error) or type(error).__name__
            self.model_state.emit(source, message)
            self.failed.emit(message)


class AiSettingsPane(QWidget):
    changed = Signal()
    idle = Signal()
    model_status_changed = Signal()

    def __init__(self, paths, *, art_enabled=True, managed_thresholds=False):
        super().__init__()
        self.paths = paths
        self.art_enabled = art_enabled
        self.importing = False
        self.testing = False
        self.can_test = lambda: True
        self.pool = TaskPool(self)
        self.pool.setMaxThreadCount(1)
        self.bundle = None
        self.bundles = {}
        self.bundle_errors = {}
        self.observations = {}
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 15, 18, 15)
        self.art_model_panel = QWidget()
        layout = QVBoxLayout(self.art_model_panel)
        layout.setContentsMargins(0, 0, 0, 0)
        root.addWidget(self.art_model_panel)
        self.model_status = QLabel()
        self.model_status.setTextFormat(Qt.TextFormat.PlainText)
        self.model_status.setWordWrap(True)
        layout.addWidget(self.model_status)
        import_row = QHBoxLayout()
        self.import_button = QPushButton("Importar modelo local…")
        self.import_button.setToolTip("Selecciona el modelo cuyos archivos locales quieres importar o verificar.")
        import_menu = QMenu(self.import_button)
        self.import_actions = {}
        for source, title in MODEL_NAMES.items():
            action = import_menu.addAction(title)
            action.triggered.connect(lambda _, source=source: self._pick_model(source))
            self.import_actions[source] = action
        self.import_button.setMenu(import_menu)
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
        self.primary = QComboBox(accessibleName="Modelo principal de Arte digital")
        for source, title in MODEL_NAMES.items():
            self.primary.addItem(title, source)
        form.addRow("Modelo principal", self.primary)
        self.alternate = QLabel()
        form.addRow("Alternativa", self.alternate)
        self.device = QComboBox()
        self.device.setToolTip("Elige el dispositivo que usará la inferencia local.")
        self.device.addItem("Automático (CUDA si está disponible)", "auto")
        self.device.addItem("Solo CPU", "cpu")
        form.addRow("Dispositivo", self.device)
        self.pixai_precision = QComboBox(accessibleName="Precisión de PixAI")
        self.pixai_precision.addItem("FP32 — Precisión de referencia", "fp32")
        self.pixai_precision.addItem("FP16 mixto — Rápido (experimental)", "fp16")
        form.addRow("Precisión de PixAI", self.pixai_precision)
        layout.addLayout(form)
        precision_info = QLabel(
            "FP16 mixto acelera PixAI en CUDA compatible. Puede variar las puntuaciones, el orden y las decisiones."
        )
        precision_info.setWordWrap(True)
        self.pixai_precision.setToolTip(precision_info.text())
        layout.addWidget(precision_info)
        self.managed_thresholds = managed_thresholds
        self.wd_fields = QWidget()
        wd_form = QFormLayout(self.wd_fields)
        wd_form.setContentsMargins(0, 0, 0, 0)
        self.general = self._threshold()
        self.character = self._threshold()
        wd_form.addRow("Umbral general", self.general)
        wd_form.addRow("Umbral de personajes", self.character)
        wd_form.setRowVisible(self.general, not managed_thresholds)
        wd_form.setRowVisible(self.character, not managed_thresholds)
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
        save.setToolTip("Conserva el dispositivo y los ajustes del modelo." if managed_thresholds else "Conserva el dispositivo y los umbrales elegidos.")
        save.clicked.connect(self._save)
        save_row.addWidget(save)
        save_row.addStretch()
        layout.addLayout(save_row)
        self.notice = QLabel()
        self.notice.setWordWrap(True)
        root.addWidget(self.notice)
        root.addStretch(1)
        try:
            options = load_options(paths)
        except Exception as error:
            options = AiOptions(model=PIXAI_SOURCE)
            self.notice.setText(f"No se pudo leer la configuración. {error}")
        self.saved_options = options
        self.active_source = options.model
        self.primary.currentIndexChanged.connect(self._pick_primary)
        self.device.setCurrentIndex(self.device.findData(options.device))
        self.pixai_precision.setCurrentIndex(self.pixai_precision.findData(options.pixai_precision))
        self.pixai_precision.currentIndexChanged.connect(self._save_precision)
        for category, value in options.pixai_thresholds.items():
            self.thresholds[category].setValue(value)
        self.general.setValue(options.general)
        self.character.setValue(options.character)
        self.batch.setCurrentIndex(self.batch.findData(options.batch))
        self.refresh_model_status()

    def _save_precision(self):
        precision = self.pixai_precision.currentData()
        previous = self.saved_options
        if precision == previous.pixai_precision:
            return
        options = replace(previous, pixai_precision=precision)
        try:
            save_options(self.paths, options)
        except (OSError, ValueError) as error:
            with QSignalBlocker(self.pixai_precision):
                self.pixai_precision.setCurrentIndex(self.pixai_precision.findData(previous.pixai_precision))
            self.notice.setText(f"No se pudo guardar la precisión de PixAI. {error}")
            return
        self.saved_options = options
        self.notice.setText(f"El próximo análisis solicitará {PIXAI_PRECISIONS[precision]} para PixAI.")
        self.changed.emit()

    def select_model(self, source):
        options = replace(self.saved_options, model=source)
        save_options(self.paths, options)
        self.saved_options = options
        self.active_source = source
        self.refresh_model_status()
        self.changed.emit()

    def _pick_primary(self):
        source = self.primary.currentData()
        if source == self.active_source:
            return
        if not self.can_test():
            self.notice.setText("Espera a que termine la operación activa.")
            self.refresh_model_status()
            return
        try:
            self.select_model(source)
        except (OSError, ValueError) as error:
            self.notice.setText(str(error))
            self.refresh_model_status()

    @staticmethod
    def _threshold():
        widget = QDoubleSpinBox()
        widget.setRange(0.01, 0.99)
        widget.setDecimals(2)
        widget.setSingleStep(0.05)
        return widget

    def refresh_model_status(self):
        source = self.active_source
        entries = []
        bundles = {}
        errors = {}
        for key, title in MODEL_NAMES.items():
            try:
                bundles[key] = model_bundle(self.paths, key)
                state = "Instalado" if bundles[key] else "Pendiente de importar"
                if bundles[key] is not None and (missing := missing_model_dependencies(key)):
                    state += " · Faltan dependencias: " + ", ".join(missing)
            except Exception as error:
                bundles[key] = None
                errors[key] = state = str(error)
            active = " · seleccionado para etiquetar" if key == self.active_source else ""
            observed = self.observations.get(key)
            entries.append(f"{title} · {state}{active}" + (f" · {observed}" if observed else ""))
        if not self.art_enabled:
            entries.insert(0, "Análisis de arte desactivado en Perfil.")
        self.model_status.setText("\n".join(entries))
        self.bundles, self.bundle_errors = bundles, errors
        self.bundle = bundles[source]
        with QSignalBlocker(self.primary):
            self.primary.setCurrentIndex(self.primary.findData(source))
        self.alternate.setText(MODEL_NAMES[AI_SOURCE if source == PIXAI_SOURCE else PIXAI_SOURCE])
        pixai = source == PIXAI_SOURCE
        self.wd_fields.setVisible(not pixai)
        self.pixai_fields.setVisible(pixai and not self.managed_thresholds)
        self.hint.setText(
            "PixAI procesa una imagen por vez en FP32. Importa model.safetensors o verifica el archivo local."
            if pixai else "Importa la carpeta con model.onnx y selected_tags.csv de WD."
        )
        busy = self.importing or self.testing
        self.primary.setEnabled(not busy)
        for key, action in self.import_actions.items():
            action.setEnabled(not busy and bundles[key] is None)
        self.import_button.setEnabled(any(action.isEnabled() for action in self.import_actions.values()))
        self.test_button.setEnabled(self.art_enabled and not busy and self.bundle is not None)
        self.model_status_changed.emit()

    def record_observation(self, source, message):
        if self.observations.get(source) != message:
            self.observations[source] = message
            self.refresh_model_status()

    def _pick_model(self, source):
        if self.importing or self.testing:
            return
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
        self.refresh_model_status()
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
        self.refresh_model_status()
        self.changed.emit()
        self.idle.emit()

    def _options(self):
        if self.managed_thresholds:
            return replace(load_options(self.paths), device=self.device.currentData(), batch=self.batch.currentData(),
                           model=self.active_source, pixai_precision=self.pixai_precision.currentData())
        return AiOptions(
            device=self.device.currentData(), general=self.general.value(), character=self.character.value(),
            batch=self.batch.currentData(), model=self.active_source, pixai_precision=self.pixai_precision.currentData(),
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
        self.refresh_model_status()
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
                if precision := getattr(model, "last_precision", None):
                    detail += f" · {PIXAI_PRECISIONS[precision]}"
                if notice := getattr(model, "precision_notice", ""):
                    detail += f" · {notice}"
                if elapsed := getattr(model, "last_elapsed_ms", None):
                    detail += f" · {elapsed / 1000:.2f} s".replace(".", ",")
                return detail
            finally:
                model.close()

    def _finish_test(self, source, message):
        self.testing = False
        self.observations[source] = message
        self.refresh_model_status()
        self.notice.setText(message)
        self.idle.emit()

    def notify_completion(self):
        if not self.paths.load_completion_sound():
            return
        try:
            winsound.PlaySound(
                "SystemNotification",
                winsound.SND_ALIAS | winsound.SND_ASYNC | winsound.SND_NODEFAULT | winsound.SND_SYSTEM,
            )
        except RuntimeError:
            pass  # Windows may have no sound configured for this event.

    def _save(self):
        try:
            options = self._options()
            save_options(self.paths, options)
            self.saved_options = options
            self.refresh_model_status()
            self.changed.emit()
            self.notice.setText("Ajustes guardados para el siguiente etiquetado.")
        except (ValueError, OSError) as error:
            self.notice.setText(f"No se pudieron guardar los ajustes. {error}")


class TagsPane(QWidget):
    changed = Signal()
    idle = Signal()

    def __init__(self, paths, settings, *, banners=None):
        super().__init__()
        self.banners = banners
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
        self.technical_tab = self._job_tab()
        self.start.hide()
        layout.addWidget(self.technical_tab)
        self.settings.changed.connect(self._model_changed)
        self._load_latest()
        self._buttons()

    def open_catalog(self, parent):
        dialog = QDialog(parent)
        dialog.setWindowTitle("Nombres y alias del catálogo")
        dialog.resize(630, 440)
        QVBoxLayout(dialog).addWidget(self._catalog_tab())
        self._catalog_refresh()
        dialog.exec()
        dialog.deleteLater()

    def sync_model_controls(self):
        self._buttons()

    def _job_tab(self):
        widget = QWidget()
        layout = QVBoxLayout(widget)
        action = QHBoxLayout()
        self.start = QPushButton("Etiquetar arte digital")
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
        self.status.setWordWrap(True)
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

    def reanalyze_organization(self, run_id):
        return self._launch(False, organization_run=run_id)

    def _launch(self, resume, *, ratings_only=False, selection=None, organization_run=None):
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
        self.reanalysis = selection is not None or organization_run is not None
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
        if self.banners is not None:
            self.banners.resolve("tags")
            self.banners.process("tags", "Etiquetado", message, cancel=self._cancel)
        worker = AiWorker(self.paths, resume, self, ratings_only=ratings_only, selection=selection,
                          organization_run=organization_run)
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
            if progress.status != "empty":
                self.latest = progress
            elif progress.id:
                self.latest = None
        if self.worker is not None:
            if progress.status == "running":
                self._start_elapsed_time()
            else:
                self._stop_elapsed_time()
        device = f" · {progress.device}" if progress.device else ""
        if progress.precision in PIXAI_PRECISIONS:
            device += f" · {PIXAI_PRECISIONS[progress.precision]}"
        if not self.cancelling or progress.status in ("cancelled", "complete", "interrupted", "empty"):
            if self.reanalysis:
                activity = "Reanálisis con PixAI · "
            else:
                activity = "Clasificación de contenido · " if self.ratings_only else ""
            message = activity + STATES[progress.status] + device
            if progress.status in ("running", "empty") and not self.ratings_only:
                model = MODEL_NAMES[PIXAI_SOURCE if self.reanalysis else self.loaded_source]
                message = (f"{message} · {progress.total} elegibles para {model}"
                           if progress.status == "running" else f"{message} con {model}")
            if progress.pending_types:
                message += f" · {progress.pending_types} disponibles para clasificar con SigLIP 2"
            self.status.setText(message)
        self.bar.setMaximum(max(1, progress.total))
        value = self.bar.maximum() if progress.status == "complete" else progress.processed
        self.bar.setValue(min(value, self.bar.maximum()))
        self._show_progress_text()
        if self.banners is not None and self.worker is not None:
            if progress.status in ("running", "paused"):
                self.banners.process("tags", "Etiquetado", MODEL_NAMES[PIXAI_SOURCE if self.reanalysis else self.loaded_source],
                                     status="cancelling" if self.cancelling else progress.status,
                                     count=progress.processed, total=progress.total,
                                     pause=self._resume if progress.status == "paused" else self._pause, cancel=self._cancel)
            else:
                self.banners.finish("tags")
                if progress.errors:
                    self.banners.problem("tags", "Etiquetado con errores",
                                         f"{progress.errors} imágenes requieren revisión.", details=self.log.toPlainText)

    def _problem(self, message):
        self._stop_elapsed_time()
        self._show_progress_text()
        self.status.setText(message)
        self.log.appendPlainText(message)
        if self.banners is not None:
            self.banners.finish("tags")
            self.banners.problem("tags", "Etiquetado interrumpido",
                                 "Consulta el motivo en los detalles.", details=message)

    def _finished(self):
        worker, self.worker = self.worker, None
        if self.banners is not None:
            self.banners.finish("tags")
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
