from contextlib import closing
from sqlite3 import Error as SqlError

from PySide6.QtCore import Qt
from PySide6.QtGui import QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QComboBox, QCompleter, QDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMessageBox, QPushButton, QVBoxLayout,
)

from . import organization as org
from .database import connect
from .franchise_names import FranchiseSuggestions, display_name, resolve_name


USER = Qt.ItemDataRole.UserRole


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


class FranchiseDialog(QDialog):
    def __init__(self, database, parent):
        super().__init__(parent)
        self.database, self.changed = database, False
        self.setWindowTitle("Relaciones de franquicias")
        self.resize(620, 420)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.kind = QComboBox()
        self.kind.addItem("Obra, secuela o derivada", "anime")
        self.kind.addItem("Personaje", "character")
        self.member = QLineEdit(maxLength=240)
        self.franchise = QLineEdit(maxLength=240)
        with closing(connect(self.database)) as conn:
            self.suggestions = FranchiseSuggestions(conn)
        self.member_completion = TagCompleter(self.member, lambda text: self.suggestions.find(self.kind.currentData(), text))
        self.franchise_completion = TagCompleter(self.franchise, lambda text: self.suggestions.find("anime", text))
        self.kind.currentIndexChanged.connect(lambda _: self.member_completion.popup().hide())
        form.addRow("Tipo de relación", self.kind)
        form.addRow("Etiqueta de obra o personaje", self.member)
        form.addRow("Franquicia principal", self.franchise)
        layout.addLayout(form)
        self.editing = None
        add = QPushButton("Guardar relación", clicked=self._save)
        layout.addWidget(add)
        self.relations = QListWidget()
        layout.addWidget(self.relations, 1)
        actions = QHBoxLayout()
        edit = QPushButton("Editar relación seleccionada", clicked=self._edit)
        remove = QPushButton("Quitar relación seleccionada", clicked=self._remove)
        for action in (edit, remove):
            action.setEnabled(False)
            self.relations.currentItemChanged.connect(lambda item, _, button=action: button.setEnabled(item is not None))
            actions.addWidget(action)
        actions.addWidget(QPushButton("Deshacer relación", clicked=self._undo))
        layout.addLayout(actions)
        self.notice = QLabel(wordWrap=True, textFormat=Qt.TextFormat.PlainText)
        layout.addWidget(self.notice)
        closer = QPushButton("Cerrar", clicked=self.accept)
        layout.addWidget(closer, alignment=Qt.AlignmentFlag.AlignRight)
        self._refresh()

    def _refresh(self):
        self.relations.clear()
        with closing(connect(self.database)) as conn:
            rows = org.franchise_relations(conn)
        for row in rows:
            kind = "Obra" if row["kind"] == "anime" else "Personaje"
            member, franchise = row["member"], row["franchise"]
            item = QListWidgetItem(f"{kind} · {display_name(member)} → {display_name(franchise)}")
            item.setToolTip(f"{member} → {franchise}")
            item.setData(USER, (row["member_id"], row["franchise_id"]))
            item.setData(USER + 1, (row["kind"], row["member"], row["franchise"]))
            self.relations.addItem(item)

    def _edit(self):
        item = self.relations.currentItem()
        if item is not None:
            self.editing = item.data(USER)
            kind, member, franchise = item.data(USER + 1)
            self.kind.setCurrentIndex(self.kind.findData(kind))
            self.member.setText(member)
            self.franchise.setText(franchise)
            self.notice.setText("Edita los campos y pulsa Guardar relación.")

    def _undo(self):
        try:
            with closing(connect(self.database)) as conn:
                changed = org.undo_franchise_change(conn)
            self.changed |= changed
            self.editing = None
            self._refresh()
            self.notice.setText("Último cambio revertido." if changed else "No hay cambios para deshacer.")
        except (OSError, SqlError, ValueError) as error:
            self.notice.setText(str(error))

    def _save(self):
        try:
            kind = self.kind.currentData()
            typed = (self.member.text().strip(), self.franchise.text().strip())
            with closing(connect(self.database)) as conn:
                keys = (resolve_name(conn, kind, typed[0]), resolve_name(conn, "anime", typed[1]))
                if keys != typed and not self._confirm_keys(typed, keys):
                    return
                changed = org.save_franchise_relation(conn, kind, *keys, previous=self.editing)
            self.changed |= changed
            self.editing = None
            self.suggestions.add(kind, keys[0])
            self.suggestions.add("anime", keys[1])
            self._refresh()
            self.notice.setText("Relación guardada." if changed else "La relación ya está guardada.")
        except (OSError, SqlError, ValueError) as error:
            self.notice.setText(str(error))

    def _confirm_keys(self, typed, keys):
        message = QMessageBox(self)
        message.setWindowTitle("Confirmar relación")
        message.setTextFormat(Qt.TextFormat.PlainText)
        message.setText(f"{typed[0]} → {typed[1]}\n\nIdentificadores que se guardarán\n{keys[0]} → {keys[1]}")
        message.setStandardButtons(QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Cancel)
        message.setDefaultButton(QMessageBox.StandardButton.Cancel)
        message.button(QMessageBox.StandardButton.Save).setText("Guardar relación")
        message.button(QMessageBox.StandardButton.Cancel).setText("Cancelar")
        return message.exec() == QMessageBox.StandardButton.Save

    def _remove(self):
        item = self.relations.currentItem()
        if item is None:
            return
        try:
            with closing(connect(self.database)) as conn:
                org.remove_franchise_relation(conn, *item.data(USER))
            self.changed = True
            self.editing = None
            self._refresh()
            self.notice.setText("Relación retirada.")
        except (OSError, SqlError, ValueError) as error:
            self.notice.setText(str(error))
