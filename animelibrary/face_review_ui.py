from contextlib import closing
from pathlib import Path
from sqlite3 import Error as SqlError

from PIL import ImageDraw
from PySide6.QtCore import QMimeData, Qt, Signal
from PySide6.QtGui import QDrag, QImage, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QGridLayout, QHBoxLayout, QInputDialog, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPushButton, QVBoxLayout, QWidget,
)

from . import face_review as review
from .database import IDENTITY_FIELDS, connect
from .files import open_original, signature
from .raster import reduced_image


ROLE = Qt.ItemDataRole.UserRole
ACCEPTED = QDialog.DialogCode.Accepted


def _item(text, data):
    item = QListWidgetItem(text)
    item.setData(ROLE, data)
    return item


def _read(database, operation, *args):
    with closing(connect(database)) as conn:
        return operation(conn, *args)


class PersonPicker(QDialog):
    def __init__(self, database, parent):
        super().__init__(parent)
        self.setWindowTitle("Elegir persona")
        self.database = database
        self.offset = 0
        self.person_id = None
        layout = QVBoxLayout(self)
        self.search = QLineEdit(placeholderText="Buscar por nombre", accessibleName="Nombre de la persona")
        self.search.textChanged.connect(self._reset)
        layout.addWidget(self.search)
        self.list = QListWidget(accessibleName="Personas conocidas")
        self.list.itemDoubleClicked.connect(lambda _: self._accept_person())
        layout.addWidget(self.list)
        self.pages = QHBoxLayout()
        self.previous = QPushButton("Anterior", clicked=lambda: self._page(-1))
        self.next = QPushButton("Siguiente", clicked=lambda: self._page(1))
        self.pages.addWidget(self.previous)
        self.pages.addWidget(self.next)
        layout.addLayout(self.pages)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
        )
        self.choose = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.choose.setText("Elegir persona")
        self.list.currentItemChanged.connect(lambda current, _: self.choose.setEnabled(current is not None))
        buttons.accepted.connect(self._accept_person)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._refresh()

    def _reset(self):
        self.offset = 0
        self._refresh()

    def _page(self, direction):
        self.offset += review.PAGE_SIZE * direction
        self._refresh()

    def _refresh(self):
        self.list.clear()
        self.choose.setEnabled(False)
        self.previous.setEnabled(self.offset > 0)
        self.next.setEnabled(False)
        try:
            rows = _read(self.database, review.list_people, self.search.text().strip(), self.offset)
        except (OSError, SqlError) as error:
            self.list.addItem(f"No se pudieron consultar las personas. {error}")
            return
        for row in rows[:review.PAGE_SIZE]:
            self.list.addItem(_item(f'{row["name"]} · {row["photos"]} fotos', row["id"]))
        self.next.setEnabled(len(rows) > review.PAGE_SIZE)

    def _accept_person(self):
        item = self.list.currentItem()
        if item is not None and item.data(ROLE) is not None:
            self.person_id = item.data(ROLE)
            self.accept()


class PersonFilter(QWidget):
    requested = Signal(object)

    def __init__(self, database):
        super().__init__()
        self.database = database
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.choose = QPushButton("Personas…", clicked=self._choose)
        layout.addWidget(self.choose)
        self.clear = QPushButton(clicked=lambda: self.requested.emit(None))
        self.clear.setObjectName("searchChip")
        self.clear.hide()
        layout.addWidget(self.clear)

    def _choose(self):
        picker = PersonPicker(self.database, self)
        if picker.exec() == ACCEPTED:
            self.requested.emit(picker.person_id)

    def show_filter(self, person_id):
        if person_id is not None:
            try:
                with closing(connect(self.database)) as conn:
                    row = conn.execute("SELECT name FROM face_people WHERE id=?", (person_id,)).fetchone()
            except (OSError, SqlError):
                row = None
            title = row["name"] if row is not None else "Persona eliminada"
            self.clear.setText(f"{title[:29]} ×")
            self.clear.setAccessibleName(f"Quitar filtro por {title}")
        self.clear.setVisible(person_id is not None)


def choose_person(database, parent):
    choices = ("Elegir una persona conocida…", "Crear una persona…")
    answer, ok = QInputDialog.getItem(parent, "Asignar persona", "¿A quién quieres asociar?", choices, 0, False)
    if not ok:
        return None
    if answer == choices[0]:
        picker = PersonPicker(database, parent)
        try:
            if picker.exec() == ACCEPTED:
                return {"person_id": picker.person_id}
        finally:
            picker.deleteLater()
    else:
        name, ok = QInputDialog.getText(parent, "Nueva persona", "Nombre")
        if ok:
            return {"name": name}
    return None


def _preview(database, face_id=None, *, region_id=None):
    with closing(connect(database)) as conn:
        view, identifier = ("current_faces", face_id) if region_id is None else ("current_face_regions", region_id)
        image = conn.execute(
            f"""SELECT i.*,f.x0,f.y0,f.x1,f.y1 FROM {view} f
                JOIN images i ON i.id=f.image_id WHERE f.id=?""", (identifier,),
        ).fetchone()
    if image is None:
        raise ValueError("La fotografía ya no está disponible.")
    with open_original(Path(image["path"]), locked=True) as (stream, record):
        if signature(record) != tuple(image[key] for key in IDENTITY_FIELDS):
            raise ValueError("La fotografía cambió. Vuelve a indexar su ubicación.")
        with reduced_image(stream, record.size, (470, 320), orient=True) as source:
            with source.convert("RGB") as picture:
                width, height = picture.size
                box = (image["x0"] * width, image["y0"] * height, image["x1"] * width - 1, image["y1"] * height - 1)
                if box[0] <= box[2] and box[1] <= box[3]:
                    ImageDraw.Draw(picture).rectangle(box, outline="#4ef5e3", width=3)
                return QImage(picture.tobytes(), width, height, width * 3, QImage.Format.Format_RGB888).copy()


FACE_MIME = "application/x-myboru-group-faces"


class ReviewFaceList(QListWidget):
    def __init__(self):
        super().__init__(accessibleName="Rostros de las fotografías")
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragOnly)

    def selected_ids(self):
        return tuple(item.data(ROLE)["id"] for item in self.selectedItems())

    def startDrag(self, _):
        if self.selected_ids() and self.dragEnabled():
            mime = QMimeData()
            mime.setData(FACE_MIME, b"selection")
            drag = QDrag(self)
            drag.setMimeData(mime)
            drag.exec(Qt.DropAction.MoveAction)


class RemoveGroupDrop(QLabel):
    removed = Signal(object)

    def __init__(self, source):
        super().__init__("Arrastra rostros aquí para retirarlos del grupo.")
        self.source = source
        self.setObjectName("removeGroupDrop")
        self.setAccessibleName("Retirar rostros del grupo")
        self.setAcceptDrops(True)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setMinimumHeight(38)

    def _accepts(self, event):
        return (self.source.dragEnabled() and event.source() is self.source
                and event.mimeData().hasFormat(FACE_MIME) and bool(self.source.selected_ids()))

    def dragEnterEvent(self, event):
        if self._accepts(event):
            event.acceptProposedAction()

    def dropEvent(self, event):
        if self._accepts(event):
            event.acceptProposedAction()
            self.removed.emit(self.source.selected_ids())


class FaceReviewDialog(QDialog):
    changed = Signal()
    filter_requested = Signal(int)

    def __init__(self, database, parent, *, mark=None):
        super().__init__(parent)
        self.database, self.mark = database, mark
        self.image_ids = ()
        self.setWindowTitle("Revisar rostros y personas")
        self.resize(930, 590)
        self.subject_offset = self.face_offset = 0
        layout = QVBoxLayout(self)
        self.mode = QComboBox()
        self.mode.addItem("Grupos de rostros", "group")
        self.mode.addItem("Coincidencias y rostros pendientes", "pending")
        self.mode.addItem("Personas conocidas", "person")
        self.mode.currentIndexChanged.connect(self._reset)
        layout.addWidget(self.mode)

        columns = QGridLayout()
        self.subjects = QListWidget(accessibleName="Grupos o personas")
        self.subjects.currentItemChanged.connect(self._choose_subject)
        self.faces = ReviewFaceList()
        self.faces.currentItemChanged.connect(self._choose_face)
        self.preview = QLabel(alignment=Qt.AlignmentFlag.AlignCenter)
        self.preview.setMinimumSize(360, 230)
        self.preview.setTextFormat(Qt.TextFormat.PlainText)
        self.preview.setWordWrap(True)
        columns.addWidget(self.subjects, 0, 0)
        columns.addWidget(self.faces, 0, 1)
        columns.addWidget(self.preview, 0, 2)
        columns.setColumnStretch(2, 2)
        layout.addLayout(columns, 1)
        self.remove_drop = RemoveGroupDrop(self.faces)
        self.remove_drop.removed.connect(self._drop_members, Qt.ConnectionType.QueuedConnection)
        layout.addWidget(self.remove_drop)

        footer = QHBoxLayout()
        self.previous_subject = self._button(footer, "◀ Grupos o personas", lambda: self._page(True, -1))
        self.next_subject = self._button(footer, "Grupos o personas ▶", lambda: self._page(True, 1))
        self.previous_face = self._button(footer, "◀ Rostros", lambda: self._page(False, -1))
        self.next_face = self._button(footer, "Rostros ▶", lambda: self._page(False, 1))
        layout.addLayout(footer)

        actions = QGridLayout()
        controls = (
            ("confirm", "Asignar persona…", self._confirm_face),
            ("accept_match", "Confirmar coincidencia", self._accept_match),
            ("remove", "Rechazar o quitar asociación", self._remove),
            ("split", "Separar del grupo", self._split),
            ("confirm_group", "Confirmar grupo…", self._confirm_group),
            ("merge", "Fusionar grupos…", self._merge),
            ("rename", "Editar nombre…", self._rename),
            ("auto", "Desactivar reconocimiento", self._auto),
            ("filter", "Ver fotos de la persona", self._filter),
            ("erase", "Eliminar persona y rostros…", self._erase),
            ("details", "Diagnóstico…", self._details),
            ("reassign", "Cambiar persona…", self._reassign),
            ("mark", "Marcar rostro manualmente…", self._mark),
            ("undo", "Deshacer revisión", self._undo),
        )
        for index, (key, title, action) in enumerate(controls):
            button = QPushButton(title, clicked=action)
            setattr(self, key + "_button", button)
            actions.addWidget(button, index // 4, index % 4)
        layout.addLayout(actions)
        self.notice = QLabel()
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)
        self._refresh()

    @staticmethod
    def _button(layout, text, callback):
        button = QPushButton(text, clicked=callback)
        layout.addWidget(button)
        return button

    @staticmethod
    def _selected(widget):
        item = widget.currentItem()
        return item.data(ROLE) if item is not None else None

    def _reset(self):
        self.subject_offset = self.face_offset = 0
        self._refresh()

    def _page(self, subjects, direction):
        if subjects:
            self.subject_offset += direction * review.PAGE_SIZE
            self._refresh()
        else:
            self.face_offset += direction * review.PAGE_SIZE
            self._refresh_faces()

    def focus_group(self, group_id):
        self.mode.setCurrentIndex(self.mode.findData("group"))
        with closing(connect(self.database)) as conn:
            count = conn.execute("SELECT count(DISTINCT group_id) FROM current_faces WHERE group_id>?",
                                 (group_id,)).fetchone()[0]
        self.subject_offset = count // review.PAGE_SIZE * review.PAGE_SIZE
        self.face_offset = 0
        self._refresh(group_id)

    def focus_person(self, person_id):
        self.mode.setCurrentIndex(self.mode.findData("person"))
        with closing(connect(self.database)) as conn:
            count = conn.execute(
                """SELECT count(*) FROM face_people p JOIN face_people t ON t.id=?
                   WHERE p.name COLLATE NOCASE < t.name OR (p.name=t.name COLLATE NOCASE AND p.id<t.id)""",
                (person_id,),
            ).fetchone()[0]
        self.subject_offset = count // review.PAGE_SIZE * review.PAGE_SIZE
        self.face_offset = 0
        self._refresh(person_id)

    def focus_images(self, image_ids):
        self.image_ids = tuple(dict.fromkeys(image_ids))
        self.mode.insertItem(0, "Fotografías seleccionadas", "image")
        self.mode.setCurrentIndex(0)
        self._reset()

    def _refresh(self, identifier=None):
        mode = self.mode.currentData()
        previous = self._selected(self.subjects)
        wanted = identifier if identifier is not None else previous["id"] if previous else None
        self.subjects.blockSignals(True)
        self.subjects.clear()
        try:
            if mode == "person":
                rows = _read(self.database, review.list_people, "", self.subject_offset)
            elif mode == "group":
                rows = _read(self.database, review.list_groups, self.subject_offset)
            else:
                rows = ()
            if not rows and self.subject_offset > 0:
                self.subject_offset = 0
                return self._refresh()
            for row in rows[:review.PAGE_SIZE]:
                if mode == "person":
                    text = f'{row["name"]} · {row["photos"]} fotos'
                else:
                    text = f'Grupo {row["id"]} · {row["faces"]} rostros · {row["pending"]} pendientes'
                item = _item(text, dict(row))
                self.subjects.addItem(item)
                if wanted == row["id"]:
                    self.subjects.setCurrentItem(item)
            if self.subjects.currentItem() is None and self.subjects.count():
                self.subjects.setCurrentRow(0)
        except (OSError, ValueError, SqlError) as error:
            rows = ()
            self.notice.setText(str(error))
        finally:
            self.subjects.blockSignals(False)
        self.subjects.setVisible(mode in ("person", "group"))
        self.previous_subject.setEnabled(mode in ("person", "group") and self.subject_offset > 0)
        self.next_subject.setEnabled(len(rows) > review.PAGE_SIZE)
        self._refresh_faces()

    def _choose_subject(self, *_):
        self.face_offset = 0
        self._refresh_faces()

    def _refresh_faces(self):
        mode = self.mode.currentData()
        subject = self._selected(self.subjects)
        can_drag = mode == "group" and subject is not None
        self.faces.setDragEnabled(can_drag)
        self.remove_drop.setVisible(can_drag)
        self.faces.clear()
        rows = ()
        try:
            if mode in ("pending", "image") or subject is not None:
                identifier = self.image_ids if mode == "image" else subject["id"] if subject else None
                rows = _read(self.database, review.list_faces, mode, identifier, self.face_offset)
                if not rows and self.face_offset > 0:
                    self.face_offset = 0
                    return self._refresh_faces()
            for row in rows[:review.PAGE_SIZE]:
                detail = "Sin persona"
                if row["person"]:
                    detail = "Reconocimiento automático · " + row["person"] if row["automatic"] else row["person"]
                elif row["state"] == "review":
                    detail = "Posible coincidencia · " + row["candidate"]
                face_label = f'Rostro {row["ordinal"] + 1}' if row["id"] is not None else "Vínculo de fotografía"
                self.faces.addItem(_item(f'{row["name"]} · {face_label} · {detail}', dict(row)))
            if self.faces.count():
                self.faces.setCurrentRow(0)
        except (OSError, ValueError, SqlError) as error:
            self.notice.setText(str(error))
        self.previous_face.setEnabled(self.face_offset > 0)
        self.next_face.setEnabled(len(rows) > review.PAGE_SIZE)
        if not self.faces.count():
            self._choose_face()

    def _choose_face(self, *_):
        face = self._selected(self.faces)
        subject = self._selected(self.subjects)
        mode = self.mode.currentData()
        biometric = face is not None and face["id"] is not None
        for key in ("confirm", "details"):
            getattr(self, key + "_button").setEnabled(biometric)
        self.confirm_button.setText("Confirmar referencia…" if biometric and face["visible_person"] else "Asignar persona…")
        self.reassign_button.setEnabled(face is not None)
        self.mark_button.setEnabled(self.mark is not None and (face is not None or mode == "image"))
        self.accept_match_button.setEnabled(bool(face and face["state"] == "review" and not face["person"]))
        self.remove_button.setEnabled(bool(face and (
            face["person"] or face["state"] == "review" or face["group_id"] is not None
        )))
        self.split_button.setEnabled(bool(face and face["group_id"] is not None))
        for key in ("confirm_group", "merge"):
            getattr(self, key + "_button").setEnabled(bool(subject and mode == "group"))
        for key in ("rename", "auto", "filter", "erase"):
            getattr(self, key + "_button").setEnabled(bool(subject and mode == "person"))
        enabled = bool(subject and subject.get("auto_enabled"))
        self.auto_button.setText("Desactivar reconocimiento" if enabled else "Activar reconocimiento")
        self.preview.clear()
        if face is None:
            self.preview.setText("Sin rostros para mostrar en esta vista.")
            return
        try:
            self.preview.setPixmap(QPixmap.fromImage(_preview(
                self.database, face["id"], region_id=face["region_id"] if not biometric else None,
            )))
        except (OSError, ValueError, RuntimeError, SqlError) as error:
            self.preview.setText(f"Vista previa no disponible. {error}")

    def _write(self, operation, *args, **options):
        try:
            with closing(connect(self.database)) as conn:
                result = operation(conn, *args, **options)
        except (OSError, ValueError, SqlError) as error:
            self.notice.setText(str(error))
            return
        self.notice.setText(f"Se deshizo: {result}." if operation is review.undo_latest else "Cambios guardados.")
        self.changed.emit()
        self._refresh()

    def _assign(self, *, face_ids=(), group_id=None):
        options = choose_person(self.database, self)
        if options is not None:
            self._write(review.confirm_faces, face_ids, group_id=group_id, **options)

    def _reassign(self):
        from .face_manual import change_region_person

        face = self._selected(self.faces)
        if face is None:
            return
        options = choose_person(self.database, self)
        if options is None:
            return
        if face["person"] and not self._ask("Cambiar persona", f'¿Cambiar la identidad actual ({face["person"]}) '
                                             "solo en la asociación seleccionada?"):
            return
        if face["id"] is None:
            self._write(change_region_person, face["region_id"], **options)
        else:
            self._write(review.reassign_face, face["id"], face["visible_person"], **options)

    def _mark(self):
        from .face_store import eligible_targets

        face = self._selected(self.faces)
        subject = self._selected(self.subjects)
        mode = self.mode.currentData()
        if face is not None:
            identifier = face["image_id"]
        else:
            targets = _read(self.database, eligible_targets, self.image_ids)
            if not targets:
                self.notice.setText("Elige una fotografía de Vida real o Sin clasificar disponible.")
                return
            if len(targets) == 1:
                identifier = targets[0].image_id
            else:
                indexed = {f"{t.path.name} ({t.image_id})": t.image_id for t in targets}
                choice, ok = QInputDialog.getItem(self, "Marcar rostro manualmente", "Fotografía", tuple(indexed), 0, False)
                if not ok:
                    return
                identifier = indexed[choice]
        self.mark(identifier, parent=self, group_id=subject["id"] if subject and mode == "group" else None,
                  person_id=subject["id"] if subject and mode == "person" else None)
        self._refresh()

    def _confirm_face(self):
        row = self._selected(self.faces)
        if row["visible_person"] is None:
            self._assign(face_ids=(row["id"],))
        elif self._ask("Confirmar referencia facial", f'¿Usar este rostro como referencia de {row["person"]}?'):
            self._write(review.confirm_faces, (row["id"],), person_id=row["visible_person"])

    def _confirm_group(self):
        group = self._selected(self.subjects)
        if self._ask("Confirmar grupo", f'¿Confirmas que los {group["faces"]} rostros son de la misma persona?\n'
                                     "Revisa cada rostro que quieras usar como referencia."):
            self._assign(group_id=group["id"])

    def _accept_match(self):
        row = self._selected(self.faces)
        self._write(review.confirm_faces, (row["id"],), person_id=row["candidate_id"])

    def _remove(self):
        face = self._selected(self.faces)
        if face["id"] is None:
            from .face_manual import remove_region

            self._write(remove_region, face["region_id"])
            return
        operation = review.remove_association if face["person"] or face["state"] == "review" else review.reject_group_member
        self._write(operation, face["id"])

    def _drop_members(self, face_ids):
        group = self._selected(self.subjects)
        if group is not None and self.mode.currentData() == "group" and self._ask(
            "Retirar rostros", f"¿Retirar {len(face_ids)} rostros del grupo? Los archivos se conservan."
        ):
            self._write(review.detach_group_members, face_ids, group["id"])

    def _split(self):
        self._write(review.split_face, self._selected(self.faces)["id"])

    def _merge(self):
        source = self._selected(self.subjects)["id"]
        destination, ok = QInputDialog.getInt(self, "Fusionar grupos", "Número del grupo destino", 1, 1)
        if ok and self._ask(
            "Fusionar grupos",
            f"¿Unir el grupo {source} con el grupo {destination}?\n"
            "Si hay una persona confirmada, su nombre aparecerá en todas las fotos del grupo combinado.",
        ):
            self._write(review.merge_groups, source, destination)

    def _rename(self):
        person = self._selected(self.subjects)
        name, ok = QInputDialog.getText(self, "Editar nombre", "Nombre", text=person["name"])
        if ok:
            self._write(review.change_person, person["id"], name=name)

    def _auto(self):
        person = self._selected(self.subjects)
        self._write(review.change_person, person["id"], auto_enabled=not person["auto_enabled"])

    def _filter(self):
        self.filter_requested.emit(self._selected(self.subjects)["id"])
        self.accept()

    def _erase(self):
        person = self._selected(self.subjects)
        if self._ask("Eliminar persona y rostros",
                     "¿Eliminar la persona, sus asociaciones y sus representaciones faciales del catálogo activo? "
                     "Se conservan las fotos originales y se vacía el historial de deshacer facial. "
                     "Las copias de seguridad previas se gestionan por separado."):
            self._write(review.erase_person, person["id"])

    def _details(self):
        try:
            row = _read(self.database, review.diagnostics, self._selected(self.faces)["id"])
        except (OSError, SqlError) as error:
            self.notice.setText(str(error))
            return
        if row is None:
            return
        info = QMessageBox(self)
        info.setWindowTitle("Diagnóstico facial")
        info.setTextFormat(Qt.TextFormat.PlainText)
        info.setText(f'Modelo {row["model"]} · {row["model_version"]} · {row["device"]}')
        def metric(key):
            return "Sin datos" if row[key] is None else f"{row[key]:.3f}"
        info.setInformativeText(
            f'Confianza del detector {metric("confidence")} · Tamaño {metric("pixels")} px\n'
            f'Detección {metric("detection_ms")} ms · Extracción {metric("extraction_ms")} ms\n'
            f'Comparación {metric("comparison_ms")} ms · Total {metric("elapsed_ms")} ms\n'
            f'Similitud {metric("similarity")} · Segunda referencia {metric("supporting")}\n'
            f'Persona alternativa {metric("rival")} · Criterio {row["policy"] or "Sin datos"}'
        )
        info.exec()

    def _undo(self):
        self._write(review.undo_latest)

    def _ask(self, title, text):
        return QMessageBox.question(
            self, title, text, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes
