from collections import defaultdict
from contextlib import closing
from sqlite3 import Error as SqlError

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QPalette, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QCompleter, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QMenu, QMessageBox, QPushButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout,
)

from . import organization as org
from .database import connect
from .franchise_names import PREDEFINED, FranchiseSuggestions, display_name, resolve_name, search_text


USER = Qt.ItemDataRole.UserRole
GROUP = USER + 1
ADD_RELATION = USER + 2
SEARCH_TERMS = USER + 3
ACCEPTED = QDialog.DialogCode.Accepted


class TagCompleter(QCompleter):
    def __init__(self, field, suggest):
        super().__init__(field)
        self.items = QStandardItemModel(self)
        self.setModel(self.items)
        self.setCompletionMode(QCompleter.CompletionMode.UnfilteredPopupCompletion)
        self.setMaxVisibleItems(10)
        self.suggest = suggest
        field.setCompleter(self)
        field.textEdited.connect(self.update_matches)

    def pathFromIndex(self, index):
        return index.data(USER) or ""

    def update_matches(self, text):
        matches = self.suggest(text)
        self.items.clear()
        for key in matches:
            name = display_name(key)
            item = QStandardItem(f"{name} · {key}" if name != key else key)
            item.setData(key, USER)
            self.items.appendRow(item)
        if matches:
            self.setCompletionPrefix("")
            self.complete()
        else:
            self.popup().hide()


class RelationForm(QDialog):
    def __init__(self, database, suggestions, parent, *, franchise="", relations=()):
        super().__init__(parent)
        self.database, self.suggestions = database, suggestions
        self.previous = tuple((r["member_id"], r["franchise_id"]) for r in relations)
        self.moving = tuple((r["kind"], r["member"]) for r in relations) if len(relations) > 1 else ()
        self.affected = set()
        self.setWindowTitle("Cambiar franquicia" if self.moving else "Editar relación" if relations else "Nueva relación")
        self.resize(555, 465 if not relations else 235)
        form = QFormLayout(self)
        self.kind = QComboBox()
        self.kind.addItem("Obra, secuela o derivada", "anime")
        self.kind.addItem("Personaje", "character")
        self.member = QLineEdit(maxLength=240)
        self.member.setPlaceholderText("Buscar o escribir una etiqueta")
        self.franchise = QLineEdit(franchise, maxLength=240)
        self.member_completion = TagCompleter(self.member, lambda text: suggestions.find(self.kind.currentData(), text))
        self.franchise_completion = TagCompleter(self.franchise, lambda text: suggestions.find("anime", text))
        self.kind.currentIndexChanged.connect(lambda _: self.member_completion.popup().hide())
        self.selected = QListWidget(selectionMode=QAbstractItemView.SelectionMode.ExtendedSelection)
        self.selected.setAccessibleName("Etiquetas seleccionadas")
        if self.moving:
            for kind, key in self.moving:
                self._insert_selection(kind, key)
            form.addRow(f"Relaciones seleccionadas · {len(relations)}", self.selected)
        else:
            form.addRow("Tipo de relación", self.kind)
            form.addRow("Etiqueta de obra o personaje", self.member)
            if relations:
                relation = relations[0]
                self.kind.setCurrentIndex(self.kind.findData(relation["kind"]))
                self.member.setText(relation["member"])
                self.franchise.setText(relation["franchise"])
            else:
                self._selection_controls(form)
        form.addRow("Franquicia principal", self.franchise)
        self.notice = QLabel(wordWrap=True, textFormat=Qt.TextFormat.PlainText)
        form.addRow(self.notice)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("Guardar")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Cancelar")
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)
        (self.franchise if self.moving else self.member).setFocus()

    def _selection_controls(self, form):
        self.matches = QListWidget(selectionMode=QAbstractItemView.SelectionMode.ExtendedSelection)
        self.matches.setAccessibleName("Resultados del vocabulario")
        form.addRow("Vocabulario", self.matches)
        form.addRow(QPushButton("Añadir a la selección", autoDefault=False, clicked=self._add_selection))
        form.addRow("Etiquetas seleccionadas", self.selected)
        form.addRow(QPushButton("Retirar de la selección", autoDefault=False, clicked=self._remove_selection))
        self.member.textChanged.connect(self._search)
        self.kind.currentIndexChanged.connect(self._search)
        self.matches.itemDoubleClicked.connect(lambda _: self._add_selection())

    def _search(self, *_):
        self.matches.clear()
        for key in self.suggestions.find(self.kind.currentData(), self.member.text(), limit=80):
            item = QListWidgetItem(display_name(key))
            item.setData(USER, key)
            item.setToolTip(key)
            self.matches.addItem(item)

    def _insert_selection(self, kind, key):
        label = "Obra" if kind == "anime" else "Personaje"
        item = QListWidgetItem(f"{display_name(key)} · {label}")
        item.setToolTip(key)
        item.setData(USER, (kind, key))
        self.selected.addItem(item)

    def _add_selection(self):
        kind = self.kind.currentData()
        picks = [item.data(USER) for item in self.matches.selectedItems()]
        try:
            if not picks:
                with closing(connect(self.database)) as conn:
                    picks = [resolve_name(conn, kind, self.member.text())]
            existing = {self.selected.item(i).data(USER) for i in range(self.selected.count())}
            for key in dict.fromkeys(picks):
                if (kind, key) not in existing:
                    self._insert_selection(kind, key)
            self.member.clear()
            self.member.setFocus()
            self.notice.clear()
        except (OSError, SqlError, ValueError) as error:
            self.notice.setText(str(error))

    def _remove_selection(self):
        for item in self.selected.selectedItems():
            self.selected.takeItem(self.selected.row(item))

    def _save(self):
        try:
            typed = self.moving or tuple(self.selected.item(i).data(USER) for i in range(self.selected.count()))
            if not typed:
                typed = ((self.kind.currentData(), self.member.text().strip()),)
            target = self.franchise.text().strip()
            with closing(connect(self.database)) as conn:
                members = tuple((kind, resolve_name(conn, kind, name)) for kind, name in typed)
                franchise = resolve_name(conn, "anime", target)
                preview = org.update_franchise_relations(conn, members, franchise, previous=self.previous, preview=True)
                if not preview.affected:
                    self.notice.setText("Las relaciones ya están guardadas.")
                    return
                if (len(members) > 1 or members != typed or franchise != target) and not self._confirm_keys(
                    typed, target, members, franchise, preview,
                ):
                    return
                result = org.update_franchise_relations(conn, members, franchise, previous=self.previous)
                self.affected = result.affected
            if self.affected:
                for kind, key in members:
                    self.suggestions.add(kind, key)
                self.suggestions.add("anime", franchise)
                self.accept()
            else:
                self.notice.setText("La selección cambió. Vuelve a comprobar las relaciones.")
        except (OSError, SqlError, ValueError) as error:
            self.notice.setText(str(error))

    def _confirm_keys(self, typed, target, members, franchise, preview):
        message = QMessageBox(self)
        message.setWindowTitle("Confirmar relación" if len(members) == 1 else "Confirmar relaciones")
        message.setTextFormat(Qt.TextFormat.PlainText)
        keys = "\n".join(f"{key} → {franchise}" for _, key in members)
        if len(members) == 1:
            message.setText(f"{typed[0][1]} → {target}\n\nIdentificadores que se guardarán\n{keys}")
        else:
            message.setText(f"Franquicia principal · {display_name(franchise)}\n"
                            f"{len(preview.added)} relaciones nuevas · {len(preview.removed)} retiradas")
            message.setDetailedText(keys)
        message.setStandardButtons(QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Cancel)
        message.setDefaultButton(QMessageBox.StandardButton.Cancel)
        message.button(QMessageBox.StandardButton.Save).setText("Guardar" if len(members) > 1 else "Guardar relación")
        message.button(QMessageBox.StandardButton.Cancel).setText("Cancelar")
        return message.exec() == QMessageBox.StandardButton.Save


class RelationTree(QTreeWidget):
    add_requested = Signal(str)

    def __init__(self):
        super().__init__()
        self.itemClicked.connect(self._activate_add)

    def _activate_add(self, item, _column=0):
        key = item.data(0, ADD_RELATION) if item is not None else None
        if key is None:
            return False
        self.add_requested.emit(key)
        return True

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self._activate_add(self.currentItem()):
            event.accept()
        else:
            super().keyPressEvent(event)


class FranchiseDialog(QDialog):
    def __init__(self, database, parent, *, expanded=None):
        super().__init__(parent)
        self.database, self.changed = database, False
        self.expanded = set() if expanded is None else expanded
        self.groups = {}
        self.children = {}
        self.query = ""
        self.setWindowTitle("Relaciones de franquicias")
        self.resize(765, 520)
        layout = QVBoxLayout(self)
        toolbar = QHBoxLayout()
        self.search = QLineEdit(maxLength=240, clearButtonEnabled=True, accessibleName="Buscar relaciones")
        self.search.setPlaceholderText("Buscar franquicias, obras o personajes")
        toolbar.addWidget(self.search, 1)
        create = QPushButton("+ Nueva relación", autoDefault=False, clicked=lambda: self._form())
        toolbar.addWidget(create)
        layout.addLayout(toolbar)
        self.tree = RelationTree()
        self.tree.setAccessibleName("Relaciones por franquicia")
        self.tree.setUniformRowHeights(True)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.setAlternatingRowColors(True)
        self.tree.setHeaderLabels(("Franquicia o etiqueta", "Relaciones o tipo", "Procedencia"))
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.setColumnWidth(1, 140)
        self.tree.setColumnWidth(2, 120)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._context_menu)
        self.tree.add_requested.connect(self._form)
        self.tree.itemExpanded.connect(lambda item: self._remember(item, True))
        self.tree.itemCollapsed.connect(lambda item: self._remember(item, False))
        layout.addWidget(self.tree, 1)
        self.empty = QLabel()
        layout.addWidget(self.empty)
        self.notice = QLabel(wordWrap=True, textFormat=Qt.TextFormat.PlainText)
        layout.addWidget(self.notice)
        footer = QHBoxLayout()
        footer.addWidget(QPushButton("Deshacer relación", autoDefault=False, clicked=self._undo))
        footer.addStretch()
        footer.addWidget(QPushButton("Cerrar", autoDefault=False, clicked=self.accept))
        layout.addLayout(footer)
        self.timer = QTimer(self, singleShot=True, interval=120)
        self.timer.timeout.connect(self._apply_search)
        self.search.textChanged.connect(lambda _: self.timer.start())
        with closing(connect(self.database)) as conn:
            self.suggestions = FranchiseSuggestions(conn)
        self._refresh()
        self.tree.sortItems(0, Qt.SortOrder.AscendingOrder)
        self.tree.setSortingEnabled(True)
        self.search.setFocus()

    def _remember(self, item, expanded):
        group = item.data(0, GROUP)
        if not self.query and group is not None:
            if expanded:
                self.expanded.add(group[0])
            else:
                self.expanded.discard(group[0])

    def _new_group(self, identifier, key):
        root = QTreeWidgetItem((display_name(key),))
        root.setData(0, GROUP, (identifier, key))
        root.setData(0, SEARCH_TERMS, self.suggestions.search_terms("anime", key))
        root.setToolTip(0, key)
        font = root.font(0)
        font.setBold(True)
        root.setFont(0, font)
        add = QTreeWidgetItem(root, ("+ Añadir relación",))
        add.setData(0, ADD_RELATION, key)
        self.tree.addTopLevelItem(root)
        self.groups[identifier] = root
        self.children[identifier] = {}
        return root

    def _refresh(self, affected=None):
        with closing(connect(self.database)) as conn:
            rows = org.franchise_relations(conn, franchise_ids=affected)
            confirmed = org.confirmed_franchise_links(conn, affected)
        groups = defaultdict(list)
        for row in rows:
            groups[row["franchise_id"]].append(row)
        group_ids = groups.keys() | self.groups.keys() if affected is None else affected

        self.tree.setUpdatesEnabled(False)
        try:
            with QSignalBlocker(self.tree):
                for identifier in group_ids:
                    relations = groups[identifier]
                    root = self.groups.get(identifier)
                    if not relations:
                        if root is not None:
                            self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(root))
                            del self.groups[identifier], self.children[identifier]
                        continue
                    if root is None:
                        root = self._new_group(identifier, relations[0]["franchise"])
                    root.setText(1, "1 relación" if len(relations) == 1 else f"{len(relations)} relaciones")
                    items = self.children[identifier]
                    for member_id in items.keys() - {row["member_id"] for row in relations}:
                        root.removeChild(items.pop(member_id))
                    for row in relations:
                        self._update_relation(root, items, row, confirmed)
                self._filter_groups(group_ids)
        finally:
            self.tree.setUpdatesEnabled(True)

    def _update_relation(self, root, items, row, confirmed):
        member_id, franchise_id = row["member_id"], row["franchise_id"]
        kind, member, franchise = row["kind"], row["member"], row["franchise"]
        item = items.get(member_id)
        if item is None:
            item = QTreeWidgetItem(root, (display_name(member), "Obra" if kind == "anime" else "Personaje"))
            item.setData(0, USER, dict(row))
            item.setData(0, SEARCH_TERMS, self.suggestions.search_terms(kind, member))
            item.setToolTip(0, f"{member} → {franchise}")
            items[member_id] = item
        origin = ""
        if (member_id, franchise_id) in confirmed:
            origin = "Confirmada"
        elif member in PREDEFINED.get((kind, franchise), ()):
            origin = "Predefinida"
        item.setText(2, origin)

    def _apply_search(self):
        query = search_text(self.search.text())
        if query == self.query:
            return
        self.query = query
        self.tree.setUpdatesEnabled(False)
        try:
            with QSignalBlocker(self.tree):
                self._filter_groups(self.groups)
        finally:
            self.tree.setUpdatesEnabled(True)

    def _filter_groups(self, group_ids):
        color = self.tree.palette().color(QPalette.ColorRole.Highlight)
        color.setAlpha(65)
        highlighted, plain = QBrush(color), QBrush()
        for identifier in group_ids:
            root = self.groups.get(identifier)
            if root is None:
                continue
            group_match = self.query and any(self.query in term for term in root.data(0, SEARCH_TERMS))
            root.setBackground(0, highlighted if group_match else plain)
            show_all = not self.query or group_match
            visible = show_all
            for item in self.children[identifier].values():
                match = bool(self.query) and any(self.query in term for term in item.data(0, SEARCH_TERMS))
                item.setHidden(not (show_all or match))
                item.setBackground(0, highlighted if match else plain)
                visible = visible or match
            root.setHidden(not visible)
            root.setExpanded(bool(visible and (self.query or identifier in self.expanded)))
        empty = not any(not item.isHidden() for item in self.groups.values())
        self.empty.setText("No se encontraron relaciones." if self.query else "Aún no hay relaciones.")
        self.empty.setVisible(empty)

    def _context_menu(self, point):
        item = self.tree.itemAt(point)
        if item is None:
            return
        menu = QMenu(self)
        if relation := item.data(0, USER):
            selected = (tuple(row for candidate in self.tree.selectedItems()
                              if (row := candidate.data(0, USER)) and not candidate.isHidden()
                              and not candidate.parent().isHidden() and candidate.parent().isExpanded())
                        if item.isSelected() else (relation,))
            selected = selected or (relation,)
            count = len(selected)
            edit = "Editar relación…" if count == 1 else f"Cambiar franquicia de {count} relaciones…"
            remove = "Quitar relación…" if count == 1 else f"Quitar {count} relaciones…"
            menu.addAction(edit, lambda: self._form(relations=selected))
            menu.addAction(remove, lambda: self._remove(selected))
        else:
            group = item.data(0, GROUP)
            key = group[1] if group is not None else item.data(0, ADD_RELATION)
            menu.addAction("+ Añadir relación", lambda: self._form(key))
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(self.tree.viewport().mapToGlobal(point))

    def _form(self, franchise="", *, relations=()):
        form = RelationForm(self.database, self.suggestions, self, franchise=franchise, relations=relations)
        try:
            if form.exec() == ACCEPTED:
                self.changed = True
                self._refresh(form.affected)
                self.notice.setText("Se guardaron los cambios de las relaciones.")
        except (OSError, SqlError, ValueError) as error:
            self.notice.setText(str(error))
        finally:
            form.deleteLater()

    def _undo(self):
        try:
            with closing(connect(self.database)) as conn:
                affected = org.undo_franchise_change(conn)
            if affected:
                self.changed = True
                self._refresh(affected)
            self.notice.setText("Último cambio revertido." if affected else "No hay cambios para deshacer.")
        except (OSError, SqlError, ValueError) as error:
            self.notice.setText(str(error))

    def _remove(self, relations):
        first = relations[0]
        count = len(relations)
        box = QMessageBox(self)
        box.setWindowTitle("Quitar relación")
        box.setTextFormat(Qt.TextFormat.PlainText)
        if count == 1:
            box.setText(f"¿Quitar la relación de {display_name(first['member'])} con {display_name(first['franchise'])}?")
        else:
            box.setText(f"¿Quitar {count} relaciones seleccionadas?")
            box.setDetailedText("\n".join(f"{display_name(r['member'])} → {display_name(r['franchise'])}" for r in relations))
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        box.button(QMessageBox.StandardButton.Yes).setText("Quitar relación" if count == 1 else "Quitar relaciones")
        box.button(QMessageBox.StandardButton.No).setText("Cancelar")
        answer = box.exec()
        box.deleteLater()
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            previous = tuple((row["member_id"], row["franchise_id"]) for row in relations)
            with closing(connect(self.database)) as conn:
                result = org.update_franchise_relations(conn, previous=previous)
            self.changed = True
            self._refresh(result.affected)
            self.notice.setText("Relación retirada." if count == 1 else f"{count} relaciones retiradas.")
        except (OSError, SqlError, ValueError) as error:
            self.notice.setText(str(error))
