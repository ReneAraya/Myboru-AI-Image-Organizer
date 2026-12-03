from PySide6.QtCore import QEvent, QItemSelectionModel, QMimeData, QModelIndex, QObject, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QDrag, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QFrame, QGridLayout, QHBoxLayout, QLabel, QListView, QListWidget,
    QLayout, QListWidgetItem, QMenu, QPushButton, QScrollArea, QSizePolicy, QStyle, QStyledItemDelegate, QToolButton, QWidget,
)

from .background import TaskPool, submit
from .image_types import TYPE_LABELS
from .style import THEME_COLORS
from .tagging import normalized_tag


SELECTED_ROLE = int(Qt.ItemDataRole.UserRole) + 1
TILE_MIME = "application/x-animelibrary-tiles"


def tag_button(text, parent=None):
    button = QPushButton(text, parent)
    button.setObjectName("tagButton")
    button.setToolTip(text)
    return button


class SearchChips(QScrollArea):
    removed = Signal(str)

    def __init__(self):
        super().__init__()
        self.setObjectName("searchChips")
        self.setWidgetResizable(True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumHeight(37)
        self.setMaximumHeight(43)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.container = QWidget()
        self.container.setObjectName("chipContainer")
        self.layout = QHBoxLayout(self.container)
        self.layout.setContentsMargins(1, 2, 1, 2)
        self.layout.setSpacing(5)
        self.setWidget(self.container)
        self.set_terms(())

    def set_terms(self, terms):
        while self.layout.count():
            item = self.layout.takeAt(0)
            if widget := item.widget():
                widget.deleteLater()
        for term in terms:
            text = term if len(term) <= 36 else term[:32] + "…"
            button = tag_button(text + "  ×", self.container)
            button.setObjectName("searchChip")
            button.setToolTip(f"Quitar {term}")
            button.setAccessibleName(f"Quitar etiqueta {term}")
            button.clicked.connect(lambda _, value=term: self.removed.emit(value))
            self.layout.addWidget(button)
        self.layout.addStretch(1)
        self.setVisible(bool(terms))



class AnimeLabelButton(QPushButton):
    assignment_requested = Signal()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            if self.rect().contains(event.position().toPoint()):
                self.assignment_requested.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)


class PersonLabelButton(QPushButton):
    context_requested = Signal(object)

    def contextMenuEvent(self, event):
        event.accept()
        self.context_requested.emit(event.globalPos())


class TypeBadge(QLabel):
    requested = Signal(str)
    batch_requested = Signal(object, str)

    def __init__(self, entry, selected_ids=None):
        super().__init__(TYPE_LABELS[entry.image_type])
        self.image_type = entry.image_type
        self.image_id = entry.id
        self.selected_ids = selected_ids
        self.setObjectName("imageTypeBadge")
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setAccessibleName(f"{self.text()} · Clic derecho para cambiar el tipo")

    def contextMenuEvent(self, event):
        event.accept()
        menu = QMenu(self)
        ids = tuple(self.selected_ids()) if self.selected_ids is not None else ()
        if len(ids) > 1 and self.image_id in ids:
            single = menu.addMenu("Cambiar solo esta imagen")
            batch = menu.addMenu(f"Cambiar las {len(ids)} imágenes seleccionadas")
            self._choices(single, self.requested.emit, current=self.image_type)
            self._choices(batch, lambda kind: self.batch_requested.emit(ids, kind))
        else:
            menu.addAction("Cambiar tipo de imagen").setEnabled(False)
            self._choices(menu, self.requested.emit, current=self.image_type)
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(event.globalPos())

    @staticmethod
    def _choices(menu, choose, *, current=None):
        for kind, title in TYPE_LABELS.items():
            action = menu.addAction(title)
            if current is not None:
                action.setCheckable(True)
                action.setChecked(kind == current)
                action.setEnabled(kind != current)
            action.triggered.connect(lambda _, value=kind: choose(value))


class ImageLabelBar(QScrollArea):
    filter_requested = Signal(str)
    person_requested = Signal(int)
    person_context_requested = Signal(object, int, object)
    type_requested = Signal(object, str)
    type_batch_requested = Signal(object, str)
    assignment_requested = Signal(object, int)
    proposal_requested = Signal(object)
    proposal_filter_requested = Signal(object)

    def __init__(self, *, reserve_space=False, anime_assignment=False, selected_ids=None):
        super().__init__()
        self.setAccessibleName("Etiquetas de la imagen")
        self.setObjectName("imageLabelBar")
        self.setWidgetResizable(True)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.horizontalScrollBar().setAccessibleName("Desplazar etiquetas")
        policy = self.sizePolicy()
        policy.setRetainSizeWhenHidden(reserve_space)
        self.setSizePolicy(policy)
        self.content = QWidget()
        self.content.setObjectName("imageLabelContent")
        self.row = QHBoxLayout(self.content)
        self.row.setContentsMargins(3, 1 if reserve_space else 2, 3, 1 if reserve_space else 2)
        self.row.setSpacing(6)
        self.setWidget(self.content)
        self.anime_assignment = anime_assignment
        self.selected_ids = selected_ids
        self._presentation = (None, (), 0, (), (), "", ())
        self._sample_chip = tag_button("Etiqueta", self)
        self._sample_chip.hide()
        self._fit_height()
        self.hide()

    def _fit_height(self):
        if not hasattr(self, "_sample_chip"):
            return
        margins = self.row.contentsMargins()
        height = self._sample_chip.sizeHint().height() + margins.top() + margins.bottom()
        self.setFixedHeight(height + self.horizontalScrollBar().sizeHint().height() + 2 * self.frameWidth())

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.StyleChange, QEvent.Type.FontChange):
            self._fit_height()

    def showEvent(self, event):
        super().showEvent(event)
        self._fit_height()

    def wheelEvent(self, event):
        if event.modifiers() & Qt.KeyboardModifier.ShiftModifier and event.angleDelta().y():
            bar = self.horizontalScrollBar()
            bar.setValue(bar.value() - event.angleDelta().y())
            event.accept()
        else:
            super().wheelEvent(event)

    def set_entry(self, entry, proposals=()):
        labels = entry.display_labels if entry is not None else ()
        person_count = len(entry.confirmed_people) if entry is not None else 0
        anime = entry.anime_labels if entry is not None and self.anime_assignment else ()
        anime_ids = {normalized_tag(name): tag_id for name, tag_id in anime}
        stamp = (entry.id, entry.digest) if entry is not None else None
        detail = entry.type_detail if entry is not None else ""
        people = entry.people if entry is not None else ()
        proposals = tuple(proposals) if entry is not None else ()
        presentation = (stamp, labels, person_count, people, anime, detail, proposals)
        if presentation == self._presentation:
            return
        previous_stamp = self._presentation[0]
        self._presentation = presentation
        while self.row.count():
            item = self.row.takeAt(0)
            if widget := item.widget():
                widget.hide()
                widget.deleteLater()
        if not labels:
            self.hide()
            return

        seen = set()
        proposed = {normalized_tag(candidate.key): candidate for candidate in proposals}
        for position, label in enumerate(labels):
            key = normalized_tag(label)
            if position > person_count and key in seen:
                continue
            seen.add(key)
            candidate = proposed.pop(key, None)
            if position == 0:
                widget = TypeBadge(entry, self.selected_ids)
                widget.setToolTip("\n".join(part for part in (detail, "Clic derecho para cambiar el tipo de imagen.") if part))
                widget.requested.connect(lambda kind, item=entry: self.type_requested.emit(item, kind))
                widget.batch_requested.connect(self.type_batch_requested.emit)
            elif position <= person_count and not people:
                widget = QLabel(label)
                widget.setTextFormat(Qt.TextFormat.PlainText)
                widget.setObjectName("confirmedPersonLabel")
            elif position <= person_count:
                person_id = people[position - 1][0]
                widget = PersonLabelButton(label)
                widget.setObjectName("tagButton")
                widget.setToolTip(f"Filtrar por {label}. Clic derecho para revisar asociaciones.")
                def person_menu(point, item=entry, value=person_id):
                    self.person_context_requested.emit(item, value, point)

                if candidate:
                    widget.context_requested.connect(
                        lambda point, value=candidate, action=person_menu:
                        self._proposal_menu(value, point, "Revisar asociaciones", lambda: action(point))
                    )
                else:
                    widget.context_requested.connect(person_menu)
                widget.setAccessibleName(f"Filtrar por persona {label}")
                widget.clicked.connect(
                    lambda _, value=person_id: QTimer.singleShot(0, self, lambda: self.person_requested.emit(value))
                )
            else:
                title = label.replace("_", " ")
                tag_id = anime_ids.get(key)
                if tag_id is not None or candidate:
                    widget = AnimeLabelButton(title)
                    widget.setObjectName("tagButton")
                    widget.setToolTip(f"Clic izquierdo para filtrar por {title}. Clic derecho para ver acciones.")
                    if candidate and (not candidate.manual or tag_id is None):
                        widget.assignment_requested.connect(
                            lambda chip=widget, proposed=candidate, item=entry, value=tag_id:
                            self._proposal_menu(proposed, chip.mapToGlobal(chip.rect().bottomLeft()),
                                                "Asignar anime" if value is not None else None,
                                                lambda: self.assignment_requested.emit(item, value))
                        )
                    else:
                        widget.assignment_requested.connect(
                            lambda item=entry, value=tag_id: self.assignment_requested.emit(item, value)
                        )
                else:
                    widget = tag_button(title)
                    widget.setToolTip(f"Filtrar por {title}")
                widget.setAccessibleName(f"Filtrar por {label}")
                widget.clicked.connect(lambda _, value=key: self._request(value))
            if candidate and isinstance(widget, QPushButton):
                self._style_proposal(widget, candidate)
            self.row.addWidget(widget)
        for candidate in proposed.values():
            widget = AnimeLabelButton(candidate.name)
            widget.setObjectName("tagButton")
            widget.setProperty("proposalOnly", True)
            widget.setToolTip("Clic izquierdo para clasificar. Clic derecho para activar o quitar el filtro.")
            self._style_proposal(widget, candidate)
            widget.clicked.connect(lambda _, value=candidate: self.proposal_requested.emit(value))
            widget.assignment_requested.connect(lambda value=candidate: self.proposal_filter_requested.emit(value))
            self.row.addWidget(widget)
        self.row.addStretch()
        if previous_stamp != stamp:
            self.horizontalScrollBar().setValue(0)
        self.show()

    @staticmethod
    def _style_proposal(widget, candidate):
        widget.setProperty("proposalName", candidate.name)
        if candidate.manual:
            return
        widget.setProperty("pendingProposal", True)
        score = f" · {candidate.score:.0%}" if candidate.score is not None else ""
        widget.setToolTip(f"Propuesta pendiente{score}\n{widget.toolTip()}")
        widget.setAccessibleDescription("Propuesta pendiente de confirmación")

    def _proposal_menu(self, candidate, point, title=None, action=None):
        menu = QMenu(self)
        menu.addAction("Confirmar propuesta", lambda: self.proposal_requested.emit(candidate))
        menu.addAction("Activar o quitar filtro de anime", lambda: self.proposal_filter_requested.emit(candidate))
        if title:
            menu.addAction(title, action)
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(point)

    def _request(self, key):
        # Applying a filter can rebuild the bar and its buttons.
        QTimer.singleShot(0, self, lambda: self.filter_requested.emit(key))


TILE_SIZES = (
    QSize(92, 82), QSize(126, 110), QSize(155, 135),
    QSize(186, 162), QSize(224, 196), QSize(258, 226),
)
DEFAULT_TILE_SIZE = 1
THUMBNAIL_ERROR_ROLE = SELECTED_ROLE + 1
ENTRY_ROLE = SELECTED_ROLE + 2


class ThumbnailSizes(QObject):
    changed = Signal(int)

    def __init__(self, paths, parent=None):
        super().__init__(parent)
        self.paths = paths
        value = paths.load_thumbnail_size(DEFAULT_TILE_SIZE)
        self.index = value if 0 <= value < len(TILE_SIZES) else DEFAULT_TILE_SIZE

    def controls(self):
        return ThumbnailSizeControl(self)

    def step(self, change):
        new = min(max(0, self.index + change), len(TILE_SIZES) - 1)
        if new != self.index:
            self.paths.save_thumbnail_size(new)
            self.index = new
            self.changed.emit(new)


class ThumbnailSizeControl(QFrame):
    def __init__(self, sizes):
        super().__init__()
        self.sizes = sizes
        self.setObjectName("thumbnailSize")
        row = QHBoxLayout(self)
        row.setContentsMargins(6, 1, 4, 1)
        row.setSpacing(4)
        self.caption = QLabel("Miniatura")
        row.addWidget(self.caption)
        self.smaller = QToolButton(text="−")
        self.smaller.setAccessibleName("Disminuir tamaño de miniaturas")
        self.smaller.setToolTip("Disminuye el tamaño de las miniaturas un nivel.")
        self.larger = QToolButton(text="+")
        self.larger.setAccessibleName("Aumentar tamaño de miniaturas")
        self.larger.setToolTip("Aumenta el tamaño de las miniaturas un nivel.")
        self.level = QLabel()
        self.level.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.level.setAccessibleName("Nivel de tamaño de miniatura")
        self.level.setToolTip("Nivel actual de los seis tamaños disponibles.")
        for widget in (self.smaller, self.level, self.larger):
            row.addWidget(widget)
        self.smaller.clicked.connect(lambda: self._step(-1))
        self.larger.clicked.connect(lambda: self._step(1))
        sizes.changed.connect(self._sync)
        self._sync(sizes.index)
        self._fit_buttons()

    def footprint(self):
        row = self.layout()
        margins = row.contentsMargins()
        controls = self.smaller.width() + self.level.sizeHint().width() + self.larger.width()
        compact = controls + margins.left() + margins.right() + 2 * (row.spacing() + self.frameWidth())
        return compact, compact + self.caption.sizeHint().width() + row.spacing()

    def _fit_buttons(self):
        for button in (self.smaller, self.larger):
            button.ensurePolished()
            metrics = button.fontMetrics()
            side = max(24, metrics.height() + 7, metrics.horizontalAdvance(button.text()) + 16)
            button.setFixedSize(side, side)

    def changeEvent(self, event):
        super().changeEvent(event)
        if hasattr(self, "larger") and event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._fit_buttons()

    def _step(self, delta):
        try:
            self.sizes.step(delta)
        except OSError as error:
            window = self.window()
            if hasattr(window, "statusBar"):
                window.statusBar().showMessage(f"No se pudo guardar el tamaño de miniaturas. {error}", 6000)

    def _sync(self, index):
        self.level.setText(f"{index + 1} / {len(TILE_SIZES)}")
        self.smaller.setEnabled(index > 0)
        self.larger.setEnabled(index + 1 < len(TILE_SIZES))


class PageNavigator(QWidget):
    requested = Signal(int)

    def __init__(self, first, prior, summary, following, last):
        super().__init__()
        self.setObjectName("gridPaginator")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._current, self._total = 0, 1
        self._ends = (first, prior, following, last)
        self.summary = summary
        summary.setParent(self)
        summary.hide()
        self._numbers = []
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        row.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        row.addStretch()
        for button in (first, prior):
            row.addWidget(button)
        for _ in range(8):
            button = QPushButton()
            button.setProperty("compact", True)
            button.setCheckable(True)
            button.clicked.connect(lambda _, chip=button: self.requested.emit(int(chip.text()) - 1))
            self._numbers.append(button)
            row.addWidget(button)
        for button in (following, last):
            row.addWidget(button)
        row.addStretch()
        self.update_pages(0, 1)

    def _number_width(self):
        button = self._numbers[0]
        return button.fontMetrics().horizontalAdvance(str(self._total)) + 22

    def minimumSizeHint(self):
        hint = super().minimumSizeHint()
        width = sum(button.sizeHint().width() for button in self._ends)
        return QSize(width + self._number_width() + 6 * self.layout().spacing(), hint.height())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_numbers()

    def showEvent(self, event):
        super().showEvent(event)
        self._fit_numbers()

    def update_pages(self, current, total):
        self._current, self._total = current, total
        summary = f"Página {current + 1} / {total}"
        self.summary.setText(summary)
        self.setAccessibleName(summary)
        first, prior, following, last = self._ends
        for button, enabled in ((first, current > 0), (prior, current > 0),
                                (following, current + 1 < total), (last, current + 1 < total)):
            button.setEnabled(enabled)
        self._fit_numbers()

    def _fit_numbers(self):
        current = self._current
        left = list(range(max(0, current - 2), current))
        right = list(range(current + 1, min(self._total, current + 6)))
        spacing = self.layout().spacing()
        width = self._number_width()
        ends = sum(button.sizeHint().width() for button in self._ends) + 5 * spacing
        limit = max(1, (self.width() - ends) // (width + spacing))
        while len(left) + len(right) + 1 > limit:
            if len(right) >= len(left):
                right.pop()
            else:
                left.pop(0)
        numbers = [*left, current, *right]
        for index, button in enumerate(self._numbers):
            if index >= len(numbers):
                button.hide()
                continue
            page = numbers[index]
            text = str(page + 1)
            button.setFixedWidth(width)
            button.setText(text)
            button.setChecked(page == current)
            button.setEnabled(page != current)
            button.setAccessibleName(self.summary.text() if page == current else f"Ir a la página {text}")
            button.setToolTip(button.accessibleName())
            button.show()


class GridFooter(QWidget):
    """Keep the paginator centered and wrap only when all controls would not fit."""

    def __init__(self, thumbnail_size, paginator, select_filter=None):
        super().__init__()
        self.setObjectName("gridFooter")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.thumbnail_size, self.paginator, self.select_filter = thumbnail_size, paginator, select_filter
        self.row = QGridLayout(self)
        self.row.setContentsMargins(0, 0, 0, 0)
        self.row.setHorizontalSpacing(0)
        self.row.setVerticalSpacing(3)
        self.row.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        for column, stretch in enumerate((0, 1, 0)):
            self.row.setColumnStretch(column, stretch)
        self._mode = None
        self._reflow()

    def minimumSizeHint(self):
        width = self.paginator.minimumSizeHint().width()
        left, _ = self.thumbnail_size.footprint()
        right = self.select_filter.minimumSizeHint().width() if self.select_filter else 0
        return QSize(max(width, left, right), self.sizeHint().height())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._reflow()

    def event(self, event):
        result = super().event(event)
        if hasattr(self, "_mode") and event.type() in (QEvent.Type.LayoutRequest, QEvent.Type.StyleChange, QEvent.Type.FontChange):
            self._reflow()
        return result

    def _reflow(self):
        for control in (self.thumbnail_size, self.paginator, self.select_filter):
            if control is not None:
                control.ensurePolished()
        compact, full = self.thumbnail_size.footprint()
        right = self.select_filter.sizeHint().width() if self.select_filter else 0
        gap = 3
        page = self.paginator.minimumSizeHint().width() + 2 * gap
        wide = self.width() >= page + 2 * max(full, right)
        if self.thumbnail_size.caption.isHidden() == wide:
            self.thumbnail_size.caption.setVisible(wide)
            self.thumbnail_size.layout().activate()
        left = full if wide else compact
        side = max(left, right)
        if self.width() >= page + 2 * side:
            mode = 0
        elif self.width() >= page + 2 * left:
            mode = 1
        elif self.width() >= left + right + gap:
            mode = 2
        else:
            mode = 3
        if self._mode != mode:
            self._mode = mode
            for control in (self.thumbnail_size, self.paginator, self.select_filter):
                if control is not None:
                    self.row.removeWidget(control)
            self.row.addWidget(self.thumbnail_size, int(mode >= 2), 0, Qt.AlignmentFlag.AlignLeft)
            if mode >= 2:
                self.row.addWidget(self.paginator, 0, 0, 1, 3)
            else:
                self.row.addWidget(self.paginator, 0, 1)
            if self.select_filter is not None:
                if mode in (1, 3):
                    self.row.addWidget(self.select_filter, 1 if mode == 1 else 2, 0, 1, 3, Qt.AlignmentFlag.AlignLeft)
                else:
                    self.row.addWidget(self.select_filter, int(mode == 2), 2, Qt.AlignmentFlag.AlignRight)
        minimum = (side + gap, left + gap, 0, 0)[mode]
        for column in (0, 2):
            if self.row.columnMinimumWidth(column) != minimum:
                self.row.setColumnMinimumWidth(column, minimum)


class TileDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        return self.parent().gridSize()

    def paint(self, painter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        tile = option.rect.adjusted(3, 3, -3, -3)
        selected = bool(index.data(SELECTED_ROLE))
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        colors = THEME_COLORS.get(QApplication.instance().property("myboruTheme"), {})
        def color(original):
            return QColor(colors.get(original, original))

        painter.setPen(QPen(color("#b59af9" if selected else "#344057")))
        painter.setBrush(color("#2a2340" if selected else "#20283b" if hovered else "#171e2d"))
        painter.drawRoundedRect(tile, 6, 6)

        gap = 4 if selected else 2
        picture = tile.adjusted(gap, gap, -gap, -gap)
        painter.fillRect(picture, color("#101420"))
        icon = index.data(Qt.ItemDataRole.DecorationRole)
        if isinstance(icon, QIcon) and not icon.isNull():
            icon.paint(painter, picture, Qt.AlignmentFlag.AlignCenter)
        else:
            painter.setPen(color("#9c9dab"))
            message = "Sin vista previa" if index.data(THUMBNAIL_ERROR_ROLE) else "Cargando…"
            painter.drawText(picture, Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, message)

        if selected:
            painter.setPen(color("#e9dcff"))
            painter.setBrush(color("#6645b1"))
            mark = tile.adjusted(tile.width() - 25, 4, -4, 25 - tile.height())
            painter.drawRoundedRect(mark, 5, 5)
            painter.drawText(mark, Qt.AlignmentFlag.AlignCenter, "✓")
        elif option.state & QStyle.StateFlag.State_HasFocus:
            painter.setPen(QPen(color("#7784a3")))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(tile, 6, 6)
        painter.restore()


class TileGrid(QListWidget):
    selection_changed = Signal()
    gesture = Signal(object, object)
    capacity_changed = Signal(int)

    def __init__(self, cache, sizes, *, drag=False):
        super().__init__()
        self.cache = cache
        self._allow_drag = drag
        self._pressed = None
        self._generation = 0
        self.anchor = None
        self.selected = {}
        self._reported_capacity = None
        self._reflow = QTimer(self, singleShot=True, interval=110)
        self._reflow.timeout.connect(self._publish_capacity)
        self.pool = TaskPool(self)
        self.pool.setMaxThreadCount(2)
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setMovement(QListView.Movement.Static)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setWrapping(True)
        self.setUniformItemSizes(True)
        self.setMouseTracking(True)
        self.setItemDelegate(TileDelegate(self))
        self.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.setWordWrap(False)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSpacing(0)
        self.gesture.connect(self._select)
        sizes.changed.connect(self._resize_tiles)
        self._resize_tiles(sizes.index)

    def _resize_tiles(self, index):
        size = TILE_SIZES[index]
        self.setIconSize(size - QSize(8, 8))
        self.setGridSize(size)
        self.doItemsLayout()
        self._reflow.start()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._reflow.start()

    def showEvent(self, event):
        super().showEvent(event)
        self._reflow.start()

    def visible_capacity(self):
        size = self.gridSize()
        # The viewport already excludes the frame and margins. The gutter is painted inside each cell.
        return max(1, self.viewport().width() // size.width()) * max(1, self.viewport().height() // size.height())

    def _publish_capacity(self):
        if self.isVisible():
            capacity = self.visible_capacity()
            if capacity != self._reported_capacity:
                self._reported_capacity = capacity
                self.capacity_changed.emit(capacity)

    def page_for_capacity(self, index, old_size, new_size):
        current = self.currentItem()
        if current and current.data(ENTRY_ROLE).id in self.selected:
            row = self.currentRow()
        else:
            row = next((i for i in range(self.count())
                        if self.item(i).data(ENTRY_ROLE).id in self.selected), 0)
        return (index * old_size + row) // new_size

    def set_entries(self, rows, entry_of, tooltip, *, incremental=False):
        self.cancel_thumbnails()
        generation = self._generation
        focused = self.currentItem()
        focused_id = focused.data(ENTRY_ROLE).id if focused else None
        scroll = self.verticalScrollBar().value()
        icons = {}
        retained = {}
        wanted = {entry_of(payload).id for payload in rows} if incremental else set()
        for index in reversed(range(self.count())):
            old = self.item(index)
            entry = old.data(ENTRY_ROLE)
            if entry.digest and not old.icon().isNull():
                icons[entry.id, entry.digest] = old.icon()
            if incremental:
                if entry.id in wanted:
                    retained[entry.id] = old
                else:
                    self.takeItem(index)
        if not incremental:
            self.clear()
        self.setEnabled(True)
        for row, payload in enumerate(rows):
            entry = entry_of(payload)
            item = retained.get(entry.id)
            if item is None:
                item = QListWidgetItem()
                self.insertItem(row, item)
            elif self.row(item) != row:
                self.insertItem(row, self.takeItem(self.row(item)))
            previous = item.data(ENTRY_ROLE)
            if (item.data(Qt.ItemDataRole.UserRole) != payload or previous is None or
                    (previous.labels, previous.anime_labels, previous.people) !=
                    (entry.labels, entry.anime_labels, entry.people)):
                item.setText(entry.name)
                item.setData(Qt.ItemDataRole.AccessibleTextRole, entry.name)
                item.setData(Qt.ItemDataRole.AccessibleDescriptionRole, " · ".join(entry.display_labels))
                item.setData(Qt.ItemDataRole.UserRole, payload)
                item.setData(ENTRY_ROLE, entry)
                item.setData(THUMBNAIL_ERROR_ROLE, None)
                item.setToolTip(tooltip(payload))
            if entry.id in self.selected:
                self.selected[entry.id] = payload
            if entry.id == focused_id and self.currentItem() is not item:
                self.setCurrentItem(item)
            if icon := icons.get((entry.id, entry.digest)):
                item.setIcon(icon)
                continue
            item.setIcon(QIcon())
            submit(
                self.pool, lambda source=entry: self.cache.get(source.path, source.digest),
                lambda image, index=row: self._thumbnail(generation, index, image),
                lambda error, index=row: self._thumbnail_error(generation, index, error),
            )
        if self.anchor is not None and not any(
            self.item(i).data(ENTRY_ROLE).id == self.anchor for i in range(self.count())
        ):
            self.anchor = None
        if self.currentItem() is not None:
            self.verticalScrollBar().setValue(scroll)
        self._sync()

    def cancel_thumbnails(self):
        self._generation += 1
        self.pool.clear()

    def busy(self):
        return bool(self.pool.activeThreadCount())

    def _thumbnail(self, generation, row, image):
        if generation == self._generation and (item := self.item(row)):
            item.setIcon(QIcon(QPixmap.fromImage(image)))

    def _thumbnail_error(self, generation, row, error):
        if generation == self._generation and (item := self.item(row)):
            item.setData(THUMBNAIL_ERROR_ROLE, True)
            item.setToolTip(f"{item.toolTip()}\n{error}")

    def _sync(self):
        for row in range(self.count()):
            item = self.item(row)
            selected = item.data(ENTRY_ROLE).id in self.selected
            if item.data(SELECTED_ROLE) != selected:
                item.setData(SELECTED_ROLE, selected)
        self.selection_changed.emit()

    def select_page(self):
        for row in range(self.count()):
            item = self.item(row)
            self.selected[item.data(ENTRY_ROLE).id] = item.data(Qt.ItemDataRole.UserRole)
        self._sync()

    def select_ids(self, ids):
        existing = self.selected.copy()
        existing.update((self.item(row).data(ENTRY_ROLE).id, self.item(row).data(Qt.ItemDataRole.UserRole))
                        for row in range(self.count()))
        self.anchor = None
        self.selected.clear()
        self.selected.update((image_id, existing.get(image_id)) for image_id in ids)
        self._sync()

    def clear_picks(self):
        self.anchor = None
        self.selected.clear()
        self._sync()

    def forget(self, ids):
        changed = False
        for image_id in ids:
            if image_id == self.anchor:
                self.anchor = None
            if image_id in self.selected:
                del self.selected[image_id]
                changed = True
        if changed:
            self._sync()

    def focused_payload(self, *, on_page=False):
        item = self.currentItem()
        if item is not None and item.data(ENTRY_ROLE).id in self.selected:
            return item.data(Qt.ItemDataRole.UserRole)
        if on_page:
            for row in range(self.count() - 1, -1, -1):
                item = self.item(row)
                if item.data(ENTRY_ROLE).id in self.selected:
                    return item.data(Qt.ItemDataRole.UserRole)
            return None
        return next((payload for payload in reversed(self.selected.values()) if payload is not None), None)

    def _select(self, item, modifiers):
        if item is None:
            self.clear_picks()
            return
        entry = item.data(ENTRY_ROLE)
        control = bool(modifiers & Qt.KeyboardModifier.ControlModifier)
        if modifiers & Qt.KeyboardModifier.ShiftModifier:
            ids = [self.item(row).data(ENTRY_ROLE).id for row in range(self.count())]
            if self.anchor not in ids:
                self.anchor = entry.id
            start, end = sorted((ids.index(self.anchor), self.row(item)))
            if not control:
                for image_id in ids:
                    self.selected.pop(image_id, None)
            for row in range(start, end + 1):
                picked = self.item(row)
                self.selected[ids[row]] = picked.data(Qt.ItemDataRole.UserRole)
        else:
            if not control:
                self.selected.clear()
            if control and entry.id in self.selected:
                del self.selected[entry.id]
            else:
                self.selected[entry.id] = item.data(Qt.ItemDataRole.UserRole)
            self.anchor = entry.id
        self._sync()

    def mousePressEvent(self, event):
        left = event.button() == Qt.MouseButton.LeftButton
        if left or event.button() == Qt.MouseButton.RightButton:
            point = event.position().toPoint()
            item = self.itemAt(point)
            if left or item is not None:
                self.setFocus()
                index = self.indexFromItem(item) if item is not None else QModelIndex()
                self.selectionModel().setCurrentIndex(index, QItemSelectionModel.SelectionFlag.NoUpdate)
                if left:
                    image_id = item.data(ENTRY_ROLE).id if item is not None else None
                    self._pressed = (image_id, point, event.modifiers())
                event.accept()
                return
        super().mousePressEvent(event)

    def set_drag_enabled(self, enabled):
        self._allow_drag = enabled

    def mouseMoveEvent(self, event):
        if self._allow_drag and self._pressed and event.buttons() & Qt.MouseButton.LeftButton:
            image_id, point, modifiers = self._pressed
            if modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier):
                event.accept()
                return
            if image_id is not None and (event.position().toPoint() - point).manhattanLength() >= QApplication.startDragDistance():
                item = self.itemAt(point)
                if item is not None and item.data(ENTRY_ROLE).id == image_id:
                    self._pressed = None
                    if image_id not in self.selected:
                        self._select(item, Qt.KeyboardModifier.NoModifier)
                    drag = QDrag(self)
                    mime = QMimeData()
                    mime.setData(TILE_MIME, b"selection")
                    drag.setMimeData(mime)
                    drag.exec(Qt.DropAction.CopyAction)
                    return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._pressed is not None:
            pressed, _, modifiers = self._pressed
            self._pressed = None
            item = self.itemAt(event.position().toPoint())
            released = item.data(ENTRY_ROLE).id if item is not None else None
            if released == pressed:
                self.gesture.emit(item, modifiers)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = None
            item = self.itemAt(event.position().toPoint())
            if item is not None and event.modifiers() == Qt.KeyboardModifier.NoModifier:
                self.itemActivated.emit(item)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Space and self.currentItem() is not None:
            self.gesture.emit(self.currentItem(), Qt.KeyboardModifier.ControlModifier)
            event.accept()
            return
        super().keyPressEvent(event)

