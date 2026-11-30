from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QItemSelectionModel, QTimer, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QDialogButtonBox, QFileDialog, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMessageBox, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from . import locations as storage
from .background import TaskPool, submit
from .database import connect
from .dialogs import choose_source_folders
from .image_types import DIGITAL_ART, REAL_LIFE, TYPE_LABELS


USER = Qt.ItemDataRole.UserRole
YES = QMessageBox.StandardButton.Yes
NO = QMessageBox.StandardButton.No


def _button(text, action, row):
    button = QPushButton(text)
    button.clicked.connect(action)
    row.addWidget(button)
    return button


@dataclass
class DestinationFields:
    path: QLineEdit
    status: QLabel
    pick: QPushButton
    save: QPushButton
    relink: QPushButton
    remove: QPushButton
    index: QPushButton
    saved: str | None = None


class RelinkDialog(QDialog):
    def __init__(self, path, parent):
        super().__init__(parent)
        self.setWindowTitle("Volver a vincular ubicación")
        self.resize(630, 125)
        layout = QVBoxLayout(self)
        note = QLabel(f"Ruta esperada · {path}")
        note.setTextFormat(Qt.TextFormat.PlainText)
        note.setWordWrap(True)
        layout.addWidget(note)
        row = QHBoxLayout()
        self.path = QLineEdit(str(path))
        self.path.setAccessibleName("Nueva ruta de la ubicación")
        row.addWidget(self.path, 1)
        _button("Examinar…", self._pick, row).setToolTip("Busca la nueva ruta de esta ubicación en Windows.")
        layout.addLayout(row)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Comprobar ruta")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Cancelar")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _pick(self):
        if folder := QFileDialog.getExistingDirectory(self, "Volver a vincular ubicación", self.path.text()):
            self.path.setText(folder)


class RetiredLocationsDialog(QDialog):
    def __init__(self, rows, counts, parent):
        super().__init__(parent)
        self.selected_id = None
        self.restore_role = None
        self.setWindowTitle("Ubicaciones retiradas")
        self.resize(670, 375)
        layout = QVBoxLayout(self)
        label = QLabel("Los registros retirados se conservan fuera de las vistas activas.")
        label.setWordWrap(True)
        layout.addWidget(label)
        self.list = QListWidget()
        self.list.setTextElideMode(Qt.TextElideMode.ElideNone)
        for location in rows:
            count = counts.get(location.id, 0)
            item = QListWidgetItem(f"{location.path}  ·  {count} ocultas")
            item.setData(USER, (location, count))
            self.list.addItem(item)
        layout.addWidget(self.list, 1)
        row = QHBoxLayout()
        source = _button("Recuperar como origen…", lambda: self._restore("source"), row)
        source.setToolTip("Devuelve esta carpeta al conjunto de orígenes.")
        target = _button("Recuperar como destino…", lambda: self._restore("destination"), row)
        target.setToolTip("Vuelve a utilizar esta carpeta como destino de organización.")
        self.detach = _button("Desvincular registros…", self._detach, row)
        self.detach.setToolTip("Desvincula las imágenes de la ubicación retirada y conserva su historial.")
        for control in (source, target, self.detach):
            control.setEnabled(False)
            self.list.currentItemChanged.connect(
                lambda selected, _, control=control: control.setEnabled(selected is not None)
            )
        row.addStretch()
        _button("Cerrar", self.reject, row).setToolTip("Vuelve a la lista de ubicaciones actuales.")
        layout.addLayout(row)

    def _restore(self, role):
        item = self.list.currentItem()
        if item:
            location, _ = item.data(USER)
            label = "origen" if role == "source" else "destino actual"
            if QMessageBox.question(
                self, "Recuperar ubicación", f"¿Recuperar esta carpeta como {label}?\n{location.path}",
                YES | NO, NO,
            ) == YES:
                self.selected_id = location.id
                self.restore_role = role
                self.accept()

    def _detach(self):
        item = self.list.currentItem()
        if item:
            location, count = item.data(USER)
            if QMessageBox.question(
                self, "Desvincular registros",
                f"¿Desvincular los registros de esta ubicación, incluidas {count} imágenes ocultas? "
                "Los archivos, las etiquetas y el historial se conservarán.",
                YES | NO, NO,
            ) == YES:
                self.selected_id = location.id
                self.accept()


class LocationsPane(QWidget):
    changed = Signal()
    idle = Signal()
    scan_destination = Signal(object)

    def __init__(self, paths, rows, can_edit, *, scan_panel, parent=None):
        super().__init__(parent)
        self.paths, self.rows, self.can_edit = paths, rows, can_edit
        self.pool = TaskPool(self)
        self.pool.setMaxThreadCount(1)
        self.editing = self.checking = self.closed = False
        self.source_picker_folder = paths.load_source_picker_folder()
        self.counts = {}
        self.hidden = None
        self.refresh_requested = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        content = QWidget()
        self.scroll.setWidget(content)
        outer.addWidget(self.scroll)

        layout = QVBoxLayout(content)
        layout.setSpacing(8)
        sources = QGroupBox("Carpetas de origen")
        sources.setProperty("locationHeading", True)
        source_box = QVBoxLayout(sources)
        self.root_list = QListWidget()
        self.root_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.root_list.setToolTip("Usa Ctrl para elegir varias ubicaciones o Mayús para seleccionar un rango.")
        self.root_list.setAccessibleName("Ubicaciones de origen")
        self.root_list.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.root_list.itemSelectionChanged.connect(self.sync_controls)
        source_box.addWidget(self.root_list)
        row = QHBoxLayout()
        self.add_source = _button("Elegir carpetas…", self._pick_source, row)
        self.add_source.setToolTip("Abre el selector de Windows. Usa Ctrl o Mayús para elegir varios orígenes.")
        self.relink_source = _button("Modificar o volver a vincular…", self._relink_source, row)
        self.relink_source.setToolTip("Comprueba la identidad de un origen cuya ruta cambió.")
        self.remove_source = _button("Quitar seleccionadas", self._retire_source, row)
        self.remove_source.setToolTip("Retira las carpetas de origen seleccionadas sin eliminar sus archivos.")
        row.addStretch()
        source_box.addLayout(row)
        layout.addWidget(sources, 2)

        self.destination_fields = {
            kind: self._destination_controls(layout, kind) for kind in (DIGITAL_ART, REAL_LIFE)
        }
        art = self.destination_fields[DIGITAL_ART]
        self.destination_path, self.destination_status = art.path, art.status
        self.pick_destination, self.save_destination = art.pick, art.save
        self.relink_destination, self.remove_destination, self.import_destination = art.relink, art.remove, art.index

        self.legacy = QGroupBox("Ubicaciones anteriores por clasificar")
        old_box = QVBoxLayout(self.legacy)
        old_box.addWidget(QLabel("Selecciona una ruta anterior e indica si es origen o destino."))
        self.pending_list = QListWidget()
        self.pending_list.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.pending_list.setMaximumHeight(100)
        self.pending_list.itemSelectionChanged.connect(self.sync_controls)
        old_box.addWidget(self.pending_list)
        row = QHBoxLayout()
        self.mark_source = _button("Usar como origen", lambda: self._classify("source"), row)
        self.mark_source.setToolTip("Clasifica la ruta anterior como carpeta de origen.")
        self.mark_destination = _button("Usar como destino…", lambda: self._classify("destination"), row)
        self.mark_destination.setToolTip("Clasifica la ruta anterior como destino de la organización.")
        self.mark_remove = _button("Retirar ubicación…", self._retire_pending, row)
        self.mark_remove.setToolTip("Aparta la ruta anterior y conserva sus archivos e historial.")
        row.addStretch()
        old_box.addLayout(row)
        layout.addWidget(self.legacy)

        tail = QHBoxLayout()
        self.retry = _button("Comprobar conexiones", lambda: self.refresh(force=True), tail)
        self.retry.setToolTip("Actualiza el estado y la disponibilidad de las carpetas registradas.")
        self.history_button = _button("Ubicaciones retiradas…", self._history, tail)
        self.history_button.setToolTip("Abre el historial de carpetas retiradas y sus opciones de recuperación.")
        self.notice = QLabel()
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        self.notice.setWordWrap(True)
        tail.addWidget(self.notice, 1)
        layout.addLayout(tail)
        self.hidden_count = QLabel()
        self.hidden_count.setWordWrap(True)
        layout.addWidget(self.hidden_count)
        layout.addWidget(scan_panel)
        self.timer = QTimer(self)
        self.timer.setInterval(5000)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        self._render(rows, True)
        QTimer.singleShot(0, self.refresh)

    def _destination_controls(self, layout, kind):
        title = TYPE_LABELS[kind]
        box = QGroupBox(f"Destino {title}")
        box.setProperty("locationHeading", True)
        content = QVBoxLayout(box)
        status = QLabel(wordWrap=True)
        status.setTextFormat(Qt.TextFormat.PlainText)
        content.addWidget(status)
        row = QHBoxLayout()
        path = QLineEdit(placeholderText="Escribe o pega una carpeta raíz",
                         accessibleName=f"Ruta de destino de {title}")
        row.addWidget(path, 1)
        pick = _button("Examinar…", lambda: self._pick_destination(kind), row)
        save = _button("Guardar destino…", lambda: self._save_destination(kind), row)
        path.textChanged.connect(self.sync_controls)
        content.addLayout(row)
        actions = QHBoxLayout()
        relink = _button("Volver a vincular…", lambda: self._relink_destination(kind), actions)
        remove = _button("Quitar", lambda: self._retire_destination(kind), actions)
        index = _button("Indexar carpetas existentes", lambda: self._index_destination(kind), actions)
        index.setToolTip("Indexa las imágenes que ya están en este destino.")
        actions.addStretch()
        content.addLayout(actions)
        layout.addWidget(box)
        return DestinationFields(path, status, pick, save, relink, remove, index)

    @property
    def sources(self):
        return tuple(row for row in self.rows if row.role == "source")

    @property
    def destination(self):
        return self.destination_for(DIGITAL_ART)

    @property
    def destinations(self):
        return tuple(row for row in self.rows if row.role == "destination")

    def destination_for(self, kind):
        return next((row for row in self.destinations if row.destination_type == kind), None)

    def focus_destination(self, kind):
        field = self.destination_fields[kind].path
        self.scroll.ensureWidgetVisible(field, 24, 24)
        field.setFocus(Qt.FocusReason.OtherFocusReason)
        field.selectAll()

        def highlight(value):
            field.setProperty("highlightedDestination", value)
            field.style().unpolish(field)
            field.style().polish(field)
            field.update()

        highlight(True)
        QTimer.singleShot(3000, field, lambda: highlight(False))

    def busy(self):
        return self.editing or self.checking or bool(self.pool.activeThreadCount())

    def stop(self):
        self.closed = True
        self.timer.stop()

    def _db(self, work):
        with closing(connect(self.paths.database)) as conn:
            return work(conn)

    def _run(self, work, ready, *, editing=False, warning=False):
        if self.closed or self.editing or editing and not self.can_edit():
            return
        if editing:
            self.editing = True
        else:
            if self.checking:
                return
            self.checking = True
        self.sync_controls()

        def done(payload, error=False):
            if editing:
                self.editing = False
            else:
                self.checking = False
            if not self.closed:
                self.sync_controls()
                if error:
                    self.notice.setText(payload)
                    if warning:
                        QMessageBox.warning(self, "Comprobar ubicación", payload)
                else:
                    ready(payload)
            if self.refresh_requested is not None and not self.closed and not (self.checking or self.editing):
                notify = self.refresh_requested
                self.refresh_requested = None
                QTimer.singleShot(0, lambda: self.refresh(force=True, notify=notify))
            self.idle.emit()

        submit(self.pool, lambda: self._db(work), done, lambda text: done(text, True))

    def refresh(self, *, force=False, notify=True):
        if self.checking or self.editing:
            if force:
                self.refresh_requested = bool(self.refresh_requested or notify)
            return
        need_inventory = force or self.hidden is None
        previous = self.rows

        def work(conn):
            rows, changed = storage.refresh_status(conn)
            changed |= rows != previous
            return rows, changed, storage.inventory(conn) if changed or need_inventory else None

        def ready(result):
            rows, changed, inventory = result
            if inventory is not None:
                self.counts, offline, archived, outside, missing = inventory
                self.hidden = (offline, archived, outside, missing)
                self.hidden_count.setText(
                    f"{offline:,} ocultas por conexión o acceso · {archived:,} retiradas · "
                    f"{outside:,} fuera de ubicaciones configuradas · {missing:,} desaparecidas".replace(",", ".")
                )
            self._render(rows, changed or inventory is not None, notify=changed or (force and notify))

        self._run(work, ready)

    def _list_item(self, row, widget):
        hidden = f" · {self.counts.get(row.id, 0)} ocultas" if row.status != "available" else ""
        item = QListWidgetItem(f"{row.path}  ·  {storage.STATUS[row.status]}{hidden}")
        item.setData(USER, row)
        item.setToolTip(f"{row.path}\n{storage.STATUS[row.status]}\n{row.detail}".rstrip())
        widget.addItem(item)
        return item

    def _render(self, rows, changed, *, notify=True):
        if rows == self.rows and not changed:
            return
        self.rows = rows
        for widget, role in ((self.root_list, "source"), (self.pending_list, "pending")):
            item = widget.currentItem()
            current = item.data(USER).id if item else None
            selected = {item.data(USER).id for item in widget.selectedItems()}
            widget.clear()
            for row in rows:
                if row.role == role:
                    item = self._list_item(row, widget)
                    if row.id == current:
                        widget.setCurrentItem(item, QItemSelectionModel.SelectionFlag.NoUpdate)
                    item.setSelected(row.id in selected)
        self.legacy.setVisible(self.pending_list.count() > 0)
        for kind, fields in self.destination_fields.items():
            destination = self.destination_for(kind)
            path = str(destination.path) if destination else ""
            if path != fields.saved:
                fields.saved = path
                fields.path.setText(path)
            if destination:
                status = storage.STATUS[destination.status]
                if destination.create_on_move:
                    status += " · Se creará con el primer movimiento autorizado."
                elif destination.status != "available":
                    status += f" · {self.counts.get(destination.id, 0)} ocultas"
                fields.status.setText(f"{path}  ·  {status}")
                fields.status.setToolTip(destination.detail)
            else:
                fields.status.setText("Destino por configurar")
                fields.status.setToolTip("")
        self.sync_controls()
        if notify:
            self.changed.emit()

    def sync_controls(self, *_):
        can_edit = not self.closed and not self.editing and self.can_edit()
        sources = self.root_list.selectedItems()
        old = self.pending_list.currentItem()
        self.add_source.setEnabled(can_edit)
        self.relink_source.setEnabled(can_edit and len(sources) == 1)
        self.remove_source.setEnabled(can_edit and bool(sources))
        for kind, fields in self.destination_fields.items():
            destination = self.destination_for(kind)
            fields.pick.setEnabled(can_edit)
            fields.path.setEnabled(can_edit)
            fields.save.setEnabled(can_edit and bool(fields.path.text().strip()))
            fields.relink.setEnabled(can_edit and destination is not None)
            fields.remove.setEnabled(can_edit and destination is not None)
            fields.index.setEnabled(can_edit and destination is not None and destination.status == "available")
        self.retry.setEnabled(not self.closed and not self.editing and not self.checking)
        self.history_button.setEnabled(can_edit)
        for button in (self.mark_source, self.mark_destination, self.mark_remove):
            button.setEnabled(can_edit and old is not None)

    def _configure(self, role, paths, *, adding_source=False, destination_type=DIGITAL_ART):
        def work(conn):
            errors = []
            for path in paths:
                try:
                    storage.configure(conn, role, path, self.paths.data, adding_source=adding_source,
                                      destination_type=destination_type)
                except (OSError, ValueError) as error:
                    errors.append((path, str(error)))
            return storage.configured(conn), errors

        def ready(result):
            rows, errors = result
            self._render(rows, True, notify=False)
            self.refresh(force=True)
            if errors:
                saved = len(paths) - len(errors)
                summary = f"Guardadas {saved} · Sin añadir {len(errors)}"
                self.notice.setText(summary)
                self._show_location_errors(summary, errors)
            else:
                self.notice.setText("Ubicaciones guardadas.")

        self._run(work, ready, editing=True, warning=True)

    def _show_location_errors(self, summary, errors):
        dialog = QMessageBox(QMessageBox.Icon.Warning, "Comprobar ubicaciones", summary, parent=self)
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setDetailedText("\n".join(f"{path} · {error}" for path, error in errors))
        dialog.exec()

    def _pick_source(self):
        try:
            paths, visited = choose_source_folders(int(self.window().winId()), self.source_picker_folder)
        except OSError as error:
            self.notice.setText(str(error))
            QMessageBox.warning(self, "Elegir carpetas", str(error))
            return
        if visited is not None and visited != self.source_picker_folder:
            self.source_picker_folder = visited
            try:
                self.paths.save_source_picker_folder(visited)
            except OSError as error:
                self.notice.setText(f"No se pudo guardar la última carpeta visitada. {error}")
        if paths:
            self._configure("source", paths, adding_source=True)

    def _pick_destination(self, kind=DIGITAL_ART):
        field = self.destination_fields[kind].path
        if path := QFileDialog.getExistingDirectory(self, f"Elegir destino {TYPE_LABELS[kind]}", field.text()):
            field.setText(path)

    def _confirm_target(self, path, kind=DIGITAL_ART):
        return QMessageBox.question(
            self, "Configurar destino", f"¿Usar esta carpeta como destino de {TYPE_LABELS[kind]}?\n{path}",
            YES | NO, NO,
        ) == YES

    def _save_destination(self, kind=DIGITAL_ART):
        if value := self.destination_fields[kind].path.text().strip().strip('"'):
            path = Path(value)
            if self._confirm_target(path, kind):
                self._configure("destination", (path,), destination_type=kind)

    def _classify(self, role):
        item = self.pending_list.currentItem()
        if item:
            location = item.data(USER)
            if role == "source" or self._confirm_target(location.path):
                self._configure(role, (location.path,))

    def _retire(self, location):
        if location and QMessageBox.question(
            self, "Quitar ubicación",
            f"¿Quitar {location.path} de las ubicaciones configuradas?\nSus imágenes se ocultarán de las vistas activas. Se conservarán los archivos y el historial.",
            YES | NO, NO,
        ) == YES:
            def work(conn):
                storage.retire(conn, location)
                return storage.configured(conn)

            def ready(rows):
                self._render(rows, True, notify=False)
                self.refresh(force=True)

            self._run(work, ready, editing=True, warning=True)

    def _retire_source(self):
        sources = tuple(item.data(USER) for item in self.root_list.selectedItems())
        if not sources:
            return
        count = len(sources)
        message = "¿Quitar 1 ubicación de origen?" if count == 1 else f"¿Quitar {count} ubicaciones de origen?"
        if QMessageBox.question(
            self, "Quitar ubicaciones", message + "\nSe conservarán los archivos y el historial.", YES | NO, NO
        ) != YES:
            return

        def work(conn):
            storage.retire_sources(conn, sources)
            return storage.configured(conn)

        def ready(rows):
            self._render(rows, True, notify=False)
            self.refresh(force=True)

        self._run(work, ready, editing=True, warning=True)

    def _retire_pending(self):
        item = self.pending_list.currentItem()
        self._retire(item.data(USER) if item else None)

    def _retire_destination(self, kind=DIGITAL_ART):
        self._retire(self.destination_for(kind))

    def _relink_source(self):
        picked = self.root_list.selectedItems()
        if len(picked) == 1:
            self._relink(picked[0].data(USER))

    def _relink_destination(self, kind=DIGITAL_ART):
        if location := self.destination_for(kind):
            self._relink(location)

    def _relink(self, location):
        dialog = RelinkDialog(location.path, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        target = Path(dialog.path.text().strip().strip('"'))

        def confirm(plan):
            evidence = ("Coincide la identidad de la carpeta." if plan.same_identity else
                        "Se comprobará la huella de cada archivo registrado antes de aplicar.")
            if QMessageBox.question(
                self, "Confirmar vinculación",
                f"{location.path}\n→ {plan.target}\n{plan.count} registros. {evidence}",
                YES | NO, NO,
            ) == YES:
                def work(conn):
                    storage.apply_relink(conn, plan, self.paths.data)
                    return storage.configured(conn)

                def ready(rows):
                    self.notice.setText("Ubicación vinculada. Se conservaron las etiquetas y el historial.")
                    self._render(rows, True, notify=False)
                    self.refresh(force=True)

                self._run(work, ready, editing=True, warning=True)

        self.notice.setText("Comprobando la correspondencia de la ubicación…")
        self._run(lambda conn: storage.prepare_relink(conn, location, target, self.paths.data),
                  confirm, editing=True, warning=True)

    def _history(self):
        if not self.can_edit():
            return

        def load(conn):
            return storage.retired_locations(conn), storage.inventory(conn)[0]

        def show(result):
            dialog = RetiredLocationsDialog(*result, self)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            if dialog.restore_role:
                def restore(conn):
                    storage.restore_history(conn, dialog.selected_id, dialog.restore_role, self.paths.data)
                    return storage.configured(conn)

                def restored(rows):
                    self._render(rows, True, notify=False)
                    self.notice.setText("Ubicación recuperada.")
                    self.refresh(force=True)

                self._run(restore, restored, editing=True, warning=True)
            else:
                def detached(count):
                    self.notice.setText(f"{count} registros desvinculados. Se conservaron sus datos.")
                    self.refresh(force=True)

                self._run(lambda conn: storage.detach_history(conn, dialog.selected_id),
                          detached, editing=True, warning=True)

        self._run(load, show)

    def _index_destination(self, kind=DIGITAL_ART):
        if (destination := self.destination_for(kind)) and destination.status == "available":
            self.scan_destination.emit(destination.path)
