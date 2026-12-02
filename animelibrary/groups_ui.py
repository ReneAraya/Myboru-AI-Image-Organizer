from contextlib import closing
from sqlite3 import Error as SqlError

from PySide6.QtCore import Qt, QSignalBlocker, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMessageBox, QPushButton, QVBoxLayout,
)

from . import organization as org
from .database import connect


USER = Qt.ItemDataRole.UserRole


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
            item = QListWidgetItem(f"{kind} · {row['member']} → {org.anime_name(row['franchise'])}")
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
            with closing(connect(self.database)) as conn:
                self.changed |= org.save_franchise_relation(
                    conn, self.kind.currentData(), self.member.text(), self.franchise.text(), previous=self.editing,
                )
            self.editing = None
            self._refresh()
            self.notice.setText("Relación guardada.")
        except (OSError, SqlError, ValueError) as error:
            self.notice.setText(str(error))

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


class GroupsDialog(QDialog):
    def __init__(self, database, parent):
        super().__init__(parent)
        self.database = database
        self.changed = False
        self.review_group = None
        self.setWindowTitle("Agrupar series en una carpeta")
        self.resize(680, 460)
        layout = QVBoxLayout(self)
        line = QHBoxLayout()
        self.groups = QComboBox()
        self.groups.setToolTip("Elige el grupo de series que quieres editar.")
        self.groups.setAccessibleName("Grupo de series")
        self.groups.currentIndexChanged.connect(self._load_group)
        line.addWidget(self.groups, 1)
        self.folder = QLineEdit()
        self.folder.setPlaceholderText("Nombre de la carpeta compartida")
        self.folder.setMaxLength(100)
        line.addWidget(self.folder, 1)
        layout.addLayout(line)
        self.franchise = QLineEdit(maxLength=240)
        self.franchise.setPlaceholderText("Franquicia principal (opcional)")
        self.franchise.setAccessibleName("Franquicia principal")
        self.franchise.setToolTip("Si la indicas al guardar, cada serie queda vinculada globalmente a esta franquicia.")
        layout.addWidget(self.franchise)

        columns = QHBoxLayout()
        catalog = QVBoxLayout()
        catalog.addWidget(QLabel("Series del catálogo"))
        self.search = QLineEdit()
        self.search.setPlaceholderText("Buscar por nombre o alias")
        self.search.setMaxLength(240)
        catalog.addWidget(self.search)
        self.found = QListWidget()
        self.found.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.found.itemDoubleClicked.connect(lambda _: self._add())
        catalog.addWidget(self.found, 1)
        self._button("Añadir selección →", self._add, catalog).setToolTip("Incorpora las series seleccionadas al grupo.")
        columns.addLayout(catalog, 1)

        assigned = QVBoxLayout()
        assigned.addWidget(QLabel("Series del grupo"))
        self.members = QListWidget()
        self.members.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        assigned.addWidget(self.members, 1)
        self._button("Quitar selección", self._remove, assigned).setToolTip("Separa las series seleccionadas de este grupo.")
        columns.addLayout(assigned, 1)
        layout.addLayout(columns, 1)
        self.notice = QLabel()
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)
        row = QHBoxLayout()
        self._button("Guardar grupo", self._save, row).setToolTip("Guarda la carpeta común y las series que la comparten.")
        self.delete = self._button("Eliminar grupo…", self._delete, row)
        self.delete.setToolTip("Quita la agrupación y conserva las series y sus imágenes.")
        self.review_button = self._button("Revisar imágenes ordenadas", self._review, row)
        self.review_button.setToolTip("Revisa las imágenes ya organizadas que podrían moverse al destino del grupo.")
        row.addStretch()
        self._button("Cerrar", self.reject, row).setToolTip("Vuelve a Organizar.")
        layout.addLayout(row)

        self.timer = QTimer(self)
        self.timer.setInterval(140)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._search)
        self.search.textChanged.connect(lambda _: self.timer.start())
        self._load_groups()
        self._search()

    @staticmethod
    def _button(text, callback, layout):
        button = QPushButton(text)
        button.setAutoDefault(False)
        button.clicked.connect(callback)
        layout.addWidget(button)
        return button

    def _db(self, work):
        with closing(connect(self.database)) as conn:
            return work(conn)

    def _load_groups(self, current=None):
        with QSignalBlocker(self.groups):
            self.groups.clear()
            self.groups.addItem("Nuevo grupo", None)
            for group in self._db(org.group_list):
                self.groups.addItem(group["folder"], group["id"])
            self.groups.setCurrentIndex(max(0, self.groups.findData(current)))
        self._load_group()

    def _load_group(self, *_):
        gid = self.groups.currentData()
        self.folder.setText(self.groups.currentText() if gid is not None else "")
        self.franchise.clear()
        self.members.clear()
        self.delete.setEnabled(gid is not None)
        self.review_button.setEnabled(gid is not None)
        if gid is not None:
            for series in self._db(lambda conn: org.group_members(conn, gid)):
                self._item(self.members, series)

    @staticmethod
    def _item(widget, series):
        item = QListWidgetItem(series.name)
        item.setData(USER, series)
        widget.addItem(item)

    def _search(self):
        self.found.clear()
        for series in self._db(lambda conn: org.search_series(conn, self.search.text())):
            self._item(self.found, series)

    def _add(self):
        known = {self.members.item(i).data(USER).id for i in range(self.members.count())}
        for item in self.found.selectedItems():
            series = item.data(USER)
            if series.id not in known:
                self._item(self.members, series)
                known.add(series.id)

    def _remove(self):
        for item in self.members.selectedItems():
            self.members.takeItem(self.members.row(item))

    def _save(self):
        ids = tuple(self.members.item(i).data(USER).id for i in range(self.members.count()))
        franchise = self.franchise.text().strip()
        if franchise and QMessageBox.question(
            self, "Confirmar franquicia",
            f"¿Vincular las series del grupo a «{franchise}» en todo el catálogo?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        try:
            gid = self._db(lambda conn: org.save_group(
                conn, self.folder.text(), ids, self.groups.currentData(), franchise=franchise,
            ))
        except (ValueError, OSError, SqlError) as error:
            self.notice.setText(str(error))
            return
        self.changed = True
        self._load_groups(gid)
        self.notice.setText("Grupo y franquicia guardados." if franchise else "Grupo guardado.")

    def _delete(self):
        gid = self.groups.currentData()
        if gid is not None and QMessageBox.question(
            self, "Eliminar grupo", "¿Restaurar el destino individual de las series de este grupo?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes:
            self._db(lambda conn: org.remove_group(conn, gid))
            self.changed = True
            self._load_groups()
            self.notice.setText("Asociaciones retiradas. Los archivos siguen en sus carpetas.")

    def _review(self):
        self.review_group = self.groups.currentData()
        self.accept()
