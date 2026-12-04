from contextlib import closing
from datetime import datetime
from sqlite3 import Error as SqlError

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QDialog, QFrame, QGroupBox, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar,
    QPushButton, QScrollArea, QSizePolicy, QTabWidget, QTableWidget, QTableWidgetItem, QTextEdit, QVBoxLayout,
    QWidget,
)

from . import locations as storage, organization as org
from .ai_ui import AiSettingsPane, TagsPane
from .analysis_ui import AnalysisPane
from .browser import LibraryPane
from .catalog_admin_ui import CatalogDataPane
from .branding import APP_NAME, application_icon
from .config import AppPaths
from .database import Catalog, RESUMABLE, connect
from .face_assignment import Assignment, apply_assignment, preview_assignment
from .face_assignment_ui import AssociationDialog
from .face_ui import FacePane
from .file_ui import FileActions
from .files import path_key
from .image_types import DIGITAL_ART, REAL_LIFE
from .locations_ui import LocationsPane
from .models import CollectionStats, ScanProgress
from .navigation_icons import navigation_icon
from .operation_banners import OperationBanners, show_details
from .threshold_ui import ThresholdPane
from .model_admin_ui import ModelAdminPane
from .organization_ui import OrganizationPane
from .profiles import ART, Preferences
from .profiles_ui import ProfilePane
from .selection_tags_ui import SelectionTagActions
from .style import apply_theme
from .tag_store import AI_SOURCE
from .type_ui import TypePane
from .worker import ScanWorker, StatsWorker


STATUS = {
    "running": "Escaneando",
    "paused": "Pausado",
    "complete": "Escaneo completo",
    "cancelled": "Escaneo cancelado · reanudable",
    "interrupted": "Escaneo interrumpido · reanudable",
    "incomplete": "Escaneo incompleto · revisa el registro y reanuda",
    "abandoned": "Escaneo anterior archivado",
}


def number(value: int) -> str:
    return f"{value:,}".replace(",", ".")


def size_label(value: int) -> str:
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.1f} {unit}".replace(".", ",") if unit != "B" else f"{value} B"
        size /= 1024


class Metric(QFrame):
    def __init__(self, title: str, hint: str = ""):
        super().__init__()
        self.setObjectName("metric")
        self.setToolTip(hint)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(13, 8, 13, 8)
        layout.setSpacing(2)
        label = QLabel(title)
        label.setProperty("muted", True)
        self.value = QLabel("—")
        self.value.setObjectName("metricValue")
        layout.addWidget(label)
        layout.addWidget(self.value)

    def update_value(self, value: int | str) -> None:
        self.value.setText(number(value) if isinstance(value, int) else value)


class MainWindow(QMainWindow):
    def __init__(
        self, paths: AppPaths, latest: ScanProgress | None, *, initial_errors: tuple[str, ...] = (),
        preferences: Preferences | None = None,
    ):
        super().__init__()
        self.paths = paths
        self.preferences = preferences or paths.load_preferences() or Preferences()
        apply_theme(QApplication.instance(), self.preferences.effective_theme)
        self.latest = latest
        self.scan_worker: ScanWorker | None = None
        self.stats_worker: StatsWorker | None = None
        self._paused = False
        self._cancelling = False
        self._closing = False
        self._stats_pending = False
        self._maintenance_active = False
        with closing(connect(paths.database)) as conn:
            storage.migrate(conn, paths)
            locations = storage.configured(conn)
            has_images = bool(conn.execute("SELECT 1 FROM images LIMIT 1").fetchone())

        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(application_icon())
        self.resize(1100, 760)
        self.setMinimumSize(755, 640)
        workspace = QWidget()
        workspace.setObjectName("workspace")
        layout = QVBoxLayout(workspace)
        layout.setContentsMargins(12, 8, 12, 11)
        layout.setSpacing(0)

        self.tabs = QTabWidget()
        self.banners = OperationBanners(self)
        self.library = LibraryPane(paths, open_locations=self._open_locations, profile=self.preferences.profile)
        self.library.can_classify = lambda: self._can_edit_locations() and not self.locations.editing
        self.library.image_types_changed.connect(self._image_types_changed)
        self.ai_settings = AiSettingsPane(paths, art_enabled=self.preferences.can_run(ART), managed_thresholds=True)
        self.tags = TagsPane(paths, self.ai_settings, banners=self.banners)
        self.type_classification = TypePane(
            paths, self._can_classify_types, self._maintenance_selection, self.ai_settings.notify_completion,
            banners=self.banners,
        )
        self.type_classification.changed.connect(self._image_types_changed)
        self.type_classification.idle.connect(self._close_when_idle)
        self.faces = FacePane(paths, self._can_classify_types)
        self.faces.idle.connect(self._close_when_idle)
        self.faces.changed.connect(self._refresh_people)
        self.faces.person_requested.connect(self._show_person_photos)
        self.analysis = AnalysisPane(
            paths, self.ai_settings, self._can_classify_types, self._maintenance_selection,
            lambda: self.preferences.art_enabled, lambda: self.type_classification.device.currentData(), self.faces, self.banners,
        )
        self.analysis.add_label_tools(self.tags)
        self.analysis.changed.connect(self._analysis_finished)
        self.analysis.idle.connect(self._close_when_idle)
        self.profile_settings = ProfilePane(
            paths, self.preferences, self._can_change_analysis,
        )
        self.profile_settings.changed.connect(self._preferences_changed)
        self.library.profile_requested.connect(self._request_profile)
        self.file_actions = FileActions(
            self, paths, lambda: tuple(row.path for row in self.locations.sources),
            lambda: not (self._closing or self._maintenance_active or self.scan_worker or self._analysis_busy()
                         or self.ai_settings.testing or self.locations.editing or self.organization.writing),
        )
        self.library.attach_file_actions(self.file_actions)
        self.organization = OrganizationPane(
            paths, self.library.cache, self.library.sizes, self.file_actions, self._can_organize, self.library._build_context_menu,
            profile=self.preferences.profile,
        )
        self.organization.profile_requested.connect(self._request_profile)
        self.organization.group_review_requested.connect(self.faces.review)
        self.organization.group_assignment_requested.connect(self._assign_group)
        self.organization.established_assignment_requested.connect(self._assign_established_person)
        self.organization.person_assignment_requested.connect(self._assign_person)
        self.organization.person_review_requested.connect(self._review_person)
        self.library.person_review_requested.connect(self._review_person)
        self.library.person_assignment_requested.connect(self._assign_library_person)
        self.library.review_images_requested.connect(self._review_images)
        for pane in (self.library, self.organization):
            pane.viewer.mark_face_requested.connect(self.faces.mark_entry)
        self.organization.quick_type_requested.connect(self.library.quick_type)
        self.organization.bulk_type_requested.connect(self.library.classify_types)
        self.organization.undo_type_requested.connect(self.library.undo_quick_type)
        self.scan_panel = self._scan_panel()
        self.locations = LocationsPane(paths, locations, self._can_edit_locations, scan_panel=self.scan_panel)
        self.locations.changed.connect(self._locations_changed)
        self.selection_tags = SelectionTagActions(
            self, paths.database, self._can_classify_types, self._set_maintenance, self._refresh_labels,
            self._launch_label_analysis,
        )
        self.selection_tags.bind(self.library.label_tools, lambda: tuple(self.library.grid.selected.values()))
        self.selection_tags.bind(self.organization.label_tools, self.organization.selected_entries,
                                 selected_ids=self.organization.grid.selected.keys)
        self.organization.analysis_requested.connect(self._analyze_organization_labels)
        self.organization.pixai_reevaluation_requested.connect(self._reanalyze_organization)
        for pane in (self.library, self.organization):
            pane.availability_changed.connect(self._availability_changed)
            shortcut = QShortcut(QKeySequence(Qt.Key.Key_Delete), pane)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.setAutoRepeat(False)
            shortcut.activated.connect(lambda scope=pane: self._recycle_shortcut(scope))
        self.locations.idle.connect(self._close_when_idle)
        self.locations.scan_destination.connect(self._scan_destination)
        self.tabs.currentChanged.connect(self.locations.sync_controls)
        self.organization.labels_changed.connect(self.library.modified)
        self.organization.viewer.search_tag.connect(self._search_from_viewer)
        self.organization.idle.connect(self._close_when_idle)
        self.file_actions.changed.connect(self._files_changed)
        self.file_actions.recycled.connect(lambda ids: self._files_changed(ids, recycled=True))
        self.file_actions.idle.connect(self._close_when_idle)
        self.tags.can_start = lambda: not (
            self._maintenance_active or self.type_classification.busy() or self.analysis.worker or self.file_actions.active
            or self.faces.busy() or self.ai_settings.testing or self.locations.editing or self.organization.writing
            or (getattr(self, "model_admin", None) and self.model_admin.busy)
        )
        self.ai_settings.can_test = lambda: not (
            self._closing or self._maintenance_active or self._analysis_busy() or self.file_actions.active
        )
        self.tags.changed.connect(self._refresh_labels)
        self.tags.idle.connect(self._close_when_idle)
        self.ai_settings.idle.connect(self._close_when_idle)
        self.tabs.addTab(self.library, "Biblioteca")
        self.tabs.addTab(self.organization, "Organizar")
        self.tabs.addTab(self.locations, "Ubicaciones")
        self.tabs.addTab(self.analysis, "Análisis")
        self.tabs.addTab(self._stats_tab(), "Estadísticas")
        self.settings_tabs = QTabWidget()
        self.settings_tabs.addTab(self.profile_settings, "Perfil")
        self.thresholds = ThresholdPane(paths, self._can_change_analysis)
        self.settings_tabs.addTab(self.thresholds, "Umbrales")
        self.thresholds.changed.connect(self._show_threshold_profile)
        self._show_threshold_profile(self.thresholds.active_name)
        self.organization.thresholds_requested.connect(self._open_threshold_profiles)
        self.model_admin = ModelAdminPane(paths, self._can_change_analysis)
        self.model_admin.changed.connect(self._profile_tools)
        self.model_admin.idle.connect(self._close_when_idle)
        self.ai_settings.changed.connect(self.model_admin.refresh)
        self.local_models = self._local_model_settings()
        self.settings_tabs.addTab(self.local_models, "Modelos de IA")
        self.catalog_data = CatalogDataPane(
            paths, self._can_maintain, self._maintenance_selection, self._reanalyze_selection,
            lambda: self.tags.open_catalog(self),
        )
        self._profile_tools()
        self.catalog_data.operating.connect(self._set_maintenance)
        self.catalog_data.cleaned.connect(self._catalog_cleaned)
        self.catalog_data.replaced.connect(self.close)
        self.settings_tabs.addTab(self.catalog_data, "Datos de la biblioteca")
        self.tabs.addTab(self.settings_tabs, "Configuración")
        for index in range(self.tabs.count()):
            self.tabs.setTabIcon(index, navigation_icon(index))
        layout.addWidget(self.tabs, 1)
        layout.addWidget(self.banners)
        self.setCentralWidget(workspace)

        self._locations_changed()
        if not has_images and not any(row.role in ("source", "destination") for row in locations):
            self._open_locations()
        if self.latest is not None:
            self._show_progress(self.latest)
            if self.latest.status in RESUMABLE:
                self._log("Se puede reanudar la sesión guardada con sus carpetas originales.")
        for error in initial_errors:
            self._log(error)
        self._sync_buttons()
        self.refresh_stats()
        self.file_actions.restore_journal()

    def _local_model_settings(self):
        scroll = QScrollArea(widgetResizable=True)
        scroll.setAccessibleName("Modelos de IA")
        content = QWidget()
        layout = QVBoxLayout(content)

        def section(title, pane, description=None):
            group = QGroupBox(title)
            inner = QVBoxLayout(group)
            if description:
                inner.addWidget(QLabel(description, wordWrap=True))
            inner.addWidget(pane)
            layout.addWidget(group)
            return group

        section("Administración de modelos", self.model_admin)
        self.siglip_model_section = section(
            "Tipo visual y Vida real · SigLIP 2", self.type_classification,
            "SigLIP 2 identifica el tipo visual de las imágenes y permite distinguir Arte digital, "
            "Vida real y contenido pendiente. Se utiliza en todos los perfiles.",
        )
        self.art_model_section = section("Arte digital · PixAI y WD SwinV2", self.ai_settings)
        self.face_model_section = section("Rostros · YuNet y SFace", self.faces)
        layout.addStretch()
        scroll.setWidget(content)
        return scroll

    def _show_threshold_profile(self, name):
        self.analysis.threshold_profile.setText(f"Perfil de umbrales · {name}")
        self.analysis.threshold_profile.show()

    def _open_threshold_profiles(self):
        self.tabs.setCurrentWidget(self.settings_tabs)
        self.settings_tabs.setCurrentWidget(self.thresholds)

    def _can_change_analysis(self):
        return not (self._analysis_busy() or self.ai_settings.testing or self.ai_settings.importing)

    def _request_profile(self, profile):
        selector = self.profile_settings.profile
        selector.setCurrentIndex(selector.findData(profile))
        if profile != self.preferences.profile:
            self.library.set_profile(self.preferences.profile)
            self.organization.set_profile(self.preferences.profile)
            self.statusBar().showMessage(self.profile_settings.notice.text(), 6000)

    def _preferences_changed(self, preferences):
        if preferences.effective_theme != self.preferences.effective_theme:
            apply_theme(QApplication.instance(), preferences.effective_theme)
        self.preferences = preferences
        self.library.set_profile(preferences.profile)
        self.organization.set_profile(preferences.profile)
        self._profile_tools()

    def _profile_tools(self):
        profile = self.preferences.profile
        self.ai_settings.art_enabled = self.preferences.can_run(ART)
        self.catalog_data.set_art_enabled(self.ai_settings.art_enabled, art_visible=profile != "real")
        self.art_model_section.setVisible(profile != "real")
        self.face_model_section.setVisible(profile != "art")
        self.ai_settings.refresh_model_status()
        self.faces.refresh_models()
        self.tags.sync_model_controls()
        self.analysis.refresh_models()

    def _analysis_busy(self):
        admin = getattr(self, "model_admin", None)
        return bool(self.analysis.worker or self.tags.worker or self.type_classification.busy() or self.faces.busy()
                    or (admin and admin.busy))

    def _can_classify_types(self):
        return not (self._closing or self._maintenance_active or self.scan_worker or self._analysis_busy()
                    or self.file_actions.active or self.ai_settings.importing or self.ai_settings.testing
                    or self.locations.editing or self.organization.writing)

    def _image_types_changed(self):
        self.library.image_types_updated()
        self.organization.people_strip.refresh()
        self.organization.refresh()
        self._refresh_open_editors()

    def _analysis_finished(self):
        self.library.people_strip.refresh()
        self._image_types_changed()
        self._availability_changed(False)
        try:
            with closing(connect(self.paths.database)) as conn:
                latest = Catalog(conn).latest()
        except (OSError, SqlError):
            return
        if latest is not None:
            if self.latest is None or (latest.id, latest.metrics) != (self.latest.id, self.latest.metrics):
                self._log("Escaneo desde Análisis")
                self._log(self._scan_metrics_text(latest))
            self._show_progress(latest)
            self._sync_buttons()

    def _can_maintain(self):
        return not self._closing and not self._busy()

    def _set_maintenance(self, active):
        self._maintenance_active = active
        self.tabs.setEnabled(not active)

    def _maintenance_selection(self, role):
        selected = self.library.selected_ids if role == "destination" else self.organization.grid.selected
        return tuple(sorted(selected))

    def _reanalyze_selection(self, selection):
        if self.tags.reanalyze(selection):
            self.analysis.specialist_toggle.setChecked(True)
            self.tabs.setCurrentWidget(self.analysis)
            return True
        return False

    def _reanalyze_organization(self, run_id):
        if self.tags.reanalyze_organization(run_id):
            self.analysis.specialist_toggle.setChecked(True)
            self.tabs.setCurrentWidget(self.analysis)
        else:
            self.statusBar().showMessage("PixAI quedó pendiente. Puedes iniciarlo desde Herramientas de Organizar.", 9000)

    def _analyze_organization_labels(self, ids, filters):
        self.selection_tags.analyze(
            ids, force=False, pick=None if ids else lambda conn: org.filtered_ids(conn, **filters),
        )

    def _launch_label_analysis(self, entries, *, force):
        if self.analysis.launch_selection(entries, force=force):
            self.tabs.setCurrentWidget(self.analysis)

    def _assign_group(self, group_id, image_ids):
        self._assign_faces(Assignment(group_id=group_id), image_ids)

    def _assign_person(self, person_id, image_ids):
        self._assign_faces(Assignment(person_id=person_id), image_ids, offer_move=True)

    def _assign_established_person(self, person_id, image_ids):
        self._assign_faces(Assignment(person_id=person_id), image_ids)

    def _review_person(self, person_id):
        self.faces.review(person_id=person_id)

    def _review_images(self, image_ids):
        self.faces.review(image_ids=image_ids)

    def _assign_library_person(self, person_id, image_ids):
        self._assign_faces(Assignment(person_id=person_id), image_ids, role="destination")

    def _assign_faces(self, assignment, image_ids, *, role="source", offer_move=False):
        if not self._can_classify_types():
            self.statusBar().showMessage("Espera a que termine la operación activa.", 6000)
            return
        dialog = None
        try:
            with closing(connect(self.paths.database)) as conn:
                title, person, images = preview_assignment(conn, assignment, image_ids, role=role)
            dialog = AssociationDialog(self.paths.database, title, images, self)
            if dialog.exec() != QDialog.DialogCode.Accepted or not self._can_classify_types():
                return
            with closing(connect(self.paths.database)) as conn:
                changed = apply_assignment(conn, assignment, dialog.selected, expected_person=person,
                                           role=role, confirm_conflicts=True)
                destination = storage.destination_location(conn, REAL_LIFE) if offer_move else None
                picked = tuple(choice.image_id for choice in dialog.selected)
                available = storage.visible_selection(conn, picked, "source", image_types=(REAL_LIFE,)) if destination else ()
        except (OSError, SqlError, ValueError) as error:
            QMessageBox.warning(self, "Asociar rostros", str(error))
            return
        finally:
            if dialog is not None:
                dialog.deleteLater()
        self._refresh_people()
        self.statusBar().showMessage(f"Asociaciones actualizadas · {changed}. Puedes deshacerlas en Revisar rostros.", 7000)
        if destination is not None and destination.status == "available" and available:
            if QMessageBox.question(
                self, "Destino Vida real", f"¿Preparar una vista previa para mover {len(available)} fotos de Vida real?\n"
                f"{destination.path}", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            ) == QMessageBox.StandardButton.Yes:
                self.file_actions.propose_real_move(tuple(identifier for identifier in picked if identifier in available))

    def _refresh_people(self):
        self.library.people_strip.refresh()
        self.library._render_search()
        self.organization.people_filter.show_filter(self.organization.person_id)
        self._image_types_changed()

    def _show_person_photos(self, person_id):
        self.library.show_person_photos(person_id)
        self.organization.filter_person(person_id)
        self.tabs.setCurrentWidget(self.library)

    def _refresh_labels(self):
        self.library.modified()
        self.organization.refresh()
        self._refresh_open_editors()

    def _refresh_open_editors(self):
        for pane in (self.library, self.organization):
            pane.viewer.editor.invalidate()

    def _catalog_cleaned(self, mode):
        if mode != "wd" or self.ai_settings.active_source == AI_SOURCE:
            self.tags._model_changed()
        self._refresh_labels()

    def _can_edit_locations(self):
        return not (self._closing or self._maintenance_active or self.scan_worker or self._analysis_busy()
                    or self.file_actions.active or self.organization.writing)

    def _can_organize(self):
        return self.organization.anime_enabled and self._can_edit_locations() and not self.locations.editing

    def _open_locations(self):
        self.tabs.setCurrentWidget(self.locations)

    def _open_art_destination(self):
        self._open_locations()
        self.locations.focus_destination(DIGITAL_ART)

    def _locations_changed(self):
        art = self.locations.destination_for(DIGITAL_ART)
        if art and art.status != "available" and not art.create_on_move:
            self.banners.problem(
                "art-destination", "Destino de Arte digital no disponible",
                "La carpeta configurada no se encuentra o no se puede abrir. El traslado a ese destino está detenido.",
                details=art.detail or "Comprueba la carpeta de destino configurada.",
                solution=("Abrir Ubicaciones", self._open_art_destination),
            )
        else:
            self.banners.resolve("art-destination")
        available = sum(row.status == "available" for row in self.locations.sources)
        total = len(self.locations.sources)
        self.scan_locations.setText(f"Orígenes disponibles · {available} de {total}")
        old = sum(row.role == "pending" for row in self.locations.rows)
        notice = "Clasifica las rutas anteriores en Ubicaciones para incorporarlas a las vistas activas."
        if old and not self.statusBar().currentMessage():
            self.statusBar().showMessage(notice)
        elif not old and self.statusBar().currentMessage() == notice:
            self.statusBar().clearMessage()
        self.library.locations_changed(bool(self.locations.destinations))
        self.organization.location_changed()
        self._sync_buttons()

    def _availability_changed(self, notify):
        if not self._closing:
            self.locations.refresh(force=True, notify=notify)
            self.refresh_stats()

    def _ready_scan_roots(self):
        roots = [row.path for row in self.locations.sources if row.status == "available"]
        if self.scan_ordered.isChecked():
            roots.extend(row.path for row in self.locations.destinations if row.status == "available")
        return roots

    def _scan_destination(self, path):
        self._open_locations()
        self.locations.scroll.ensureWidgetVisible(self.scan_panel)
        if self._confirm_new_scan():
            self._launch(None, roots=[path])

    def _recycle_shortcut(self, pane):
        if self.tabs.currentWidget() is not pane:
            return
        focus = QApplication.focusWidget()
        if focus is None or isinstance(focus, (QLineEdit, QPlainTextEdit, QTextEdit)):
            return
        viewer = pane.viewer
        if pane.stack.currentWidget() is viewer:
            if viewer.entry is None or focus in (viewer.path, viewer.editor) or viewer.editor.isAncestorOf(focus):
                return
            ids = (viewer.entry.id,)
        elif pane.grid.isEnabled():
            ids = tuple(pane.grid.selected)
        else:
            return
        if ids:
            self.file_actions.recycle(ids, confirm=False)

    def _files_changed(self, ids, *, recycled=False):
        if ids and not self._closing:
            self.library.files_changed(ids, recycled=recycled)
            self.organization.files_changed(ids, recycled=recycled)
            self.locations.refresh(force=True, notify=False)
            self.refresh_stats()

    def _scan_panel(self) -> QGroupBox:
        panel = QGroupBox("Indexación")
        layout = QVBoxLayout(panel)

        self.scan_locations = QLabel()
        self.scan_locations.setWordWrap(True)
        layout.addWidget(self.scan_locations)
        self.scan_ordered = QCheckBox("Incluir las carpetas de destino")
        self.scan_ordered.setToolTip("Incluye las imágenes ya ordenadas en el próximo escaneo.")
        self.scan_ordered.toggled.connect(self._sync_buttons)
        layout.addWidget(self.scan_ordered)
        counts = QHBoxLayout()
        self.scan_metrics = (
            Metric("Encontradas"), Metric("Indexadas", "Archivos con una huella SHA-256."),
            Metric("Duplicadas", "Copias adicionales entre las imágenes de este escaneo."),
            Metric("Errores"),
        )
        for metric in self.scan_metrics:
            counts.addWidget(metric, 1)
        layout.addLayout(counts)

        actions = QHBoxLayout()
        self.start_button = QPushButton("Iniciar escaneo")
        self.start_button.setToolTip("Indexa las carpetas disponibles seleccionadas para el escaneo.")
        self.start_button.setObjectName("primary")
        self.start_button.clicked.connect(self._start_scan)
        self.pause_button = QPushButton("Pausar")
        self.pause_button.setToolTip("Pausa la indexación y conserva el avance.")
        self.pause_button.clicked.connect(self._pause)
        self.resume_button = QPushButton("Reanudar")
        self.resume_button.setToolTip("Continúa la sesión pausada o guardada.")
        self.resume_button.clicked.connect(self._resume)
        self.cancel_button = QPushButton("Cancelar")
        self.cancel_button.setToolTip("Detiene la indexación y guarda el avance para más adelante.")
        self.cancel_button.clicked.connect(self._cancel)
        for button in (self.start_button, self.pause_button, self.resume_button, self.cancel_button):
            actions.addWidget(button)
        actions.addStretch(1)
        layout.addLayout(actions)

        self.status_text = QLabel("Selecciona las carpetas que quieras indexar.")
        self.status_text.setObjectName("statusText")
        layout.addWidget(self.status_text)
        self.progress_bar = QProgressBar()
        self.progress_bar.setAccessibleName("Progreso por carpetas descubiertas")
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("Sin escaneo")
        self.progress_bar.setMinimumHeight(18)
        layout.addWidget(self.progress_bar)

        self.directory_text = QLabel()
        self.directory_text.setTextFormat(Qt.TextFormat.PlainText)
        self.directory_text.setProperty("muted", True)
        self.directory_text.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.directory_text.hide()
        layout.addWidget(self.directory_text)

        log_header = QHBoxLayout()
        self.scan_log_toggle = QPushButton("Registro del escaneo", checkable=True)
        self.scan_log_toggle.setToolTip("Expande o contrae el registro local del escaneo.")
        log_header.addWidget(self.scan_log_toggle)
        self.scan_report = QPushButton("Resumen técnico…", clicked=self._show_scan_report)
        self.scan_report.setEnabled(False)
        log_header.addWidget(self.scan_report)
        log_header.addStretch()
        layout.addLayout(log_header)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(400)
        self.log.setPlaceholderText("Los eventos y errores aparecerán aquí.")
        self.log.setAccessibleName("Registro del escaneo")
        self.log.setMinimumHeight(76)
        self.log.setMaximumHeight(140)
        layout.addWidget(self.log)
        self.log.hide()
        self.scan_log_toggle.toggled.connect(self.log.setVisible)
        return panel

    def _open_scan_log(self):
        self._open_locations()
        self.scan_log_toggle.setChecked(True)
        self.locations.scroll.ensureWidgetVisible(self.log)

    def _show_scan_report(self):
        if self.latest is None:
            return
        result = self.latest
        generated, seconds = self.library.cache.performance()
        text = (f"{self._scan_metrics_text(result)}\n"
                f"Miniaturas del visor y cuadrículas en esta sesión {generated} · {seconds:.2f} s de trabajo\n"
                "La indexación por sí sola no genera miniaturas ni ejecuta inferencias.")
        show_details(self, "Resumen técnico del escaneo", text)

    @staticmethod
    def _scan_metrics_text(result):
        return (f"Descubiertos {result.found} · Indexados {result.indexed} · Errores {result.errors}\n"
                f"{result.metrics.summary()}")

    def _stats_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(15, 14, 15, 14)
        layout.setSpacing(12)
        heading = QHBoxLayout()
        title = QLabel("Resumen de la colección")
        title.setObjectName("sectionTitle")
        heading.addWidget(title)
        heading.addStretch()
        self.stats_button = QPushButton("Actualizar")
        self.stats_button.setToolTip("Vuelve a calcular los contadores y formatos del catálogo.")
        self.stats_button.clicked.connect(self.refresh_stats)
        heading.addWidget(self.stats_button)
        layout.addLayout(heading)

        self.stats_metrics = (
            Metric("Imágenes indexadas"), Metric("Sin índice", "No se pudo obtener una huella."),
            Metric("Desaparecidas"), Metric("Copias duplicadas"), Metric("Grupos duplicados"),
            Metric("Tamaño registrado"), Metric("Tamaño de las copias"),
        )
        for group in (self.stats_metrics[:3], self.stats_metrics[3:]):
            cards = QHBoxLayout()
            for metric in group:
                cards.addWidget(metric, 1)
            layout.addLayout(cards)

        self.formats = QTableWidget(0, 2)
        self.formats.setHorizontalHeaderLabels(["Formato", "Imágenes"])
        self.formats.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.formats.setAlternatingRowColors(True)
        self.formats.verticalHeader().setVisible(False)
        self.formats.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.formats.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.formats, 1)
        self.stats_note = QLabel()
        self.stats_note.setProperty("muted", True)
        self.stats_note.setWordWrap(True)
        layout.addWidget(self.stats_note)
        return tab

    def _log(self, message: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        self.log.appendPlainText(f"{stamp}  {message}")

    def _search_from_viewer(self, tag):
        self.tabs.setCurrentWidget(self.library)
        if self.library.stack.currentIndex() == 1:
            self.library._back()
        self.library.add_search_tag(tag)

    def _sync_buttons(self) -> None:
        active = self.scan_worker is not None
        saved = self.latest is not None and self.latest.status in RESUMABLE
        self.locations.sync_controls()
        self.start_button.setEnabled(not active and not self._closing and bool(self._ready_scan_roots()))
        self.pause_button.setEnabled(active and not self._paused and not self._cancelling)
        self.resume_button.setEnabled(
            not self._closing and ((active and self._paused and not self._cancelling)
                                   or (not active and saved))
        )
        self.cancel_button.setEnabled(active and not self._cancelling)

    def _start_scan(self) -> None:
        if self._confirm_new_scan():
            self._launch(None)

    def _confirm_new_scan(self):
        if self.latest is not None and self.latest.status in RESUMABLE:
            answer = QMessageBox.question(
                self, "Iniciar otro escaneo",
                "Hay un escaneo reanudable. ¿Quieres iniciar uno nuevo con la selección actual?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            return answer == QMessageBox.StandardButton.Yes
        return True

    def _launch(self, resume_id: int | None, *, roots=None) -> None:
        if (self._maintenance_active or self._analysis_busy() or self.scan_worker or self.locations.editing
                or self.file_actions.active or self.organization.writing):
            self._log("Espera a que termine la operación de archivos u organización.")
            return
        roots = self._ready_scan_roots() if roots is None else roots
        if resume_id is not None:
            by_path = {path_key(row.path): row for row in self.locations.rows if row.role in ("source", "destination")}
            if any(path_key(root) not in by_path or by_path[path_key(root)].status != "available"
                   for root in self.latest.roots):
                self._log("Comprueba las carpetas de la sesión en Ubicaciones. Si cambió una ruta, inicia un escaneo nuevo.")
                return
        elif not roots:
            self._log("Configura o vuelve a conectar al menos una ubicación para escanear.")
            return
        self._paused = self._cancelling = False
        if resume_id is None:
            self.log.clear()
            self._log("Iniciando escaneo.")
        else:
            self._log("Reanudando el escaneo guardado.")
        self.status_text.setText("Preparando escaneo…")
        self.banners.resolve("scan")
        self._scan_banner("Preparando ubicaciones")
        worker = ScanWorker(self.paths, roots, resume_id, self)
        self.scan_worker = worker
        worker.progress.connect(self._show_progress)
        worker.log_entry.connect(self._scan_log_entry)
        worker.failed.connect(self._show_scan_error)
        worker.finished.connect(self._scan_finished)
        self._sync_buttons()
        worker.start()

    def _pause(self) -> None:
        if self.scan_worker is not None:
            self._paused = True
            self.scan_worker.control.pause()
            self.status_text.setText("Pausado")
            self._log("Pausa solicitada.")
            self._scan_banner("Esperando el siguiente punto seguro")
            self._sync_buttons()

    def _resume(self) -> None:
        if self.scan_worker is not None and self._paused:
            self._paused = False
            self.scan_worker.control.resume()
            self.status_text.setText("Escaneando")
            self._log("Escaneo reanudado.")
            self._scan_banner("Reanudando indexación")
            self._sync_buttons()
        elif self.latest is not None and self.latest.status in RESUMABLE:
            self._launch(self.latest.id)

    def _cancel(self) -> None:
        if self.scan_worker is not None:
            self._cancelling = True
            self.status_text.setText("Guardando avance…")
            self._scan_banner("Guardando avance")
            self.scan_worker.control.cancel()
            self._sync_buttons()

    def _scan_banner(self, stage, count=None):
        status = "cancelling" if self._cancelling else "paused" if self._paused else "running"
        self.banners.process("scan", "Escaneo", stage, status=status, count=count,
                             pause=self._resume if self._paused else self._pause, cancel=self._cancel)

    def _scan_log_entry(self, entry):
        self._log(entry)
        self.banners.problem("scan", "El escaneo encontró errores",
                             "Algunas entradas requieren revisión. El registro conserva los detalles.",
                             details=self._open_scan_log)

    def _show_progress(self, progress: ScanProgress) -> None:
        if self.scan_worker is not None:
            if self.latest is None or self.latest.id != progress.id:
                self._log(f"Carpetas raíz del escaneo: {len(progress.roots)}.")
            if progress.status != "running":
                self._log(STATUS[progress.status])
                if progress.missing:
                    self._log(f"Archivos marcados como desaparecidos: {number(progress.missing)}.")
            if progress.status in ("complete", "cancelled", "interrupted", "incomplete"):
                self._log(self._scan_metrics_text(progress))
                self.banners.finish("scan")
                if progress.status == "incomplete":
                    self.banners.problem("scan", "Escaneo incompleto",
                                         "Hay carpetas pendientes. Revisa el registro antes de reanudar.",
                                         details=self._open_scan_log)
            else:
                stage = {"discover": "Descubriendo archivos", "index": "Indexando y verificando cambios",
                         "save": "Guardando resultados"}[progress.phase]
                self._scan_banner(stage, progress.found)
        self.latest = progress
        self.scan_report.setEnabled(True)
        status = STATUS[progress.status]
        if progress.status == "running":
            if self._cancelling:
                status = "Guardando avance…"
            elif self._paused:
                status = "Pausado"
        self.status_text.setText(status)
        for metric, value in zip(self.scan_metrics, (
            progress.found, progress.indexed, progress.duplicates, progress.errors,
        )):
            metric.update_value(value)

        indeterminate = progress.status == "running" and not self.banners.motion_reduced
        self.progress_bar.setRange(0, 0 if indeterminate else 100)
        self.progress_bar.setValue(100 if progress.status == "complete" else 0)
        self.progress_bar.setFormat(
            f"Carpetas visitadas · {number(progress.visited)} / {number(progress.queued)}"
        )
        directory = str(progress.current_directory or "")
        self.directory_text.setText(directory)
        self.directory_text.setToolTip(directory)
        self.directory_text.setVisible(bool(directory))

    def _show_scan_error(self, error: str) -> None:
        self.status_text.setText("El escaneo se interrumpió")
        self._log(f"Error del escaneo · {error}")
        self.banners.finish("scan")
        self.banners.problem("scan", "Escaneo interrumpido", "El avance guardado se puede reanudar.",
                             details=self._open_scan_log)

    def _scan_finished(self) -> None:
        worker, self.scan_worker = self.scan_worker, None
        if worker is None:
            return
        worker.deleteLater()
        self.banners.finish("scan")
        self._paused = self._cancelling = False
        self._sync_buttons()
        if not self._closing:
            if worker.completed:
                self.ai_settings.notify_completion()
            self.library.modified()
            self.locations.refresh(force=True)
            self.refresh_stats()
        self._close_when_idle()

    def refresh_stats(self) -> None:
        if self.stats_worker is not None:
            self._stats_pending = True
            return
        self._stats_pending = False
        self.stats_button.setEnabled(False)
        self.stats_note.setText("Actualizando estadísticas…")
        worker = StatsWorker(self.paths.database, self)
        self.stats_worker = worker
        worker.ready.connect(self._show_stats)
        worker.failed.connect(self._show_stats_error)
        worker.finished.connect(self._stats_finished)
        worker.start()

    def _show_stats(self, stats: CollectionStats) -> None:
        values = (
            stats.available, stats.pending, stats.missing, stats.duplicates, stats.duplicate_groups,
            size_label(stats.total_bytes), size_label(stats.duplicate_bytes),
        )
        for metric, value in zip(self.stats_metrics, values):
            metric.update_value(value)
        self.formats.setRowCount(len(stats.formats))
        for row, (label, count) in enumerate(stats.formats):
            self.formats.setItem(row, 0, QTableWidgetItem(label))
            item = QTableWidgetItem(number(count))
            item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.formats.setItem(row, 1, item)
        self.stats_note.setText("")

    def _show_stats_error(self, error: str) -> None:
        self.stats_note.setText(f"No se pudieron cargar las estadísticas. {error}")
        self._log(f"Estadísticas · {error}")

    def _stats_finished(self) -> None:
        worker, self.stats_worker = self.stats_worker, None
        worker.deleteLater()
        self.stats_button.setEnabled(not self._closing)
        if self._stats_pending and not self._closing:
            self.refresh_stats()
        self._close_when_idle()

    def _busy(self) -> bool:
        return bool(
            self._maintenance_active or self.scan_worker or self.stats_worker or self._analysis_busy() or
            self.ai_settings.importing or self.ai_settings.testing or self.library.busy() or
            self.file_actions.active or self.organization.busy() or
            self.locations.busy()
        )

    def _close_when_idle(self) -> None:
        if self._closing and not self._busy():
            QTimer.singleShot(0, self, self.close)

    def closeEvent(self, event) -> None:
        if self._maintenance_active:
            event.ignore()
            return
        if not self._closing:
            self._closing = True
            self.library.stop()
            self.locations.stop()
            self.tags.stop()
            self.model_admin.stop()
            self.analysis.stop()
            self.faces.stop()
            self.type_classification.stop()
            self.file_actions.stop()
            self.organization.stop()
            self._cancel()
            self._sync_buttons()
        if self._busy():
            event.ignore()
            QTimer.singleShot(80, self, self.close)
            return
        super().closeEvent(event)
