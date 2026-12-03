from contextlib import closing
from dataclasses import replace
from sqlite3 import Error as SqlError

from PySide6.QtCore import QSignalBlocker, QSize, QStringListModel, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QCompleter, QFrame, QHBoxLayout,
    QLabel, QLineEdit, QMenu, QMessageBox,
    QListWidget, QListWidgetItem, QPushButton, QStackedWidget,
    QVBoxLayout, QWidget,
)

from .background import TaskPool, submit
from .content_rating import CONTENT_FILTERS
from .database import connect
from .face_review_ui import PersonFilter
from .image_io import ThumbnailCache
from .image_types import PROFILE_TYPES, TYPE_LABELS, UNCLASSIFIED, change_type, set_image_type, undo_type_change
from .library import (
    MAX_SEARCH_TAGS, PAGE_SIZE, Page, Query, image_in_query, neighbor, ordered_count, page, popular_labels,
    search_key, search_tokens, suggestions,
)
from .library_widgets import GridFooter, ImageLabelBar, PageNavigator, SearchChips, ThumbnailSizes, TileGrid, tag_button
from .locations import checked_neighbor, checked_page, verify_entries, visible_selection
from .people_strip import PeopleStrip
from .profiles import PROFILES
from .viewer import Viewer
from .win_actions import reveal_in_explorer


class LibraryPane(QWidget):
    availability_changed = Signal(bool)
    image_types_changed = Signal()
    profile_requested = Signal(str)
    person_review_requested = Signal(int)
    person_assignment_requested = Signal(int, object)
    review_images_requested = Signal(object)

    def __init__(self, paths, *, open_locations, sizes=None, profile="art"):
        super().__init__()
        self.paths = paths
        self.open_locations = open_locations
        self.profile = profile
        self.can_classify = lambda: True
        self.query = Query(location="destination", image_types=PROFILE_TYPES[profile])
        self.view_query = self.query
        self.page_index = 0
        self.history = [(self.query, 0)]
        self.history_index = 0
        self.sizes = sizes or ThumbnailSizes(paths, self)
        self.file_actions = None
        self._popular_buttons = {}
        self._generation = 0
        self._view_generation = 0
        self._loading = False
        self._navigating = False
        self._closed = False
        self._dirty = True
        self._popular_dirty = True
        self._counts_dirty = True
        self._counts_generation = 0
        self._page_size = self._displayed_size = None
        self._query_pool = TaskPool(self)
        self._query_pool.setMaxThreadCount(2)
        self._view_pool = TaskPool(self)
        self._view_pool.setMaxThreadCount(1)
        self.cache = ThumbnailCache(paths.thumbnails)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.stack = QStackedWidget()
        self.stack.addWidget(self._grid_page())
        self.viewer = Viewer(paths.database, self._view_pool, content_rating=True, selected_ids=self.grid.selected.keys)
        self.viewer.back.connect(self._back)
        self.viewer.move.connect(self._move)
        self.viewer.tags_changed.connect(self.modified)
        self.viewer.search_tag.connect(self.add_search_tag)
        self.viewer.label_bar.filter_requested.connect(self.add_search_tag)
        self.viewer.label_bar.person_requested.connect(self.show_person_photos)
        self.viewer.label_bar.person_context_requested.connect(self._person_menu)
        self.viewer.label_bar.type_requested.connect(self.quick_type)
        self.viewer.label_bar.type_batch_requested.connect(self.classify_types)
        self.viewer.remove_search_tag.connect(self._remove_search_tag)
        self.viewer.context_at.connect(self._viewer_menu)
        self.stack.addWidget(self.viewer)
        self._render_search()
        layout.addWidget(self.stack)

    def _grid_page(self):
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(12, 11, 12, 10)
        layout.setSpacing(9)
        self.destination_notice = QWidget()
        notice = QHBoxLayout(self.destination_notice)
        notice.setContentsMargins(0, 0, 0, 0)
        message = QLabel("Selecciona una carpeta de destino en Ubicaciones para ver tus imágenes ordenadas.")
        message.setWordWrap(True)
        notice.addWidget(message, 1)
        locations = QPushButton("Abrir Ubicaciones")
        locations.setToolTip("Abre la configuración de carpetas de origen y destino.")
        locations.clicked.connect(self.open_locations)
        notice.addWidget(locations)
        layout.addWidget(self.destination_notice)
        search_bar = QHBoxLayout()
        profile_label = QLabel("Perfil")
        self.profile_selector = QComboBox()
        self.profile_selector.setAccessibleName("Perfil")
        self.profile_selector.setToolTip("Cambia el perfil activo y su tema.")
        for key, (title, _) in PROFILES.items():
            self.profile_selector.addItem(title, key)
        self.profile_selector.setCurrentIndex(self.profile_selector.findData(self.profile))
        self.profile_selector.currentIndexChanged.connect(
            lambda: self.profile_requested.emit(self.profile_selector.currentData()))
        profile_label.setBuddy(self.profile_selector)
        search_bar.addWidget(profile_label)
        search_bar.addWidget(self.profile_selector)
        self.history_back = QPushButton("←")
        self.history_next = QPushButton("→")
        self.history_back.setToolTip("Búsqueda anterior")
        self.history_next.setToolTip("Búsqueda siguiente")
        self.history_back.clicked.connect(lambda: self._history_move(-1))
        self.history_next.clicked.connect(lambda: self._history_move(1))
        search_bar.addWidget(self.history_back)
        search_bar.addWidget(self.history_next)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Buscar etiquetas  ·  naruto blue_eyes -sakura_haruno")
        self.search.setAccessibleName("Buscar por etiquetas")
        self.search.setMaxLength(1200)
        search_button = QPushButton("Buscar")
        search_button.setToolTip("Aplica la búsqueda por etiquetas. También puedes pulsar Entrar.")
        search_button.setObjectName("primary")
        search_button.clicked.connect(self.apply_filters)
        self.search.returnPressed.connect(self.apply_filters)
        search_bar.addWidget(self.search, 1)
        search_bar.addWidget(search_button)
        search_bar.addWidget(QLabel("Contenido"))
        self.content_filter = QComboBox()
        self.content_filter.setToolTip("Limita los resultados a SFW, NSFW o imágenes sin clasificar.")
        self.content_filter.setAccessibleName("Filtro de contenido")
        for value, title in CONTENT_FILTERS.items():
            self.content_filter.addItem(title, value)
        self.content_filter.currentIndexChanged.connect(self.apply_filters)
        search_bar.addWidget(self.content_filter)
        layout.addLayout(search_bar)
        self.people_filter = PersonFilter(self.paths.database)
        self.people_filter.requested.connect(self.filter_person)
        search_bar.addWidget(self.people_filter)
        self.chips = SearchChips()
        self.chips.removed.connect(self._remove_search_tag)
        layout.addWidget(self.chips)
        self.search_notice = QLabel()
        self.search_notice.setProperty("muted", True)
        self.search_notice.hide()
        layout.addWidget(self.search_notice)

        self.completions = QStringListModel(self)
        self.completer = QCompleter(self.completions, self)
        self.completer.setCompletionMode(QCompleter.CompletionMode.UnfilteredPopupCompletion)
        self.completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.search.setCompleter(self.completer)
        self.complete_timer = QTimer(self)
        self.complete_timer.setSingleShot(True)
        self.complete_timer.setInterval(180)
        self.complete_timer.timeout.connect(self._suggest)
        self.search.textEdited.connect(self._typed_search)
        self.completer.activated[str].connect(self._complete_search)

        columns = QHBoxLayout()
        filters = QFrame()
        filters.setObjectName("panel")
        filters.setFixedWidth(178)
        side = QVBoxLayout(filters)
        side.setContentsMargins(11, 10, 11, 10)
        side.addWidget(QLabel("Filtros"))
        self.sort = QComboBox()
        self.sort.setToolTip("Cambia el orden de las miniaturas y del recorrido del visor.")
        for title, mode in (
            ("Nombre", "name"), ("Fecha (recientes)", "date"),
            ("Resolución (mayor)", "resolution"), ("Tamaño (mayor)", "size"),
        ):
            self.sort.addItem(title, mode)
        self.sort.setAccessibleName("Orden de imágenes")
        side.addWidget(self.sort)
        self.format = QComboBox()
        self.format.setToolTip("Muestra únicamente imágenes del formato elegido.")
        self.format.setAccessibleName("Formato de imagen")
        self.format.addItem("Todos los formatos", "")
        for name in ("JPEG", "PNG", "WEBP", "GIF", "BMP", "TIFF", "ICO", "AVIF", "DIB"):
            self.format.addItem(name, name)
        side.addWidget(self.format)
        self.review_only = QCheckBox("Pendientes de revisión")
        self.review_only.setToolTip("Muestra imágenes marcadas para revisión o con predicciones inciertas.")
        side.addWidget(self.review_only)
        self.type_display = QComboBox()
        self.type_display.addItem("Solo este perfil", "profile")
        self.type_display.addItem("Ver todos los tipos", "all")
        self.type_display.addItem("Ver imágenes sin clasificar", "pending")
        self.type_display.setToolTip("Cambia qué imágenes se muestran en Biblioteca.")
        self.type_display.currentIndexChanged.connect(self._type_scope_changed)
        side.addWidget(self.type_display)
        self.type_scope_note = QLabel()
        self.type_scope_note.setWordWrap(True)
        self.type_scope_note.hide()
        side.addWidget(self.type_scope_note)
        self.sort.currentIndexChanged.connect(self.apply_filters)
        self.format.currentIndexChanged.connect(self.apply_filters)
        self.review_only.toggled.connect(self.apply_filters)
        side.addSpacing(8)
        side.addWidget(QLabel("Etiquetas frecuentes"))
        self.popular = QListWidget()
        self.popular.setToolTip("Pulsa una etiqueta para añadirla a la búsqueda")
        self.popular.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.popular.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        side.addWidget(self.popular, 1)
        self.hint = QLabel("anime: · personaje: · general: · estilo: · meta: · clasificacion:")
        self.hint.setWordWrap(True)
        self.hint.setProperty("muted", True)
        side.addWidget(self.hint)
        columns.addWidget(filters)

        results = QVBoxLayout()
        results.setSpacing(3)
        self.count = QLabel()
        self.count.setProperty("muted", True)
        self.catalog_count = QLabel("0 organizadas")
        toolbar = QHBoxLayout()
        toolbar.addWidget(self.catalog_count)
        toolbar.addWidget(self.count)
        toolbar.addStretch()
        self.select_page_button = QPushButton("Toda la página")
        self.select_page_button.setToolTip("Añade todas las miniaturas de esta página a la selección.")
        self.select_page_button.clicked.connect(self._select_page)
        self.clear_selection_button = QPushButton("Limpiar")
        self.clear_selection_button.setToolTip("Vacía la selección, incluidas las imágenes de otras páginas.")
        self.clear_selection_button.clicked.connect(self._clear_selection)
        self.selection_count = QLabel("0 seleccionadas")
        self.selection_count.setProperty("muted", True)
        self.move_selected = QPushButton("Mover")
        self.move_selected.setToolTip("Mueve las imágenes seleccionadas a la carpeta que elijas.")
        self.move_selected.clicked.connect(self._move_selection)
        self.label_tools = QPushButton("Etiquetas de selección")
        self.undo_button = QPushButton("Deshacer")
        self.undo_button.setToolTip("Revierte la última operación reversible cuando es posible.")
        self.undo_button.clicked.connect(self._undo_move)
        for control in (self.select_page_button, self.clear_selection_button,
                        self.selection_count, self.label_tools, self.move_selected, self.undo_button):
            toolbar.addWidget(control)
        results.addLayout(toolbar)
        self.grid = TileGrid(self.cache, self.sizes, drag=self.profile in ("real", "both"))
        self.people_strip = PeopleStrip(self.paths.database, self._query_pool, drag_source=self.grid)
        self.people_strip.requested.connect(self.filter_person)
        self.people_strip.review_requested.connect(self.person_review_requested.emit)
        self.people_strip.dropped.connect(self._assign_selection)
        results.addWidget(self.people_strip)
        self.grid.setAccessibleName("Resultados de la biblioteca")
        self.grid.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.grid.customContextMenuRequested.connect(self._grid_menu)
        self.grid.selection_changed.connect(self._sync_selection)
        self.grid.itemActivated.connect(self._open_item)
        self.grid.capacity_changed.connect(self._resize_page)
        results.addWidget(self.grid, 1)
        self.label_bar = ImageLabelBar(reserve_space=True, selected_ids=self.grid.selected.keys)
        self.label_bar.filter_requested.connect(self.add_search_tag)
        self.label_bar.person_requested.connect(self.filter_person)
        self.label_bar.person_context_requested.connect(self._person_menu)
        self.label_bar.type_requested.connect(self.quick_type)
        self.label_bar.type_batch_requested.connect(self.classify_types)
        results.addWidget(self.label_bar)
        self._sync_selection()
        self.thumbnail_size = self.sizes.controls()
        self.page_label = QLabel()
        self.first_page = QPushButton("«", accessibleName="Primera página", clicked=lambda: self.load_page(0))
        self.prior = QPushButton("‹", accessibleName="Página anterior", clicked=lambda: self.load_page(self.page_index - 1))
        self.following = QPushButton("›", accessibleName="Página siguiente", clicked=lambda: self.load_page(self.page_index + 1))
        self.last_page = QPushButton("»", accessibleName="Última página", clicked=lambda: self.load_page(self._last_page_index))
        for control in (self.first_page, self.prior, self.following, self.last_page):
            control.setToolTip(control.accessibleName())
            control.setProperty("compact", True)
        self.pager = PageNavigator(self.first_page, self.prior, self.page_label, self.following, self.last_page)
        self.pager.requested.connect(self.load_page)
        self.footer = GridFooter(self.thumbnail_size, self.pager)
        results.addWidget(self.footer)
        columns.addLayout(results, 1)
        layout.addLayout(columns, 1)
        return widget

    def _query(self, work):
        with closing(connect(self.paths.database)) as conn:
            return work(conn)

    def _suggest(self):
        text = self.search.text()
        if not self.search.hasFocus() or not text or text[-1].isspace():
            self.completer.popup().hide()
            return
        word = text.split()[-1]
        before = text[:-len(word)]

        def ready(matches):
            if not self._closed and self.search.hasFocus() and self.search.text() == text:
                self.completions.setStringList([before + value for value in matches])
                if matches:
                    self.completer.complete()
                else:
                    self.completer.popup().hide()

        submit(self._query_pool, lambda: self._query(lambda conn: suggestions(conn, word)), ready, lambda _: None)

    def _notice(self, message):
        self.search_notice.setText(message)
        self.search_notice.setVisible(bool(message))
        if message and self.stack.currentIndex() == 1:
            self.viewer.status.setText(message)

    def _typed_search(self, text):
        tokens = search_tokens(text)
        self._notice("")
        if len(tokens) > MAX_SEARCH_TAGS:
            self.search.setText(" ".join(tokens[:MAX_SEARCH_TAGS]) + " ")
            self._notice("Puedes usar hasta 10 etiquetas por búsqueda.")
            self.completer.popup().hide()
        else:
            self.complete_timer.start()

    def _complete_search(self, text):
        self.search.setText(text)
        self.apply_filters()

    def add_search_tag(self, tag):
        tokens = search_tokens(self.search.text())
        if search_key(tag) in {search_key(term) for term in tokens}:
            self.apply_filters()
            return
        if len(tokens) >= MAX_SEARCH_TAGS:
            self._notice("Puedes usar hasta 10 etiquetas por búsqueda.")
            self._render_search()
            return
        self.search.setText(" ".join((*tokens, tag)))
        self.apply_filters()

    def _remove_search_tag(self, tag):
        key = search_key(tag)
        self.search.setText(" ".join(term for term in search_tokens(self.query.text)
                                     if search_key(term) != key))
        self.apply_filters()

    def _render_search(self):
        tokens = search_tokens(self.query.text)
        active = {search_key(term) for term in tokens}
        self.people_filter.show_filter(None if self.people_strip.enabled_scope else self.query.person_id)
        self.people_strip.set_selected(self.query.person_id)
        self.chips.set_terms(tokens)
        self.viewer.search_chips.set_terms(tokens)
        self.viewer.editor.set_active_tags(active)
        for name, button in self._popular_buttons.items():
            button.setChecked(search_key(name) in active)
        self.history_back.setEnabled(self.history_index > 0)
        self.history_next.setEnabled(self.history_index < len(self.history) - 1)

    def _set_query(self, query, index):
        old_scope = (set(map(search_key, search_tokens(self.query.text))),
                     self.query.format, self.query.review_only, self.query.location, self.query.content,
                     self.query.person_id)
        new_scope = (set(map(search_key, search_tokens(query.text))),
                     query.format, query.review_only, query.location, query.content, query.person_id)
        self.query = query
        if old_scope != new_scope:
            self._clear_selection()
        if self.stack.currentIndex() == 1:
            self.view_query = query
            self._view_generation += 1
            self._navigating = False
            self.viewer.previous.setEnabled(True)
            self.viewer.next.setEnabled(True)
        self._render_search()
        self.load_page(index)

    def apply_filters(self, *_):
        self.complete_timer.stop()
        self.completer.popup().hide()
        tokens = search_tokens(self.search.text())
        message = "Puedes usar hasta 10 etiquetas por búsqueda." if len(tokens) > MAX_SEARCH_TAGS else ""
        # Retain a limit notice from text editing until the query field is edited again.
        if message or not self.search_notice.text():
            self._notice(message)
        text = " ".join(tokens[:MAX_SEARCH_TAGS])
        self.search.setText(text)
        query = Query(text, self.sort.currentData(), self.format.currentData(), self.review_only.isChecked(),
                      "destination", self.content_filter.currentData(), self.query.image_types, self.query.person_id)
        self._record_query(query)

    def show_person_photos(self, person_id):
        if self.stack.currentWidget() is self.viewer:
            self._back()
        self.filter_person(person_id)

    def filter_person(self, person_id):
        if person_id != self.query.person_id:
            self._record_query(replace(self.query, person_id=person_id))

    def _record_query(self, query):
        if query == self.query:
            self._render_search()
            return

        del self.history[self.history_index + 1:]
        self.history.append((query, 0))
        self.history = self.history[-40:]
        self.history_index = len(self.history) - 1
        self._set_query(query, 0)

    def _history_move(self, direction):
        index = self.history_index + direction
        if not 0 <= index < len(self.history):
            return
        self.history_index = index
        query, page_index = self.history[index]
        query = replace(query, image_types=self.query.image_types)
        self.search.setText(query.text)
        with (QSignalBlocker(self.sort), QSignalBlocker(self.format),
              QSignalBlocker(self.review_only), QSignalBlocker(self.content_filter)):
            self.sort.setCurrentIndex(self.sort.findData(query.sort))
            self.format.setCurrentIndex(self.format.findData(query.format))
            self.review_only.setChecked(query.review_only)
            self.content_filter.setCurrentIndex(self.content_filter.findData(query.content))
        self._notice("")
        self._set_query(query, page_index)

    def set_profile(self, profile):
        with QSignalBlocker(self.profile_selector):
            self.profile_selector.setCurrentIndex(self.profile_selector.findData(profile))
        if profile == self.profile:
            return
        self.profile = profile
        self.grid.set_drag_enabled(profile in ("real", "both"))
        self.people_strip.set_scope(profile in ("real", "both"))
        with QSignalBlocker(self.type_display):
            self.type_display.setCurrentIndex(self.type_display.findData("profile"))
        self._type_scope_changed()
        self._render_search()

    def _type_scope_changed(self):
        mode = self.type_display.currentData()
        note = {
            "all": "Incluye imágenes fuera del perfil.",
            "pending": "Revisión de imágenes sin tipo, fuera del filtro de perfil.",
        }.get(mode, "")
        self.type_scope_note.setText(note)
        self.type_scope_note.setVisible(bool(note))
        types = {"pending": (UNCLASSIFIED,), "all": ()}.get(mode, PROFILE_TYPES[self.profile])
        self.query = replace(self.query, image_types=types)
        self.view_query = replace(self.view_query, image_types=types)
        self.history = [(replace(query, image_types=types), 0) for query, _ in self.history]
        self.page_index = 0
        self.image_types_updated()

    def image_types_updated(self):
        self._generation += 1
        self._counts_generation += 1
        self._view_generation += 1
        self._navigating = False
        self._loading = True
        self.grid.setEnabled(False)
        self.catalog_count.clear()
        self.count.clear()
        picked = self.selected_ids
        anchor = self.viewer.entry

        def lookup(conn):
            current = visible_selection(conn, tuple(picked), "destination", image_types=self.query.image_types)
            viewed = image_in_query(conn, self.view_query, anchor.id) if anchor else None
            return current, viewed

        try:
            current, viewed = self._query(lookup)
        except (OSError, SqlError) as error:
            current, viewed = set(), None
            self._notice(f"No se pudo comprobar el tipo de las imágenes. {error}")
        self.grid.forget(picked - current)
        self._sync_selection()
        self.modified()
        if anchor:
            if viewed is None:
                self._back()
            else:
                self.viewer.previous.setEnabled(True)
                self.viewer.next.setEnabled(True)
                if viewed != anchor:
                    self.viewer.open_entry(viewed)

    def showEvent(self, event):
        super().showEvent(event)
        self._dirty = True
        self.refresh_if_visible()

    def refresh_if_visible(self):
        if self._closed or not self.isVisible() or self.stack.currentIndex() == 1:
            return
        if self._dirty:
            self.load_page(self.page_index)
        if self._counts_dirty:
            self._counts_dirty = False
            self._counts_generation += 1
            counts_token = self._counts_generation
            types = self.query.image_types
            submit(self._query_pool, lambda: self._query(lambda conn: ordered_count(conn, types)),
                   lambda counts: self._show_counts(counts_token, counts), lambda _: None)
        if self._popular_dirty:
            self._popular_dirty = False
            types = self.query.image_types
            submit(self._query_pool, lambda: self._query(lambda conn: popular_labels(conn, image_types=types)),
                   lambda labels: self._show_popular(labels) if types == self.query.image_types else None, lambda _: None)

    def _show_counts(self, token, counts):
        if self._closed or token != self._counts_generation:
            return
        label = "organizada" if counts == 1 else "organizadas"
        self.catalog_count.setText(f"{counts:,} {label}".replace(",", "."))

    def locations_changed(self, has_destination):
        if self._closed:
            return
        self.destination_notice.setVisible(not has_destination)
        self.people_strip.set_scope(self.profile in ("real", "both"))
        picked = tuple(self.grid.selected)
        if picked:
            types = self.query.image_types
            submit(self._query_pool, lambda: self._query(
                lambda conn: visible_selection(conn, picked, "destination", image_types=types),
            ), lambda current: self.grid.forget(set(picked) - current) if types == self.query.image_types else None,
                   lambda _: None)
        self._counts_dirty = True
        if self.viewer.entry is not None:
            anchor, query = self.viewer.entry, self.view_query
            self._view_generation += 1
            token = self._view_generation

            def updated(entry):
                if not self._closed and token == self._view_generation:
                    self._navigating = False
                    self.viewer.previous.setEnabled(True)
                    self.viewer.next.setEnabled(True)
                    if entry is None:
                        self._back()
                    elif entry != anchor:
                        self.viewer.open_entry(entry)

            def lookup(conn):
                entry = image_in_query(conn, query, anchor.id)
                if entry is None:
                    return None, False
                invalid, changed = verify_entries(conn, (entry,))
                return (None if invalid else entry), changed

            def available(result):
                entry, changed = result
                updated(entry)
                if changed:
                    self.availability_changed.emit(True)

            submit(self._query_pool, lambda: self._query(lookup), available, lambda _: updated(None))
        self.modified()

    def _show_popular(self, labels):
        if not self._closed:
            self.popular.clear()
            self._popular_buttons.clear()
            for name in labels:
                item = QListWidgetItem()
                button = tag_button(name if len(name) <= 21 else name[:19] + "…")
                button.setToolTip(name)
                button.setCheckable(True)
                button.clicked.connect(lambda _, value=name: self.add_search_tag(value))
                item.setSizeHint(QSize(0, 30))
                self.popular.addItem(item)
                self.popular.setItemWidget(item, button)
                self._popular_buttons[name] = button
            self._render_search()

    def modified(self):
        self._dirty = True
        self._popular_dirty = True
        self._counts_dirty = True
        self.refresh_if_visible()

    def _resize_page(self, capacity):
        if self._closed or capacity == self._page_size:
            return
        index = self.grid.page_for_capacity(self.page_index, self._displayed_size or capacity, capacity)
        self._page_size = capacity
        if self.stack.currentWidget() is self.viewer or not self.isVisible():
            self.page_index = index
            self._dirty = True
        else:
            self.load_page(index)

    def load_page(self, index):
        if self._closed:
            return
        if self._page_size is None:
            self._page_size = self.grid.visible_capacity() if self.grid.isVisible() else PAGE_SIZE
        capacity = self._page_size
        self._dirty = False
        self._loading = True
        self._generation += 1
        self.grid.cancel_thumbnails()
        token, query = self._generation, self.query
        self.count.setText("Buscando imágenes…")
        self.grid.setEnabled(False)
        self._sync_selection()
        self.pager.setEnabled(False)
        picked = tuple(self.grid.selected)

        def load(conn):
            def fetch():
                result = page(conn, query, index, capacity)
                return result.rows, result.total, result.index

            rows, total, current, changed = checked_page(conn, fetch, lambda entry: entry)
            compatible = visible_selection(conn, picked, "destination", image_types=query.image_types)
            return Page(rows, total, current), changed, set(picked) - compatible

        def ready(payload):
            result, changed, invalid = payload
            if not self._closed and token == self._generation:
                self.grid.forget(invalid)
                self._show_page(token, result, capacity)
            if changed and not self._closed:
                self.availability_changed.emit(True)

        submit(self._query_pool, lambda: self._query(load), ready, lambda error: self._page_error(token, error))

    def _show_page(self, token, result, capacity):
        if self._closed or token != self._generation:
            return
        self._loading = False
        self.page_index = result.index
        self._displayed_size = capacity
        self.history[self.history_index] = (self.query, result.index)
        if result.total == 1:
            self.count.setText("1 resultado")
        elif result.total:
            self.count.setText(f"{result.total:,} resultados".replace(",", "."))
        else:
            self.count.setText("Sin resultados")
        pages = max(1, (result.total + capacity - 1) // capacity)
        self._last_page_index = pages - 1
        self.pager.update_pages(result.index, pages)
        self.pager.setEnabled(True)
        self.grid.set_entries(
            result.rows, lambda entry: entry,
            lambda entry: f"{entry.path}\n" + " · ".join(entry.display_labels),
        )
    def _page_error(self, token, error):
        if not self._closed and token == self._generation:
            self._loading = False
            self.grid.clear()
            self._sync_selection()
            self.count.setText(f"No se pudo consultar la biblioteca. {error}")

    def _open_item(self, item):
        if self._loading:
            return
        entry = item.data(Qt.ItemDataRole.UserRole)
        if entry is not None:
            self._open_entry(entry)

    def _open_entry(self, entry):
        self._view_generation += 1
        self.view_query = self.query
        self.stack.setCurrentIndex(1)
        self.viewer.open_entry(entry)
        self.viewer.setFocus()

    def attach_file_actions(self, actions):
        self.file_actions = actions
        self._sync_selection()

    @property
    def selected_ids(self):
        return set(self.grid.selected)

    @property
    def selection_anchor(self):
        return self.grid.anchor

    def _select_page(self):
        if not self._loading:
            self.grid.select_page()

    def _clear_selection(self):
        self.grid.clear_picks()
    def _sync_selection(self):
        self.label_bar.set_entry(self.grid.focused_payload(on_page=True))
        count = len(self.selected_ids)
        self.selection_count.setText("1 seleccionada" if count == 1 else f"{count} seleccionadas")
        self.select_page_button.setEnabled(not self._loading and self.grid.count() > 0)
        self.clear_selection_button.setEnabled(bool(self.selected_ids))
        self.move_selected.setEnabled(not self._loading and bool(self.selected_ids) and self.file_actions is not None)
        self.undo_button.setEnabled(self.file_actions is not None)

    def _move_selection(self):
        if not self._loading and self.file_actions is not None and self.selected_ids:
            self.file_actions.move(tuple(sorted(self.selected_ids)))

    def _undo_move(self):
        if self.file_actions is not None:
            self.file_actions.undo_latest()

    def _grid_menu(self, point):
        item = self.grid.itemAt(point)
        if not self._loading and item:
            self._context_menu(item.data(Qt.ItemDataRole.UserRole), self.grid.viewport().mapToGlobal(point))

    def _viewer_menu(self, point):
        if self.viewer.entry is not None:
            self._context_menu(self.viewer.entry, point)

    def _context_menu(self, entry, global_point):
        menu = self._build_context_menu(entry)
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(global_point)

    def _build_context_menu(self, entry, *, ids=None, opener=None):
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        open_image = menu.addAction("Abrir imagen")
        open_image.setToolTip("Abre la imagen en el visor. También puedes hacer doble clic.")
        reveal = menu.addAction("Ir a carpeta de origen")
        reveal.setToolTip("Abre el Explorador de Windows y señala el archivo.")
        reveal.setEnabled(entry.availability == "available")
        copy = menu.addAction("Copiar ruta")
        copy.setToolTip("Copia la ruta completa al portapapeles.")
        menu.addSeparator()
        move = menu.addAction("Mover a carpeta…")
        move.setToolTip("Elige una carpeta para mover las imágenes seleccionadas.")
        trash = menu.addAction("Eliminar (Papelera)…")
        trash.setToolTip("Confirma el envío a la Papelera. Supr envía directamente.")
        move.setEnabled(self.file_actions is not None)
        trash.setEnabled(self.file_actions is not None)
        if ids is None:
            ids = tuple(sorted(self.selected_ids)) if entry.id in self.selected_ids else (entry.id,)
        if self.profile != "art":
            menu.addAction("Revisar rostros de la selección…", lambda: self.review_images_requested.emit(ids))
        type_menu = menu.addMenu("Tipo de imagen" if len(ids) == 1 else f"Tipo de {len(ids)} imágenes")
        type_menu.setEnabled(self.can_classify())
        for kind, title in TYPE_LABELS.items():
            classify = type_menu.addAction(title)
            if len(ids) == 1:
                classify.setCheckable(True)
                classify.setChecked(kind == entry.image_type)
            classify.triggered.connect(lambda _, value=kind: self.classify_types(ids, value))
        undo_type = type_menu.addAction("Deshacer último cambio de tipo…")
        undo_type.triggered.connect(self.undo_quick_type)
        open_image.triggered.connect(opener if opener is not None else lambda: self._open_entry(entry))
        copy.triggered.connect(lambda: QApplication.clipboard().setText(str(entry.path)))
        reveal.triggered.connect(lambda: self._reveal(entry.path))
        if self.file_actions is not None:
            move.triggered.connect(lambda: self.file_actions.move(ids))
            trash.triggered.connect(lambda: self.file_actions.recycle(ids))
        return menu

    def _assign_selection(self, person_id):
        if self.profile != "art" and self.selected_ids:
            ids = tuple(self.selected_ids)
            QTimer.singleShot(0, self, lambda: self.person_assignment_requested.emit(person_id, ids))

    def _person_menu(self, entry, person_id, point):
        if self.profile == "art":
            return
        ids = tuple(self.selected_ids) or (entry.id,)
        menu = QMenu(self)
        menu.addAction("Revisar persona…", lambda: self.person_review_requested.emit(person_id))
        menu.addAction("Asociar o reasignar selección…", lambda: self.person_assignment_requested.emit(person_id, ids))
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(point)

    def quick_type(self, entry, target):
        if not self.can_classify():
            return
        try:
            image_type, notices = self._query(lambda conn: change_type(conn, entry.id, entry.digest, entry.image_type, target))
        except (OSError, SqlError, ValueError) as error:
            self.window().statusBar().showMessage(str(error), 6500)
            return
        self.image_types_changed.emit()
        self.window().statusBar().showMessage(" · ".join((f"Tipo manual · {TYPE_LABELS[image_type]}", *notices)), 6500)

    def undo_quick_type(self):
        if not self.can_classify():
            return
        if QMessageBox.question(
            self, "Deshacer tipo visual", "¿Revertir el último cambio manual de tipo, incluidas todas sus imágenes?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        try:
            kind = self._query(undo_type_change)
        except (OSError, SqlError, ValueError) as error:
            self.window().statusBar().showMessage(str(error), 6500)
            return
        self.image_types_changed.emit()
        detail = f"{kind} imágenes" if isinstance(kind, int) else TYPE_LABELS[kind]
        self.window().statusBar().showMessage(f"Tipo visual restaurado · {detail}", 6500)

    def classify_types(self, ids, image_type):
        if not self.can_classify():
            return
        if len(ids) > 1:
            yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
            if QMessageBox.question(
                self, "Cambiar tipo de imagen",
                f"¿Asignar «{TYPE_LABELS[image_type]}» a las {len(ids)} imágenes seleccionadas?", yes | no, no,
            ) != yes or not self.can_classify():
                return
        try:
            count = self._query(lambda conn: set_image_type(conn, ids, image_type, record=True))
        except (OSError, SqlError, ValueError) as error:
            QMessageBox.warning(self, "Tipo de imagen", str(error))
            return
        self.image_types_changed.emit()
        self.window().statusBar().showMessage(f"Tipo actualizado · {TYPE_LABELS[image_type]} · {count}", 5000)

    def _reveal(self, path):
        try:
            reveal_in_explorer(path)
        except OSError as error:
            QMessageBox.warning(self, "Explorador", str(error))

    def files_changed(self, ids, *, recycled=False):
        if self._closed or not ids:
            return
        self.grid.forget(ids)
        anchor = self.viewer.entry
        if recycled:
            self._dirty = self._counts_dirty = True
            self.refresh_if_visible()
        else:
            self.modified()
        if anchor is None or anchor.id not in ids:
            return

        self._view_generation += 1
        token = self._view_generation
        query = self.view_query
        self._navigating = True
        self.viewer.previous.setEnabled(False)
        self.viewer.next.setEnabled(False)

        def lookup(conn):
            if not recycled:
                return (image_in_query(conn, query, anchor.id) or
                        neighbor(conn, query, anchor, True) or neighbor(conn, query, anchor, False)), False
            changed = False
            for forward in (True, False):
                entry, updated = checked_neighbor(
                    conn, lambda candidate: neighbor(conn, query, candidate or anchor, forward),
                    lambda candidate: candidate, limit=None,
                )
                changed |= updated
                if entry:
                    return entry, changed
            return None, changed

        def ready(result, error=None):
            entry, changed = result
            if self._closed or token != self._view_generation:
                return
            self._navigating = False
            self.viewer.previous.setEnabled(True)
            self.viewer.next.setEnabled(True)
            if entry is None:
                self._back()
                if error and recycled:
                    self.window().statusBar().showMessage(f"No se pudo actualizar el visor. {error}", 10000)
            else:
                self.viewer.open_entry(entry)
                self.viewer.setFocus()
            if changed:
                self.availability_changed.emit(not recycled)

        submit(self._query_pool, lambda: self._query(lookup), ready, lambda error: ready((None, False), error))

    def _back(self):
        self._view_generation += 1
        self.viewer.release()
        self._navigating = False
        self.viewer.previous.setEnabled(True)
        self.viewer.next.setEnabled(True)
        self.stack.setCurrentIndex(0)
        self.refresh_if_visible()
        self.grid.setFocus()

    def _move(self, forward):
        anchor = self.viewer.entry
        if self._navigating or anchor is None:
            return
        self._navigating = True
        query = self.view_query
        token = self._view_generation
        self.viewer.previous.setEnabled(False)
        self.viewer.next.setEnabled(False)

        def ready(payload):
            result, changed = payload
            if self._closed or token != self._view_generation or self.viewer.entry != anchor:
                return
            self._navigating = False
            self.viewer.previous.setEnabled(True)
            self.viewer.next.setEnabled(True)
            if result is None:
                self.viewer.status.setText("Fin de los resultados en esta dirección.")
            else:
                self.viewer.open_entry(result)
                self.viewer.setFocus()
            if changed:
                self.availability_changed.emit(True)

        def failed(message):
            ready((None, False))
            if not self._closed and token == self._view_generation and self.viewer.entry == anchor:
                self.viewer.status.setText(message)

        submit(
            self._query_pool, lambda: self._query(lambda conn: checked_neighbor(
                conn, lambda candidate: neighbor(conn, query, candidate or anchor, forward), lambda entry: entry,
            )), ready, failed,
        )

    def busy(self) -> bool:
        return self.grid.busy() or self.viewer.editor.busy() or any(pool.activeThreadCount() for pool in (self._query_pool, self._view_pool))

    def stop(self):
        self._closed = True
        self.people_strip.stop()
        self.complete_timer.stop()
        self.viewer.release()
        self._query_pool.clear()
        self.grid.cancel_thumbnails()
