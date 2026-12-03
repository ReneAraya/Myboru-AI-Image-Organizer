from collections import Counter
from contextlib import closing
from pathlib import Path
from sqlite3 import Error as SqlError

from PySide6.QtCore import QEvent, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
    QFormLayout, QHBoxLayout, QLabel, QLayout, QLineEdit,
    QListWidget, QListWidgetItem, QMenu, QMessageBox, QPlainTextEdit, QProgressDialog, QPushButton,
    QSizePolicy, QStackedWidget, QToolButton, QVBoxLayout, QWidget,
)

from . import locations as storage
from . import organization as org
from . import organization_reanalysis as reevaluation
from .background import TaskPool, submit
from .database import connect
from .face_review_ui import PersonFilter
from .groups_ui import FranchiseDialog
from .image_types import PROFILE_TYPES, REAL_LIFE, UNCLASSIFIED
from .indexer import ScanControl
from .profiles import PROFILES
from .library_widgets import GridFooter, ImageLabelBar, PageNavigator, TileGrid
from .file_ops import MOVEMENT_LIMIT
from .people_strip import PeopleStrip
from .viewer import Viewer


USER = Qt.ItemDataRole.UserRole
ACCEPTED = QDialog.DialogCode.Accepted
YES = QMessageBox.StandardButton.Yes


def button(text, action, layout):
    widget = QPushButton(text)
    widget.clicked.connect(action)
    layout.addWidget(widget)
    return widget


def plain_label(text=""):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    return label


class ContextLabel(QLabel):
    def setText(self, text):
        super().setText(text)
        self.setVisible(bool(text))

    def clear(self):
        self.setText("")


class OrganizationActions(QWidget):
    def __init__(self):
        super().__init__()
        self.setObjectName("organizationActions")
        self.setAccessibleName("Acciones de Organizar")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        row.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        self.controls = ()
        self.omitted = ()
        self.unavailable = set()

    def finish(self, count):
        row = self.layout()
        self.controls = tuple(row.itemAt(i).widget() for i in range(row.count()))
        self.count = count
        self.more = QToolButton(text="Más acciones")
        self.more.setToolTip("Muestra las acciones de Organizar que no caben en la barra.")
        self.more.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.overflow = QMenu(self.more)
        self.overflow.aboutToShow.connect(self._populate_overflow)
        self.more.setMenu(self.overflow)
        row.addWidget(self.more)
        row.addStretch()
        row.addWidget(count)
        self.more.hide()

    def set_available(self, controls, available):
        if available:
            self.unavailable.difference_update(controls)
        else:
            self.unavailable.update(controls)
        self.reflow()

    def event(self, event):
        result = super().event(event)
        if event.type() in (QEvent.Type.LayoutRequest, QEvent.Type.Show, QEvent.Type.Resize):
            self.reflow()
        return result

    def reflow(self):
        if not self.controls:
            return
        candidates = [button for button in self.controls if button not in self.unavailable]
        spacing = self.layout().spacing()
        available = self.width() - self.count.sizeHint().width() - spacing
        widths = [button.sizeHint().width() + spacing for button in candidates]
        total = sum(widths)
        visible = len(candidates)
        if total > available:
            available -= self.more.sizeHint().width() + spacing
            while visible > 0 and total > available:
                visible -= 1
                total -= widths[visible]
        shown, omitted = candidates[:visible], candidates[visible:]
        for button in self.controls:
            show = button in shown
            if button.isHidden() == show:
                button.setVisible(show)
        self.omitted = tuple(omitted)
        if self.more.isHidden() == bool(omitted):
            self.more.setVisible(bool(omitted))

    def _populate_overflow(self):
        self.overflow.clear()
        for button in self.omitted:
            action = self.overflow.addAction(button.text())
            action.setToolTip(button.toolTip())
            action.setEnabled(button.isEnabled())
            if menu := button.menu():
                action.setMenu(menu)
            else:
                action.setCheckable(button.isCheckable())
                action.setChecked(button.isChecked())
                action.triggered.connect(lambda checked, control=button: control.click())


class SeriesList(QListWidget):
    dropped = Signal(object)

    def __init__(self, source):
        super().__init__()
        self.source = source
        self.setAcceptDrops(True)
        self.viewport().setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DropOnly)
        self.setDropIndicatorShown(True)

    def dragEnterEvent(self, event):
        if event.source() is self.source:
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if event.source() is self.source and self.itemAt(event.position().toPoint()):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
        else:
            event.ignore()

    def dropEvent(self, event):
        item = self.itemAt(event.position().toPoint())
        if event.source() is self.source and item is not None:
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            self.dropped.emit(item.data(USER))
        else:
            event.ignore()


class SeriesDialog(QDialog):
    def __init__(self, database, parent, *, initial="", manage=False, filter_only=False):
        super().__init__(parent)
        self.database, self.manage = database, manage
        self.filter_only = filter_only
        self.series = None
        title = "Etiqueta activa" if filter_only else "Administrar animes y carpetas" if manage else "Elegir anime"
        self.setWindowTitle(title)
        self.resize(530, 390)
        layout = QVBoxLayout(self)
        self.input = QLineEdit(initial)
        self.input.setPlaceholderText("Buscar por nombre o alias")
        self.input.setMaxLength(240)
        layout.addWidget(self.input)
        self.results = QListWidget()
        layout.addWidget(self.results, 1)
        if not filter_only:
            fields = QFormLayout()
            self.folder = QLineEdit()
            self.folder.setPlaceholderText("Usar el nombre del anime")
            self.folder.setMaxLength(100)
            fields.addRow("Carpeta individual", self.folder)
            self.aliases = QLineEdit()
            self.aliases.setPlaceholderText("Separados por comas")
            self.aliases.setMaxLength(2200)
            fields.addRow("Alias de organización", self.aliases)
            layout.addLayout(fields)
        self.message = plain_label()
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        actions = QHBoxLayout()
        take_label = "Aplicar filtro" if filter_only else "Guardar carpeta y alias" if manage else "Elegir anime"
        self.take = button(take_label, self._take, actions)
        self.take.setToolTip("Filtra las propuestas por la etiqueta elegida." if filter_only else
                             "Guarda la selección de anime o los cambios del catálogo.")
        self.take.setAutoDefault(False)
        if not filter_only:
            self.create = button("Crear anime", self._create, actions)
            self.create.setToolTip("Crea una entrada de anime con el nombre y la carpeta indicados.")
            self.create.setAutoDefault(False)
        cancel = button("Cancelar", self.reject, actions)
        cancel.setAutoDefault(False)
        cancel.setToolTip("Cierra el selector y conserva los datos actuales.")
        layout.addLayout(actions)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(140)
        self.timer.timeout.connect(self._query)
        self.input.textChanged.connect(lambda _: self.timer.start())
        self.input.returnPressed.connect(self._query)
        self.results.currentItemChanged.connect(self._selected)
        self.results.itemDoubleClicked.connect(lambda _: self._take())
        self._query()

    def _db(self, work):
        with closing(connect(self.database)) as conn:
            return work(conn)

    def done(self, result):
        self.timer.stop()
        super().done(result)

    def _query(self):
        self.timer.stop()
        text = self.input.text()
        self.message.clear()
        if not self.filter_only:
            self.folder.clear()
            self.aliases.clear()

        def lookup(conn):
            return (org.search_series(conn, text, exact=True, tagged=self.filter_only),
                    org.search_series(conn, text, tagged=self.filter_only))

        exact, suggestions = self._db(lookup)
        self.results.clear()
        for series in dict.fromkeys((*exact, *suggestions)):
            item = QListWidgetItem(series.name if self.filter_only else f"{series.name}  ·  {series.folder}")
            item.setData(USER, series)
            self.results.addItem(item)
        if len(exact) == 1:
            self.results.setCurrentRow(0)
        elif len(exact) > 1:
            self.message.setText("El alias coincide con varios animes. Elige el correcto.")
        self.take.setEnabled(self.results.currentItem() is not None)
        if not self.filter_only:
            self.create.setEnabled(bool(org.normalized_tag(text)) and not exact)

    def _selected(self, item, _):
        self.take.setEnabled(item is not None)
        if item is None or self.filter_only:
            return
        series = item.data(USER)
        def lookup(conn):
            folder = conn.execute("SELECT folder FROM anime_folders WHERE tag_id=?", (series.id,)).fetchone()
            aliases = conn.execute(
                "SELECT name_key FROM anime_aliases WHERE tag_id=? ORDER BY name_key", (series.id,),
            ).fetchall()
            return folder[0] if folder else series.folder, aliases

        folder, aliases = self._db(lookup)
        self.folder.setText(folder)
        self.aliases.setText(", ".join(org.anime_name(row[0]) for row in aliases))

    def _take(self):
        item = self.results.currentItem()
        if item is None:
            return
        series = item.data(USER)
        if self.manage:
            self._store(series.name, series.id)
        else:
            self.series = series
            self.accept()

    def _create(self):
        self._store(self.input.text(), None)

    def _store(self, name, tag_id):
        aliases = tuple(word.strip() for word in self.aliases.text().split(",") if word.strip())
        try:
            self.series = self._db(lambda conn: org.save_series(conn, name, self.folder.text(), aliases, tag_id))
        except (ValueError, OSError) as error:
            self.message.setText(str(error))
            return
        self.accept()


class DescriptiveTagDialog(QDialog):
    PAGE_SIZE = 80

    def __init__(self, parent, load, active):
        super().__init__(parent)
        self.setWindowTitle("Etiquetas de Organizar")
        self.resize(430, 460)
        self.load = load
        self.index = 0
        self.tag = None
        layout = QVBoxLayout(self)
        layout.addWidget(plain_label(f"Filtro descriptivo actual · {active.replace('_', ' ') if active else 'Todas'}"))
        self.search = QLineEdit()
        self.search.setPlaceholderText("Buscar etiqueta")
        self.search.setAccessibleName("Buscar etiqueta")
        layout.addWidget(self.search)
        self.results = QListWidget()
        self.results.setAccessibleName("Etiquetas disponibles")
        layout.addWidget(self.results, 1)
        paging = QHBoxLayout()
        self.previous = button("Anterior", lambda: self._refresh(self.index - 1), paging)
        self.following = button("Siguiente", lambda: self._refresh(self.index + 1), paging)
        paging.addStretch()
        layout.addLayout(paging)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.apply = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.apply.setText("Filtrar por etiqueta")
        self.apply.setEnabled(False)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        self.results.currentItemChanged.connect(lambda item, _: self.apply.setEnabled(item is not None))
        self.results.itemDoubleClicked.connect(lambda _: self._accept())
        self.search.textChanged.connect(lambda: self._refresh(0))
        layout.addWidget(buttons)
        self._refresh(0)
        self.search.setFocus()

    def _refresh(self, index):
        self.index = index
        names = self.load(self.search.text(), index * self.PAGE_SIZE, self.PAGE_SIZE + 1)
        self.results.clear()
        for name in names[:self.PAGE_SIZE]:
            item = QListWidgetItem(name.replace("_", " "))
            item.setData(USER, name)
            self.results.addItem(item)
        self.previous.setEnabled(index > 0)
        self.following.setEnabled(len(names) > self.PAGE_SIZE)

    def _accept(self):
        if item := self.results.currentItem():
            self.tag = item.data(USER)
            self.accept()


class FilterSelectionCheckBox(QCheckBox):
    def nextCheckState(self):
        checked = self.checkState() == Qt.CheckState.Checked
        self.setCheckState(Qt.CheckState.Unchecked if checked else Qt.CheckState.Checked)


class OrganizationPane(QWidget):
    profile_requested = Signal(str)
    analysis_requested = Signal(object, object)
    reevaluation_progress = Signal(int, int)
    pixai_reevaluation_requested = Signal(int)
    labels_changed = Signal()
    group_review_requested = Signal(int)
    group_assignment_requested = Signal(int, object)
    established_assignment_requested = Signal(int, object)
    person_assignment_requested = Signal(int, object)
    person_review_requested = Signal(int)
    quick_type_requested = Signal(object, str)
    bulk_type_requested = Signal(object, str)
    undo_type_requested = Signal()
    idle = Signal()
    availability_changed = Signal(bool)

    def __init__(self, paths, cache, sizes, actions, can_edit, context_menu, *, profile="art"):
        super().__init__()
        self.paths, self.cache, self.sizes = paths, cache, sizes
        self.actions, self.can_edit = actions, can_edit
        self.context_menu = context_menu
        self.profile = profile
        self.both_view = "both"
        self.pool, self.views = TaskPool(self), TaskPool(self)
        self.pool.setMaxThreadCount(1)
        self.views.setMaxThreadCount(1)
        self.generation = self.navigation = 0
        self.index = self._last_page_index = 0
        self._page_size = self._displayed_size = None
        self.counts = None
        self.active_tag = None
        self.content_tag = None
        self.person_id = None
        self.group_id = None
        self.current = None
        self._analyzing = self._querying = False
        self._reevaluation_control = self._reevaluation_dialog = None
        self._expanded_franchises = set()
        self.reevaluation_progress.connect(self._update_reevaluation_progress)
        self._filter_total = 0
        self._filter_key = self._selection_request = None
        self._bulk_selection = False
        self._dots = 0
        self.activity_timer = QTimer(self, interval=350)
        self.activity_timer.timeout.connect(self._animate_activity)
        self.recycling_view = False
        self.writing = self.closed = False
        self.suggestion_timer = QTimer(self)
        self.suggestion_timer.setSingleShot(True)
        self.suggestion_timer.setInterval(160)
        self.suggestion_timer.timeout.connect(self._load_drop_targets)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 5, 6, 5)
        outer.setSpacing(4)

        filters = QHBoxLayout()
        self.state_filter = QComboBox()
        self.state_filter.setToolTip("Filtra las propuestas por estado de identificación.")
        self.state_filter.addItem("Todos los estados", None)
        for state, label in enumerate(org.STATE_LABELS):
            self.state_filter.addItem(label, state)
        self.state_filter.setAccessibleName("Estado de identificación")
        self.state_filter.currentIndexChanged.connect(self._state_changed)
        filters.addWidget(self.state_filter)
        self.face_filter = QComboBox()
        self.face_filter.setAccessibleName("Estado de asociación facial")
        self.face_filter.setToolTip("Filtra por asociación facial. Elige «Todas las imágenes» para quitar el filtro.")
        for value, label in org.FACE_FILTERS:
            self.face_filter.addItem(label, value)
        self.face_filter.currentIndexChanged.connect(lambda: self._refresh_filters(first_page=True))
        filters.addWidget(self.face_filter)
        self.tag_label = plain_label("Etiqueta activa")
        self.active_tag_button = button("Todas", self._choose_active_tag, filters)
        self.tag_label.setBuddy(self.active_tag_button)
        filters.insertWidget(2, self.tag_label)
        self.all_tags = button("Ver todas las etiquetas…", self._choose_descriptive_tag, filters)
        self.all_tags.setToolTip("Consulta las etiquetas descriptivas del perfil y elige un filtro.")
        self.clear_active_tag = button("Limpiar filtros", self._clear_tag_filters, filters)
        self.clear_active_tag.setAccessibleName("Limpiar etiquetas activas")
        self.clear_active_tag.setToolTip("Quita los filtros de etiquetas y conserva el estado de identificación.")
        self.clear_active_tag.setEnabled(False)
        self.active_tag_button.setAccessibleName("Etiqueta activa · Todas")
        self.active_tag_button.setToolTip("Filtra las imágenes pendientes que contienen la etiqueta elegida.")
        self.analyze_button = button("Analizar etiquetas", self._analyze_tags, filters)
        filters.addStretch()
        self.show_drop = QPushButton("Clasificar por arrastre")
        self.show_drop.setToolTip("Muestra los destinos de anime para clasificar imágenes arrastrando la selección.")
        self.show_drop.setCheckable(True)
        self.show_drop.toggled.connect(self._toggle_drop)
        filters.addWidget(self.show_drop)
        outer.addLayout(filters)
        self.system_selector = QComboBox()
        self.system_selector.addItem("Ambos tipos", "both")
        self.system_selector.addItem("Arte digital", "art")
        self.system_selector.addItem("Vida real", "real")
        self.system_selector.setAccessibleName("Vista de Organizar")
        self.system_selector.setToolTip("Elige qué sistema y qué imágenes quieres ver en Organizar.")
        self.system_selector.currentIndexChanged.connect(self._switch_system)
        system_row = QHBoxLayout()
        profile_label = QLabel("Perfil")
        self.profile_selector = QComboBox()
        self.profile_selector.setAccessibleName("Perfil")
        self.profile_selector.setToolTip("Cambia el perfil activo y su tema.")
        for key, (title, _) in PROFILES.items():
            self.profile_selector.addItem(title, key)
        self.profile_selector.setCurrentIndex(self.profile_selector.findData(profile))
        self.profile_selector.currentIndexChanged.connect(
            lambda: self.profile_requested.emit(self.profile_selector.currentData()))
        profile_label.setBuddy(self.profile_selector)
        system_row.addWidget(profile_label)
        system_row.addWidget(self.profile_selector)
        system_row.addWidget(self.system_selector)
        self.pending_types = QCheckBox("Ver imágenes sin clasificar")
        self.pending_types.setToolTip("Consulta los tipos pendientes en las ubicaciones de origen.")
        self.pending_types.toggled.connect(self._pending_scope_changed)
        system_row.addWidget(self.pending_types)
        self.content_filter_button = QPushButton()
        self.content_filter_button.setObjectName("searchChip")
        self.content_filter_button.setToolTip("Quita el filtro de contenido de Organizar.")
        self.content_filter_button.clicked.connect(lambda: self._set_content_tag(None))
        self.content_filter_button.hide()
        system_row.addWidget(self.content_filter_button)
        self.people_filter = PersonFilter(self.paths.database)
        self.people_filter.requested.connect(self.filter_person)
        system_row.addWidget(self.people_filter)
        system_row.addStretch()
        outer.addLayout(system_row)
        self.profile_note = plain_label()
        self.profile_note.setWordWrap(True)
        outer.addWidget(self.profile_note)
        self.summary = plain_label()
        self.summary.setWordWrap(True)
        self.activity = plain_label()
        self.activity.ensurePolished()
        self.activity.setMinimumWidth(self.activity.fontMetrics().horizontalAdvance("Consultando etiquetas...") + 4)
        activity_policy = self.activity.sizePolicy()
        activity_policy.setRetainSizeWhenHidden(True)
        self.activity.setSizePolicy(activity_policy)
        self.activity.hide()
        summary_row = QHBoxLayout()
        summary_row.setContentsMargins(0, 0, 0, 0)
        summary_row.setSpacing(6)
        summary_row.addWidget(self.summary, 1)
        summary_row.addWidget(self.activity, alignment=Qt.AlignmentFlag.AlignRight)
        outer.addLayout(summary_row)

        self.stack = QStackedWidget()
        self.stack.addWidget(self._grid_page())
        self.toolbar = self._organize_controls()
        outer.addWidget(self.toolbar)
        self.viewer = Viewer(paths.database, self.views, anime_assignment=True, selected_ids=self.grid.selected.keys)
        self.viewer.back.connect(self._back)
        self.viewer.move.connect(self._navigate)
        self.viewer.tags_changed.connect(self._viewer_tags_changed)
        self.viewer.editor.labels_loaded.connect(self._show_characters)
        self.viewer.label_bar.filter_requested.connect(self._set_content_tag)
        self.viewer.label_bar.person_requested.connect(self.show_person_photos)
        self.viewer.label_bar.person_context_requested.connect(self._person_menu)
        self.viewer.label_bar.type_requested.connect(self.quick_type_requested.emit)
        self.viewer.label_bar.type_batch_requested.connect(self.bulk_type_requested.emit)
        self.viewer.label_bar.assignment_requested.connect(self._queue_label_assignment)
        self.viewer.label_bar.proposal_requested.connect(self._assign_candidate)
        self.viewer.label_bar.proposal_filter_requested.connect(self._queue_candidate_filter)
        self.viewer.context_at.connect(self._menu)
        self.stack.addWidget(self.viewer)
        outer.addWidget(self.stack, 1)
        self.status = ContextLabel(wordWrap=True, textFormat=Qt.TextFormat.PlainText)
        self.status.hide()
        outer.addWidget(self.status)
        self._profile_controls()

    @property
    def system(self):
        return self.both_view if self.profile == "both" else self.profile

    @property
    def anime_enabled(self):
        return self.system != "real" and self.group_id is None

    @property
    def image_types(self):
        if self.pending_types.isChecked():
            return (UNCLASSIFIED,)
        if self.group_id is not None:
            return REAL_LIFE, UNCLASSIFIED
        return PROFILE_TYPES[self.system]

    def _profile_controls(self):
        show_faces = self.system in ("real", "both")
        if not show_faces:
            self.group_id = None
        self.people_strip.set_scope(show_faces)
        self.face_filter.setVisible(show_faces)
        self.system_selector.setVisible(self.profile == "both")
        self.show_drop.setVisible(self.anime_enabled)
        self.toolbar.set_available((self.assign_anime, self.approve), self.anime_enabled)
        self.drop_panel.setVisible(self.anime_enabled and self.show_drop.isChecked())
        for action in self._anime_actions:
            action.setVisible(self.anime_enabled)
        self.analyze_button.setToolTip(
            "Actualiza las propuestas de anime con las etiquetas guardadas."
            if self.system == "art" and not self.pending_types.isChecked()
            else "Analiza la selección o las imágenes que coinciden con los filtros."
        )
        self._sync_tag_filters()
        self.profile_note.setVisible(self.group_id is not None and not self.pending_types.isChecked())
        self.profile_note.setText(
            "Grupo facial activo · imágenes de Vida real y Sin clasificar."
            if self.group_id is not None else "Consulta de imágenes sin clasificar fuera del filtro del perfil."
        )
        self.detail.setPlaceholderText("Selecciona una imagen para consultar sus datos.")

    def set_profile(self, profile):
        with QSignalBlocker(self.profile_selector):
            self.profile_selector.setCurrentIndex(self.profile_selector.findData(profile))
        if self.profile == profile:
            return
        self.profile = profile
        if profile == "both":
            self.both_view = "both"
            with QSignalBlocker(self.system_selector):
                self.system_selector.setCurrentIndex(self.system_selector.findData("both"))
        with QSignalBlocker(self.pending_types):
            self.pending_types.setChecked(False)
        self._update_profile_scope()

    def _switch_system(self):
        self.both_view = self.system_selector.currentData()
        self._update_profile_scope()

    def _pending_scope_changed(self, checked):
        if checked:
            with QSignalBlocker(self.state_filter):
                self.state_filter.setCurrentIndex(0)
        self._update_profile_scope()

    def _update_profile_scope(self):
        self._profile_controls()
        self._back()
        self.status.clear()
        self.summary.clear()
        self.refresh(0)

    def _db(self, work):
        with closing(connect(self.paths.database)) as conn:
            return work(conn)

    def _organize_controls(self):
        bar = OrganizationActions()
        row = bar.layout()
        tools = QPushButton("Herramientas")
        tools.setToolTip("Abre la preparación de propuestas del filtro, el historial y la gestión de series.")
        actions = QMenu(tools)
        actions.setToolTipsVisible(True)
        actions.addAction("Reanalizar selección o resultados del filtro…", self._reevaluate)
        actions.addAction("Reanudar reevaluación…", self._resume_reevaluation)
        actions.addAction("Reanudar PixAI de Organizar…", self._resume_reevaluation_pixai)
        actions.addAction("Aprobar identificadas del filtro…", self._approve_filter).setToolTip("Prepara las imágenes identificadas del filtro para una revisión conjunta.")
        actions.addAction("Animes y carpetas…", self._manage).setToolTip("Edita nombres, alias y carpetas de destino por anime.")
        actions.addAction("Relaciones de franquicias…", self._franchises).setToolTip(
            "Configura las obras y los personajes que pertenecen a una franquicia principal."
        )
        actions.addAction("Umbrales de identificación…", self._edit_thresholds).setToolTip("Ajusta la confianza mínima para las propuestas y candidatas.")
        self._anime_actions = actions.actions()
        actions.addAction("Historial de movimientos…", self.actions.history).setToolTip("Consulta las operaciones registradas y el resultado de cada archivo.")
        tools.setMenu(actions)
        row.addWidget(tools)
        self.label_tools = QPushButton("Etiquetas de selección")
        row.addWidget(self.label_tools)
        undo = QPushButton("Deshacer…")
        undo.setToolTip("Elige si quieres revertir un movimiento o una clasificación manual.")
        menu = QMenu(undo)
        menu.setToolTipsVisible(True)
        menu.addAction("Último movimiento…", self.actions.undo).setToolTip("Revisa el último movimiento pendiente de revertir.")
        undo_anime = menu.addAction("Última clasificación…", self._undo_classification)
        undo_anime.setToolTip("Revierte la última asignación manual de anime.")
        self._anime_actions.append(undo_anime)
        self._anime_actions.append(menu.addAction("Último reanálisis…", self._undo_reevaluation))
        menu.addAction("Último cambio de tipo…", self.undo_type_requested.emit)
        undo.setMenu(menu)
        row.addWidget(undo)
        details = QPushButton("Detalles", checkable=True)
        details.setToolTip("Muestra la ruta, la propuesta y los avisos de la imagen seleccionada.")
        details.toggled.connect(self.detail.setVisible)
        details.toggled.connect(self._details)
        row.addWidget(details)
        self.assign_anime = button("Asignar anime…", self._assign, row)
        self.assign_anime.setToolTip("Elige el anime para las imágenes seleccionadas.")
        self.manual_move = button("Mover", self._move_selected, row)
        self.manual_move.setToolTip("Elige una carpeta para mover las imágenes seleccionadas.")
        self.manual_move.setEnabled(False)
        self.approve = button("Aprobar propuestas", self._apply, row)
        self.approve.setToolTip("Revisa las propuestas de organización y permite confirmar el movimiento de las imágenes seleccionadas.")
        self.approve.setEnabled(False)
        self.selection_count = plain_label()
        bar.finish(self.selection_count)
        return bar

    def _grid_page(self):
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        gallery = QHBoxLayout()
        self.grid = TileGrid(self.cache, self.sizes, drag=True)
        self.grid.setAccessibleName("Imágenes pendientes de mover")
        self.grid.itemActivated.connect(lambda item: self._open(item.data(USER)))
        self.grid.selection_changed.connect(self._details)
        self.grid.capacity_changed.connect(self._resize_page)
        self.grid.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.grid.customContextMenuRequested.connect(self._grid_menu)
        grid_column = QVBoxLayout()
        grid_column.setSpacing(3)
        self.people_strip = PeopleStrip(self.paths.database, self.pool, groups=True, drag_source=self.grid)
        self.people_strip.requested.connect(self._filter_portrait)
        self.people_strip.review_requested.connect(self._review_portrait)
        self.people_strip.dropped.connect(self._request_portrait_assignment)
        self.people_strip.mode_changed.connect(self._sync_tag_filters)
        grid_column.addWidget(self.people_strip)
        grid_column.addWidget(self.grid, 1)
        self.label_bar = ImageLabelBar(reserve_space=True, anime_assignment=True, selected_ids=self.grid.selected.keys)
        self.label_bar.filter_requested.connect(self._set_content_tag)
        self.label_bar.person_requested.connect(self.filter_person)
        self.label_bar.person_context_requested.connect(self._person_menu)
        self.label_bar.type_requested.connect(self.quick_type_requested.emit)
        self.label_bar.type_batch_requested.connect(self.bulk_type_requested.emit)
        self.label_bar.assignment_requested.connect(self._queue_label_assignment)
        self.label_bar.proposal_requested.connect(self._assign_candidate)
        self.label_bar.proposal_filter_requested.connect(self._queue_candidate_filter)
        grid_column.addWidget(self.label_bar)
        self.thumbnail_size = self.sizes.controls()
        self.prev_page = QPushButton("‹")
        self.prev_page.setAccessibleName("Página anterior")
        self.prev_page.setToolTip("Abre la página anterior de las propuestas filtradas.")
        self.prev_page.clicked.connect(lambda: self.refresh(self.index - 1, reuse_counts=True))
        self.page_label = plain_label()
        self.next_page = QPushButton("›")
        self.next_page.setAccessibleName("Página siguiente")
        self.next_page.setToolTip("Abre la siguiente página de las propuestas filtradas.")
        self.next_page.clicked.connect(lambda: self.refresh(self.index + 1, reuse_counts=True))
        self.first_page = QPushButton("«", accessibleName="Primera página",
                                     clicked=lambda: self.refresh(0, reuse_counts=True))
        self.last_page = QPushButton("»", accessibleName="Última página",
                                    clicked=lambda: self.refresh(self._last_page_index, reuse_counts=True))
        for control in (self.first_page, self.prev_page, self.next_page, self.last_page):
            control.setToolTip(control.accessibleName())
            control.setProperty("compact", True)
        self.pager = PageNavigator(self.first_page, self.prev_page, self.page_label, self.next_page, self.last_page)
        self.pager.requested.connect(lambda page: self.refresh(page, reuse_counts=True))
        self.select_filter = FilterSelectionCheckBox("Todo el filtro", objectName="filterSelectAll", tristate=True)
        self.select_filter.setAccessibleName("Seleccionar todos los resultados del filtro")
        self.select_filter.setToolTip("Incluye todas las páginas. Al cambiar el filtro o perfil se limpia esta selección.")
        self.select_filter.setEnabled(False)
        self.select_filter.clicked.connect(self._toggle_filter_selection)
        self.footer = GridFooter(self.thumbnail_size, self.pager, self.select_filter)
        grid_column.addWidget(self.footer)
        gallery.addLayout(grid_column, 1)
        self.drop_panel = QWidget()
        drop = QVBoxLayout(self.drop_panel)
        drop.setContentsMargins(0, 0, 0, 0)
        drop.addWidget(plain_label("Arrastra imágenes a un anime"))
        self.drop_search = QLineEdit()
        self.drop_search.setPlaceholderText("Buscar destinos")
        self.drop_search.setMaxLength(240)
        self.drop_search.textChanged.connect(lambda _: self.suggestion_timer.start())
        drop.addWidget(self.drop_search)
        self.drop_list = SeriesList(self.grid)
        self.drop_list.setMaximumWidth(220)
        self.drop_list.dropped.connect(lambda series: self._assign(series=series))
        drop.addWidget(self.drop_list, 1)
        self.drop_panel.hide()
        gallery.addWidget(self.drop_panel)
        layout.addLayout(gallery, 1)
        self.detail = QPlainTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setPlaceholderText("Selecciona una imagen para ver la propuesta y el destino.")
        self.detail.setMaximumBlockCount(9)
        self.detail.setFixedHeight(95)
        self.detail.hide()
        layout.addWidget(self.detail)
        return widget


    def showEvent(self, event):
        super().showEvent(event)
        self._load_drop_targets()
        self.refresh()

    def invalidate(self):
        if self.isVisible() and not self.writing:
            self.refresh()
            self._load_drop_targets()

    def busy(self):
        return self.writing or self.grid.busy() or self.viewer.editor.busy() or any(
            pool.activeThreadCount() for pool in (self.pool, self.views)
        )

    def stop(self):
        self.closed = True
        if self._reevaluation_control is not None:
            self._reevaluation_control.cancel()
        self.people_strip.stop()
        self._analyzing = self._querying = False
        self._sync_activity()
        self.viewer.release()
        self.grid.cancel_thumbnails()

    def _error(self, message):
        if not self.closed:
            self.status.setText(message)

    def _destination(self):
        return self._db(storage.destination)

    def location_changed(self):
        if self.closed:
            return
        self.people_strip.refresh()
        picked = tuple(self.grid.selected)
        if picked:
            types = self.image_types
            submit(self.pool, lambda: self._db(
                lambda conn: storage.visible_selection(conn, picked, "source", image_types=types),
            ), lambda current: self.grid.forget(set(picked) - current) if types == self.image_types else None,
                   self._error)
        self.invalidate()

    def _state_changed(self):
        if self.system == "art" and not self.pending_types.isChecked():
            self.show_drop.setChecked(self.state_filter.currentData() == org.UNKNOWN)
        self._refresh_filters()

    def _choose_active_tag(self):
        if not self.anime_enabled:
            self._choose_descriptive_tag()
            return
        dialog = SeriesDialog(self.paths.database, self, filter_only=True)
        if dialog.exec() == ACCEPTED:
            self._set_active_tag(dialog.series)

    def _choose_descriptive_tag(self):
        types = self.image_types

        def load(text, offset, size):
            try:
                return self._db(lambda conn: org.descriptive_tags(conn, types, text, offset=offset, size=size))
            except SqlError as error:
                self._error(f"No se pudieron consultar las etiquetas. {error}")
                return ()

        dialog = DescriptiveTagDialog(self, load, self.content_tag)
        if dialog.exec() == ACCEPTED:
            self._set_content_tag(dialog.tag)

    def _sync_tag_filters(self):
        series = self.active_tag if self.anime_enabled else None
        title = series.name if series else (self.content_tag or "Todas").replace("_", " ")
        self.active_tag_button.setAccessibleName(f"Etiqueta activa · {title}")
        self.active_tag_button.setToolTip(f"Ver o cambiar la etiqueta activa · {title}")
        self.active_tag_button.setText(title if len(title) <= 26 else title[:25] + "…")
        self.clear_active_tag.setEnabled(any(value is not None for value in (
            series, self.content_tag, self.person_id, self.group_id,
        )))
        self.people_filter.show_filter(self.person_id)
        selected, other = ((self.group_id, self.person_id) if self.people_strip.shows_detected
                           else (self.person_id, self.group_id))
        self.people_strip.set_selected(selected, has_other_filter=other is not None)
        if self.content_tag:
            title = self.content_tag.replace("_", " ")
            short = title if len(title) <= 28 else title[:26] + "…"
            self.content_filter_button.setText(f"Contenido · {short} ×")
            self.content_filter_button.setAccessibleName(f"Quitar filtro {title}")
        self.content_filter_button.setVisible(bool(self.content_tag))

    def _clear_tag_filters(self):
        self.active_tag = self.content_tag = self.person_id = self.group_id = None
        self._profile_controls()
        self._refresh_filters()

    def _set_active_tag(self, series):
        if series == self.active_tag:
            return
        self.active_tag = series
        self._sync_tag_filters()
        self._refresh_filters()

    def _set_content_tag(self, tag):
        if self.closed or tag == self.content_tag:
            return
        self.content_tag = tag
        self._sync_tag_filters()
        self._refresh_filters(first_page=True)

    def show_person_photos(self, person_id):
        if self.stack.currentWidget() is self.viewer:
            self._back()
        self.filter_person(person_id)

    def filter_person(self, person_id):
        if not self.closed and (person_id != self.person_id or self.group_id is not None):
            self.person_id, self.group_id = person_id, None
            self._profile_controls()
            self._refresh_filters(first_page=True)

    def _filter_portrait(self, identifier):
        if identifier is None or not self.people_strip.shows_detected:
            self.filter_person(identifier)
        else:
            self.filter_group(identifier)

    def _review_portrait(self, identifier):
        request = self.group_review_requested if self.people_strip.shows_detected else self.person_review_requested
        request.emit(identifier)

    def _request_portrait_assignment(self, identifier):
        if self.system in ("real", "both") and self.grid.selected:
            ids = tuple(self.grid.selected)
            request = (self.group_assignment_requested if self.people_strip.shows_detected
                       else self.established_assignment_requested)
            QTimer.singleShot(0, self, lambda: request.emit(identifier, ids))

    def _person_menu(self, entry, person_id, point):
        if self.system == "art":
            return
        ids = tuple(self.grid.selected) or (entry.id,)
        menu = QMenu(self)
        menu.addAction("Revisar persona…", lambda: self.person_review_requested.emit(person_id))
        menu.addAction("Asociar rostros de la selección…", lambda: self.person_assignment_requested.emit(person_id, ids))
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(point)

    def filter_group(self, group_id):
        if not self.closed and self.system in ("real", "both") and group_id != self.group_id:
            self.group_id, self.person_id = group_id, None
            self._profile_controls()
            self._refresh_filters(first_page=True)

    def _refresh_filters(self, *, first_page=False):
        if self.recycling_view:
            self._navigate(True, after_recycle=True)
        else:
            self.navigation += 1
            self.refresh(0 if first_page else None)

    def _toggle_drop(self, visible):
        self.drop_panel.setVisible(visible and self.anime_enabled)
        if visible and self.anime_enabled:
            self._load_drop_targets()

    def _edit_thresholds(self):
        if not self.can_edit():
            self._error("Espera a que termine la operación activa.")
            return
        config = self._db(org.settings)
        dialog = QDialog(self)
        dialog.setWindowTitle("Umbrales de identificación")
        form = QFormLayout(dialog)
        fields = []
        for label, column in (("Confianza para identificar", "confidence"),
                              ("Confianza mínima para sugerir", "candidate")):
            spin = QDoubleSpinBox()
            spin.setRange(0, 100)
            spin.setSuffix(" %")
            spin.setValue(config[column] * 100)
            form.addRow(label, spin)
            fields.append(spin)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        save = buttons.button(QDialogButtonBox.StandardButton.Save)
        save.setText("Guardar y analizar")
        save.setToolTip("Guarda los umbrales y recalcula las propuestas con las etiquetas existentes.")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Cancelar")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() == ACCEPTED:
            self._analyze(tuple(field.value() / 100 for field in fields))

    def _animate_activity(self):
        base = "Analizando etiquetas" if self._analyzing else "Consultando etiquetas"
        self._dots = self._dots % 3 + 1
        self.activity.setText(base + "." * self._dots)

    def _sync_activity(self):
        running = self._analyzing or self._querying
        self.activity.setVisible(running)
        if running:
            self._animate_activity()
            if not self.activity_timer.isActive():
                self.activity_timer.start()
        else:
            self.activity_timer.stop()
            self._dots = 0

    def _reevaluate(self):
        ids, filters = tuple(self.grid.selected), self._filters()

        def preview_ready(rows):
            if not rows:
                self._error("El filtro o la selección no contiene arte pendiente de mover.")
                return
            counts = Counter(row[2] for row in rows)
            scope = f"Selección · {len(rows)} de {len(ids)} imágenes elegibles" if ids else f"Filtro · {len(rows)} imágenes"
            breakdown = "\n".join(f"{label} · {counts[state]}" for state, label in enumerate(org.STATE_LABELS))
            message = (f"{scope}\n{breakdown}\n\n"
                       f"Reevaluar las etiquetas guardadas en bloques de hasta {reevaluation.BLOCK_SIZE} imágenes.\n"
                       "Después podrás confirmar qué casos pendientes procesará PixAI.")
            if QMessageBox.question(self, "Reanalizar propuestas", message,
                                    YES | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No) == YES:
                self._run_reevaluation(lambda conn: reevaluation.start(conn, rows), len(rows))

        self._write(lambda conn: reevaluation.preview(conn, ids, **filters), preview_ready)

    def _resume_reevaluation(self):
        def ready(row):
            if row is None:
                self._error("No hay una reevaluación pendiente.")
                return
            self._run_reevaluation(lambda _: row["id"], 0)

        self._write(reevaluation.resumable, ready)

    def _run_reevaluation(self, choose_run, total):
        dialog = QProgressDialog("Reevaluando etiquetas guardadas…", "Cancelar", 0, total, self)
        dialog.setWindowTitle("Reanalizar propuestas")
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        dialog.setMinimumDuration(0)
        control = ScanControl()
        dialog.canceled.connect(control.cancel)

        def finished(result):
            self._close_reevaluation_progress()
            self.refresh()
            self._reevaluation_finished(result)

        def failed(message):
            self._close_reevaluation_progress()
            self.refresh()
            self._error(f"{message} Puedes reanudar la reevaluación desde Herramientas.")

        def work(conn):
            return reevaluation.evaluate(conn, choose_run(conn), control, self.reevaluation_progress.emit)

        if self._write(work, finished, failed=failed):
            self._reevaluation_control, self._reevaluation_dialog = control, dialog
            dialog.show()
        else:
            dialog.deleteLater()

    def _update_reevaluation_progress(self, completed, total):
        if self._reevaluation_dialog is not None:
            self._reevaluation_dialog.setMaximum(total)
            self._reevaluation_dialog.setValue(completed)

    def _close_reevaluation_progress(self):
        dialog, self._reevaluation_dialog = self._reevaluation_dialog, None
        self._reevaluation_control = None
        if dialog is not None:
            dialog.hide()
            dialog.deleteLater()

    def _reevaluation_finished(self, result):
        status = "Reevaluación parcial" if result.status == "cancelled" else "Reevaluación completa"
        self.status.setText(f"{status} · {result.completed}/{result.total} · {result.learned} identificadas nuevas · "
                            f"{result.review} en revisión · {result.unknown} sin identificar · "
                            f"{result.changed} propuestas cambiadas · {result.skipped} omitidas · SQLite {result.seconds:.2f} s")
        if result.status == "complete" and (result.unknown or result.review):
            self._write(lambda conn: reevaluation.pixai_counts(conn, result.id),
                        lambda counts: self._offer_reevaluation_pixai(result, counts))

    def _offer_reevaluation_pixai(self, result, counts):
        unknown, review = counts
        if not (unknown or review):
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Reanálisis selectivo con PixAI")
        layout = QVBoxLayout(dialog)
        layout.addWidget(plain_label(
            f"SQLite · {result.seconds:.2f} s · {result.learned} nuevas identificadas · {result.changed} propuestas cambiadas"
        ))
        missing = QCheckBox(f"Sin información suficiente · {unknown}", checked=bool(unknown), enabled=bool(unknown))
        ambiguous = QCheckBox(f"Casos que aún requieren revisión · {review}", enabled=bool(review))
        layout.addWidget(missing)
        layout.addWidget(ambiguous)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        launch = buttons.button(QDialogButtonBox.StandardButton.Ok)
        launch.setText("Ejecutar PixAI")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Terminar")
        launch.setEnabled(bool(unknown))
        for checkbox in (missing, ambiguous):
            checkbox.toggled.connect(lambda _: launch.setEnabled(missing.isChecked() or ambiguous.isChecked()))
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() == ACCEPTED:
            flags = missing.isChecked(), ambiguous.isChecked()
            self._write(lambda conn: reevaluation.request_pixai(conn, result.id, *flags),
                        lambda count: self.pixai_reevaluation_requested.emit(result.id) if count else
                        self._error("Cambió el alcance del reanálisis."))

    def _resume_reevaluation_pixai(self):
        def ready(row):
            if row is None:
                self._error("No hay un reanálisis PixAI de Organizar pendiente.")
            else:
                self.pixai_reevaluation_requested.emit(row["id"])

        self._write(reevaluation.pending_pixai, ready)

    def _undo_reevaluation(self):
        message = "¿Restaurar las propuestas y las etiquetas PixAI anteriores al último reanálisis?"
        if QMessageBox.question(self, "Deshacer reanálisis", message,
                                YES | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No) != YES:
            return

        def ready(result):
            changed, skipped = result
            self.refresh()
            self.status.setText(f"Propuestas restauradas · {changed} · Cambios posteriores o no disponibles · {skipped}")

        self._write(reevaluation.undo, ready)

    def _analyze_tags(self):
        if self.system == "art" and not self.pending_types.isChecked():
            self._analyze()
        else:
            self.analysis_requested.emit(tuple(self.grid.selected), self._filters())

    def _analyze(self, thresholds=None):
        def work(conn):
            if thresholds:
                org.save_thresholds(conn, *thresholds)
            return org.analyze(conn)

        def ready(_):
            self._analyzing = False
            self.status.setText("Análisis actualizado. Revisa y aprueba las propuestas que quieras organizar.")
            self.refresh(0)

        def failed(message):
            self._analyzing = False
            self._sync_activity()
            self._error(f"No se pudieron analizar las etiquetas. {message}")

        if self._write(work, ready, failed=failed):
            self._analyzing = True
            self._sync_activity()

    def _write(self, work, ready, *, failed=None):
        if self.closed or self.writing or not self.can_edit():
            self._error("Espera a que termine la operación activa.")
            return
        self.writing = True

        def completed(payload, call):
            self.writing = False
            if not self.closed:
                call(payload)
            self.idle.emit()

        submit(self.pool, lambda: self._db(work), lambda payload: completed(payload, ready),
               lambda error: completed(error, failed or self._error))
        return True

    def _filters(self):
        return {
            "state": self.state_filter.currentData(),
            "view_states": True,
            "active_tag": self.active_tag.id if self.anime_enabled and self.active_tag else None,
            "content_tag": self.content_tag,
            "image_types": self.image_types,
            "person_id": self.person_id,
            "group_id": self.group_id,
            "face_filter": self.face_filter.currentData() if self.system in ("real", "both") else None,
        }

    def _sync_filter_selection(self):
        count = len(self.grid.selected)
        if not count:
            self._bulk_selection = False
        state = (Qt.CheckState.Unchecked if not count else
                 Qt.CheckState.Checked if count == self._filter_total else Qt.CheckState.PartiallyChecked)
        self.select_filter.setCheckState(state)
        self.select_filter.setEnabled(not self._querying and self._selection_request is None and self._filter_total > 0)

    def _toggle_filter_selection(self):
        if self.select_filter.checkState() == Qt.CheckState.Unchecked:
            self.grid.clear_picks()
            return

        request = self._selection_request = object()
        filters = self._filters()
        picked = frozenset(self.grid.selected)
        self._sync_filter_selection()

        def ready(ids):
            if self._selection_request is request:
                self._selection_request = None
                if not self.closed and frozenset(self.grid.selected) == picked:
                    self._bulk_selection = bool(ids)
                    self._filter_total = len(ids)
                    self.grid.select_ids(ids)
                self._sync_filter_selection()
            self.idle.emit()

        def failed(message):
            if self._selection_request is request:
                self._selection_request = None
                self._sync_filter_selection()
                self._error(message)
            self.idle.emit()

        submit(self.pool, lambda: self._db(lambda conn: org.filtered_ids(conn, **filters)), ready, failed)

    def _resize_page(self, capacity):
        if self.closed or capacity == self._page_size:
            return
        index = self.grid.page_for_capacity(self.index, self._displayed_size or capacity, capacity)
        self._page_size = capacity
        self.refresh(index, reuse_counts=True)

    def refresh(self, index=None, *, reuse_counts=False, affected=None):
        if self.closed:
            return
        if self._page_size is None:
            self._page_size = self.grid.visible_capacity() if self.grid.isVisible() else org.PAGE_SIZE
        capacity = self._page_size
        if not reuse_counts:
            self.counts = None
        counts = self.counts
        self.generation += 1
        token = self.generation
        filters = self._filters()
        filter_key = self.profile, self.system, filters
        if filter_key != self._filter_key:
            self._filter_key = filter_key
            self._filter_total = 0
            self._selection_request = None
            if self._bulk_selection:
                self.grid.clear_picks()
        index = self.index if index is None else index
        anchor = self.current.entry.id if self.current and not self.recycling_view else None
        picked = tuple(self.grid.selected)
        known = {}
        if affected is not None and not self._querying:
            for row in range(self.grid.count()):
                entry = self.grid.item(row).data(USER).entry
                if entry.id not in affected:
                    known[entry.id] = entry
        self.grid.cancel_thumbnails()
        self.grid.setEnabled(False)
        self.pager.setEnabled(False)
        self.manual_move.setEnabled(False)
        self.approve.setEnabled(False)
        self._querying = True
        self._sync_filter_selection()
        self._sync_activity()

        def work(conn):
            if token != self.generation:
                return None
            root = storage.destination(conn)
            current = org.proposal_by_id(conn, anchor, root, **filters) if anchor is not None else None
            changed = False
            if current:
                invalid, changed = storage.verify_entries(conn, (current.entry,))
                if invalid:
                    current = None
            rows, total, position, updated = storage.checked_page(
                conn, lambda: org.page(conn, index, root, size=capacity, known=known, **filters), lambda proposal: proposal.entry,
            )
            changed |= updated
            totals = counts
            if totals is None or changed:
                totals = org.view_totals(conn, active_tag=filters["active_tag"], content_tag=filters["content_tag"],
                                         image_types=filters["image_types"], person_id=filters["person_id"],
                                         group_id=filters["group_id"], face_filter=filters["face_filter"])
            invalid = set(picked) - org.selection_in_filter(conn, picked, **filters)
            return (rows, total, position), totals, current, changed, invalid

        def ready(result):
            if result is None:
                self.idle.emit()
                return
            page, counts, current, changed, invalid = result
            if not self.closed and token == self.generation:
                self.grid.forget(invalid)
                if self.current and self.current.entry.id == anchor:
                    if current is None:
                        self._back()
                    else:
                        if current.entry != self.current.entry:
                            self.viewer.open_entry(current.entry, proposals=current.candidates if self.anime_enabled else ())
                        elif current.candidates != self.current.candidates:
                            self.viewer.set_proposals(current.candidates if self.anime_enabled else ())
                        self.current = current
                self._results(page, counts, capacity, incremental=affected is not None)
                self._querying = False
                self._sync_filter_selection()
                self._sync_activity()
            if changed and not self.closed:
                self.availability_changed.emit(True)
            self.idle.emit()

        def failed(message):
            if not self.closed and token == self.generation:
                self._querying = False
                self._sync_activity()
                self.grid.clear()
                self.grid.setEnabled(True)
                self._filter_total = 0
                self._sync_filter_selection()
                self._error(message)
            self.idle.emit()

        submit(self.pool, lambda: self._db(work), ready, failed)

    def _results(self, page, counts, capacity, *, incremental=False):
        rows, total, self.index = page
        self._filter_total = total
        self._displayed_size = capacity
        visible, identified, review, unknown, approved = counts
        self.counts = counts
        art = self.system == "art" and not self.pending_types.isChecked()
        if art:
            label = "pendiente de mover" if visible == 1 else "pendientes de mover"
            summary = f"{visible:,} {label}"
        else:
            label = "resultado" if total == 1 else "resultados"
            summary = f"{total:,} {label}"
        summary += f" · {identified:,} identificadas · {review:,} requieren confirmación · {unknown:,} sin identificar"
        if self.anime_enabled:
            summary += f" · {approved:,} aprobadas para mover"
        if art and (self.active_tag is not None or self.content_tag is not None or self.state_filter.currentData() is not None):
            summary += f" · {total:,} con los filtros activos"
        self.summary.setText(summary.replace(",", "."))
        pages = max(1, (total + capacity - 1) // capacity)
        self._last_page_index = pages - 1
        self.pager.update_pages(self.index, pages)
        self.pager.setEnabled(True)
        self.approve.setEnabled(self.anime_enabled and bool(approved))
        self.grid.set_entries(rows, lambda proposal: proposal.entry, self._describe, incremental=incremental)

    def _describe(self, proposal, work=None):
        lines = [str(proposal.entry.path), " · ".join(proposal.entry.display_labels)]
        lines.append(org.STATE_LABELS[proposal.state])
        if not self.anime_enabled or proposal.entry.image_type == REAL_LIFE:
            return "\n".join(lines)
        if proposal.anime:
            lines.append(f"Franquicia propuesta · {proposal.anime.name}")
        if work:
            lines.append(f"Obra detectada · {work}")
        if proposal.candidates:
            options = [OrganizationPane._candidate_label(candidate) for candidate in proposal.candidates]
            lines.append("Candidatas · " + ", ".join(options))
        if proposal.crossover:
            lines.append("Posible crossover")
        if proposal.destination:
            lines.append(f"Destino · {proposal.destination}")
        if proposal.issue:
            lines.append(proposal.issue)
        if proposal.excluded or proposal.approved:
            lines.append("Excluida" if proposal.excluded else "Aprobada para vista previa")
        return "\n".join(lines)

    @staticmethod
    def _candidate_label(candidate):
        if candidate.score is None:
            return f"{candidate.name} · confirmada"
        return f"{candidate.name} ({candidate.score:.0%})".replace("%", " %")

    def _details(self):
        count = len(self._selected_ids())
        self.selection_count.setText("1 seleccionada" if count == 1 else f"{count} seleccionadas")
        self.manual_move.setEnabled(self.grid.isEnabled() and bool(count))
        self._sync_filter_selection()
        visible = self.grid.focused_payload(on_page=True)
        proposals = visible.candidates if visible and self.anime_enabled else ()
        self.label_bar.set_entry(visible.entry if visible else None, proposals)
        focus = self.current or self.grid.focused_payload()
        if focus:
            work = None
            if self.anime_enabled and self.detail.isVisible():
                try:
                    work = self._db(lambda conn: org.specific_work(conn, focus))
                except (OSError, SqlError):
                    pass
            self.detail.setPlainText(self._describe(focus, work))
        else:
            self.detail.clear()

    def _queue_candidate_filter(self, candidate):
        # Applying a filter rebuilds the candidate widgets after the mouse event has finished.
        QTimer.singleShot(0, self, lambda: self._filter_candidate(candidate))

    def _filter_candidate(self, candidate):
        if self.closed:
            return
        try:
            series = self._db(lambda conn: org.candidate_series(conn, candidate.key))
        except (SqlError, OSError, ValueError) as error:
            self._error(f"No se pudo activar la etiqueta. {error}")
            return
        if series:
            selected = self.active_tag
            self._set_active_tag(None if selected and selected.id == series.id else series)

    def _assign_candidate(self, candidate):
        series = self._db(lambda conn: org.candidate_series(conn, candidate.key))
        if series is None:
            series = self._choose(candidate.name)
        if series:
            self._assign(series=series, from_candidate=True)

    def _choose(self, initial="", *, manage=False):
        if not self.can_edit():
            self._error("Espera a que termine la operación activa.")
            return None
        dialog = SeriesDialog(self.paths.database, self, initial=initial, manage=manage)
        return dialog.series if dialog.exec() == ACCEPTED else None

    def _manage(self):
        if self._choose(manage=True):
            self._analyze()

    def _franchises(self):
        if self.writing or not self.can_edit():
            self._error("Espera a que termine la operación activa.")
            return
        try:
            dialog = FranchiseDialog(self.paths.database, self, expanded=self._expanded_franchises)
        except (OSError, SqlError, ValueError) as error:
            self._error(str(error))
            return
        try:
            dialog.exec()
            if dialog.changed:
                self.status.setText("Relaciones guardadas. Puedes reevaluar las propuestas de Organizar cuando lo decidas.")
        finally:
            dialog.deleteLater()

    def _load_drop_targets(self):
        if not self.drop_panel.isVisible() or self.closed:
            return
        text = self.drop_search.text()
        rows = self._db(lambda conn: org.search_series(conn, text))
        self.drop_list.clear()
        for series in rows:
            item = QListWidgetItem(series.name)
            item.setData(USER, series)
            item.setToolTip(series.folder)
            self.drop_list.addItem(item)

    def _selected_ids(self):
        return (self.current.entry.id,) if self.current is not None else tuple(self.grid.selected)

    def _proposals(self, *, include_viewer=True):
        if include_viewer and self.current is not None:
            return (self.current,)
        selected = self.grid.selected
        if any(proposal is None for proposal in selected.values()):
            return self._db(lambda conn: org.selected_proposals(conn, tuple(selected), **self._filters()))
        return tuple(selected.values())

    def selected_entries(self):
        return tuple(proposal.entry for proposal in self._proposals(include_viewer=False))

    def _queue_label_assignment(self, origin, tag_id):
        try:
            entries = self.selected_entries()
        except (SqlError, OSError, ValueError) as error:
            self._error(str(error))
            return
        if not entries and self.current is not None:
            entries = (self.current.entry,)
        # Capture the selection now and defer the write past the button's release event.
        QTimer.singleShot(0, self, lambda: self._assign_label((origin, tag_id), entries))

    def _assign_label(self, origin, entries):
        if self.closed:
            return
        if not self.anime_enabled:
            self._error("Para asignar anime, usa la vista Arte digital de Organizar.")
            return
        if self.writing or not self.can_edit():
            self._error("Espera a que termine la operación activa.")
            return
        if not entries:
            self._error("Selecciona las imágenes que quieres asignar.")
            return
        try:
            def inspect(conn):
                series = org.series_for_image_label(conn, *origin)
                compatible, excluded = org.split_anime_selection(conn, entries)
                conflicts = org.label_assignment_conflicts(conn, compatible, series) if compatible else ()
                return org.LabelAssignment(origin, compatible, series, conflicts, excluded)

            proposal = self._db(inspect)
        except (SqlError, OSError, ValueError) as error:
            self._error(str(error))
            return
        if not proposal.entries:
            self._error(f"{proposal.excluded_photos} imágenes de Vida real excluidas. Selecciona imágenes compatibles.")
            return
        self._apply(proposal=proposal)

    def _assign(self, _=False, *, series=None, entries=None, from_candidate=False):
        try:
            proposals = self._proposals() if entries is None or series is None else ()
        except (SqlError, OSError, ValueError) as error:
            self._error(str(error))
            return
        if entries is None:
            entries = tuple(proposal.entry for proposal in proposals)
        if not entries:
            self._error("Selecciona las imágenes que quieres asignar.")
            return
        if series is None:
            initial = proposals[0].anime.name if len(proposals) == 1 and proposals[0].anime else ""
            series = self._choose(initial)
        if series is None:
            return
        if (not from_candidate or len(entries) > 1) and QMessageBox.question(
            self, "Confirmar anime", f"¿Asignar {series.name} a {len(entries)} imágenes y preparar su movimiento?",
            YES | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != YES:
            return

        def ready(_):
            self.status.setText(f"{len(entries)} imágenes confirmadas como {series.name}.")
            self.labels_changed.emit()
            if (self.state_filter.currentData() in (org.REVIEW, org.UNKNOWN) and self.current
                    and any(e.id == self.current.entry.id for e in entries)):
                self._navigate(True, after_assignment=True)
            self.refresh()

        def failed(message):
            self._error(message)
            self.availability_changed.emit(True)

        self._write(lambda conn: org.assign(conn, entries, series), ready, failed=failed)

    def _undo_classification(self):
        if QMessageBox.question(
            self, "Deshacer clasificación", "¿Revertir la última asignación confirmada de anime?",
            YES | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != YES:
            return

        def ready(count):
            self.status.setText(f"Clasificación revertida para {count} imágenes.")
            self.labels_changed.emit()
            self.refresh()

        self._write(org.undo_classification, ready)

    def _approve_filter(self):
        root = self._selected_root()
        if root is None:
            return
        filters = self._filters()

        def confirm(count):
            if not count:
                self.status.setText("El filtro no contiene identificadas pendientes de aprobación.")
                return
            if QMessageBox.question(
                self, "Aprobar identificadas del filtro",
                f"¿Preparar el movimiento de {count} imágenes identificadas hacia {root}?",
                YES | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            ) == YES:
                self._write(lambda conn: org.bulk_approval(conn, root, apply=True, **filters), prepared)

        def prepared(count):
            self.status.setText(f"{count} imágenes aprobadas. Revisa el destino en la vista previa.")
            self.refresh()

        self._write(lambda conn: org.bulk_approval(conn, root, **filters), confirm)

    def _selected_root(self):
        target = self._db(storage.destination_location)
        if target is None:
            self._error("Configura una carpeta de destino en Ubicaciones.")
            return None
        if target.status != "available" and not target.create_on_move:
            self._error(f"{storage.STATUS[target.status]} · {target.path}")
            return None
        return target.path

    def _move_selected(self):
        ids = self._selected_ids()
        if not ids:
            return
        if len(ids) > MOVEMENT_LIMIT:
            self._error(f"Hay {len(ids)} imágenes seleccionadas. Elige hasta {MOVEMENT_LIMIT} por movimiento.")
            return
        try:
            proposals = self._proposals()
            if all(proposal.entry.image_type == REAL_LIFE for proposal in proposals):
                target = self._db(lambda conn: storage.destination_location(conn, REAL_LIFE))
                if target is not None and target.status == "available":
                    self.actions.move(ids, preferred=target.path)
                    return
        except (SqlError, OSError, ValueError) as error:
            self._error(str(error))
            return
        self.actions.move(ids)

    def _assignment_approved(self, proposal):
        message = f"{len(proposal.entries)} propuestas aprobadas para {proposal.series.name}."
        if proposal.excluded_photos:
            message += f" · {proposal.excluded_photos} imágenes de Vida real excluidas"
        self.status.setText(message)
        self.labels_changed.emit()
        if self.viewer.entry is not None:
            self.viewer.editor.set_entry(self.viewer.entry)
        self.refresh()

    def _apply(self, *, proposal=None):
        if not self.can_edit():
            self._error("Espera a que termine la operación activa.")
            return
        root = self._selected_root()
        if root is not None:
            if proposal is not None:
                self.actions.organize(root, proposal=proposal, approved=self._assignment_approved)
            else:
                self.status.setText(f"La vista previa admite hasta {MOVEMENT_LIMIT} imágenes aprobadas por lote.")
                self.actions.organize(root)

    def _open(self, proposal):
        self.recycling_view = False
        self.navigation += 1
        self.current = proposal
        self.stack.setCurrentIndex(1)
        self.viewer.open_entry(proposal.entry, proposals=proposal.candidates if self.anime_enabled else ())
        self.viewer.setFocus()
        self._details()

    def _show_characters(self, entry, labels):
        if self.current and self.current.entry.id == entry.id and self.anime_enabled and self.current.state != org.IDENTIFIED:
            characters = sorted({org.anime_name(label.name) for label in labels if label.kind == "character"})
            self.status.setText("Personajes etiquetados · " + ", ".join(characters[:8]) if characters else "")

    def _back(self):
        self.recycling_view = False
        self.navigation += 1
        self.current = None
        self.viewer.release()
        self.stack.setCurrentIndex(0)
        self.grid.setFocus()
        self._details()

    def _navigate(self, forward, *, after_assignment=False, after_recycle=False):
        if self.recycling_view and not after_recycle:
            return
        anchor = self.current
        if anchor is None:
            row = self.grid.currentRow() + (1 if forward else -1)
            if item := self.grid.item(max(0, row)):
                self.grid.setCurrentItem(item)
            elif forward and self.next_page.isEnabled():
                self.refresh(self.index + 1, reuse_counts=True)
            return
        self.navigation += 1
        token = self.navigation
        filters = self._filters()

        def lookup(conn):
            root = storage.destination(conn)
            def adjacent(direction):
                return storage.checked_neighbor(
                    conn, lambda candidate: org.neighbor(conn, (candidate or anchor).entry.id, direction, root, **filters),
                    lambda proposal: proposal.entry, limit=None if after_recycle else 72,
                )

            proposal, changed = adjacent(forward)
            if after_recycle and proposal is None:
                proposal, updated = adjacent(False)
                changed |= updated
            return proposal, changed

        def ready(result, error=None):
            proposal, changed = result
            if not self.closed and token == self.navigation:
                if proposal:
                    self._open(proposal)
                elif after_assignment or after_recycle:
                    self._back()
                else:
                    self.status.setText("No hay otra imagen en esa dirección.")
                if error:
                    self._error(error)
            if after_recycle and not self.closed and not self.recycling_view and self.isVisible():
                self.refresh(affected={anchor.entry.id})
            if changed and not self.closed:
                self.availability_changed.emit(not after_recycle)
            self.idle.emit()

        def failed(error):
            if after_recycle:
                ready((None, False), error)
            else:
                self._error(error)

        submit(self.pool, lambda: self._db(lookup), ready, failed)

    def _viewer_tags_changed(self):
        self.labels_changed.emit()
        self.status.setText("Actualiza el análisis para incorporar los cambios de etiquetas.")
        self.refresh()

    def _grid_menu(self, point):
        item = self.grid.itemAt(point)
        if self.grid.isEnabled() and item:
            self._show_menu(item.data(USER), self.grid.viewport().mapToGlobal(point))

    def _menu(self, point):
        if self.current:
            self._show_menu(self.current, point)

    def _show_menu(self, proposal, point):
        selected = self._selected_ids()
        menu = self.context_menu(
            proposal.entry, ids=selected if proposal.entry.id in selected else (proposal.entry.id,),
            opener=lambda: self._open(proposal),
        )
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(point)

    def files_changed(self, ids, *, recycled=False):
        self.grid.forget(ids)
        if self.current and self.current.entry.id in ids:
            if recycled:
                self.generation += 1
                self.recycling_view = True
                self._navigate(True, after_recycle=True)
                return
            self._back()
        if self.isVisible():
            self.refresh(affected=ids)
