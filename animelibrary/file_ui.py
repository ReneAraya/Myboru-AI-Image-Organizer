from contextlib import closing
from os import scandir
from pathlib import Path
from threading import Event

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QObject, Qt, Signal
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout, QHeaderView, QLabel,
    QMessageBox, QPushButton, QTableView, QToolButton, QVBoxLayout,
)

from .background import TaskPool, submit
from .database import connect
from .file_ops import MOVEMENT_LIMIT, FileOperations, FileProgress, FileResult, move_destination
from .indexer import ScanControl
from .organization import approved_targets, assign, group_reorganization_targets, series_for_image_label
from .win_actions import require_recycle_bin


TITLES = {"move": "Mover imágenes", "undo": "Deshacer operación", "recycle": "Enviar a la Papelera"}
STATES = {
    "complete": "Completada", "failed": "Falló", "skipped": "Omitida",
    "attention": "Revisar", "working": "En curso", "planned": "Pendiente",
}


class OperationTable(QAbstractTableModel):
    def __init__(self, rows, parent):
        super().__init__(parent)
        self.rows = rows

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else 3

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if index.isValid() and role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return self.rows[index.row()][index.column()]
        return None

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return ("Origen", "Destino", "Estado")[section]
        return None


def _table(rows, parent):
    table = QTableView()
    table.setModel(OperationTable(rows, table))
    table.verticalHeader().hide()
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    table.setWordWrap(False)
    table.setAlternatingRowColors(True)
    return table


def _accessible_destination(folder, data):
    path = move_destination(folder, data)
    with scandir(path):
        return path


class DestinationDialog(QDialog):
    def __init__(self, parent, initial, recent, data):
        super().__init__(parent)
        self.initial, self.data = initial, data
        self.setWindowTitle("Carpeta de destino")
        self.resize(620, 130)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Elige un destino reciente, introduce una ruta o examina carpetas."))
        row = QHBoxLayout()
        self.recent = QComboBox()
        self.recent.setEditable(True)
        self.recent.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.recent.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.recent.setAccessibleName("Destinos recientes")
        self.recent.addItems([str(path) for path in recent])
        self.recent.setEditText(str(initial))
        self.path = self.recent.lineEdit()
        self.path.setAccessibleName("Ruta de destino")
        row.addWidget(self.recent, 1)
        browse = QPushButton("Examinar…")
        browse.setToolTip("Abre el selector de Windows en la última carpeta de destino.")
        browse.clicked.connect(self._browse)
        row.addWidget(browse)
        layout.addLayout(row)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.next_button = box.button(QDialogButtonBox.StandardButton.Ok)
        self.next_button.setText("Elegir destino")
        self.next_button.setToolTip("Valida la carpeta para preparar la confirmación del movimiento.")
        box.button(QDialogButtonBox.StandardButton.Cancel).setText("Cancelar")
        self.path.textChanged.connect(lambda value: self.next_button.setEnabled(bool(value.strip())))
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        layout.addWidget(box)

    def _browse(self):
        try:
            start = _accessible_destination(self.destination(), self.data)
        except (ValueError, OSError):
            start = self.initial
        path = QFileDialog.getExistingDirectory(self, "Carpeta de destino", str(start))
        if path:
            self.path.setText(path)

    def accept(self):
        try:
            _accessible_destination(self.destination(), self.data)
        except (ValueError, OSError):
            QMessageBox.warning(self, "Carpeta de destino",
                                "El destino ya no está disponible o no es accesible. Elige otra carpeta.")
            return
        super().accept()

    def destination(self):
        return Path(self.path.text().strip().strip('"'))


class PreviewDialog(QDialog):
    def __init__(self, plan, parent, *, proposal=None):
        super().__init__(parent)
        title = "Organizar por anime" if plan.organization_root else TITLES[plan.kind]
        self.setWindowTitle("Aprobar propuestas" if proposal is not None else title)
        self.resize(850, 455)
        layout = QVBoxLayout(self)
        if proposal is None:
            summary = f"Se pueden mover {plan.eligible} de {len(plan.steps)} imágenes."
        else:
            summary = f"{len(proposal.entries)} propuestas para {proposal.series.name}. El movimiento se confirma por separado."
            if proposal.excluded_photos:
                summary += f"\n{proposal.excluded_photos} imágenes de Vida real excluidas."
            if plan.eligible != len(plan.steps):
                summary += "\nRevisa los destinos con problemas antes de aprobar la selección."
        label = QLabel(summary)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        layout.addWidget(label)
        if plan.organization_root:
            root = QLabel(str(plan.organization_root))
            root.setTextFormat(Qt.TextFormat.PlainText)
            root.setWordWrap(True)
            layout.addWidget(root)
        rows = [
            (str(step.origin), str(step.destination or "Papelera de reciclaje"),
             step.problem or ("Nombre alternativo por conflicto"
                              if plan.organization_root and step.destination.name != step.origin.name else "Lista"))
            for step in plan.steps
        ]
        layout.addWidget(_table(rows, self))
        self.authorize = QCheckBox("Autorizo mover las imágenes a las carpetas fuera de las raíces seleccionadas.")
        self.authorize.setToolTip("Autoriza las rutas fuera de los orígenes que aparecen en la revisión.")
        if proposal is not None and proposal.conflicts:
            conflicts = len({image_id for image_id, _ in proposal.conflicts})
            self.authorize.setText(f"Autorizo cambiar las confirmaciones de anime de {conflicts} imágenes. Se conservan sus etiquetas.")
            self.authorize.setToolTip("Confirma el cambio de las asignaciones de anime existentes.")
        needs_authorization = plan.outside if proposal is None else bool(proposal.conflicts)
        if needs_authorization:
            layout.addWidget(self.authorize)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        button = box.button(QDialogButtonBox.StandardButton.Ok)
        if proposal is None:
            button.setText("Confirmar movimiento")
            button.setToolTip("Ejecuta los cambios de ruta que se muestran en la revisión.")
            eligible = bool(plan.eligible)
        else:
            button.setText("Aprobar propuestas")
            button.setToolTip("Guarda las asignaciones y sus destinos propuestos.")
            eligible = bool(plan.eligible) and plan.eligible == len(plan.steps)
        button.setEnabled(eligible and not needs_authorization)
        button.setAutoDefault(False)
        self.authorize.toggled.connect(lambda checked: button.setEnabled(eligible and checked))
        cancel = box.button(QDialogButtonBox.StandardButton.Cancel)
        cancel.setText("Cancelar")
        cancel.setDefault(True)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        layout.addWidget(box)


class ResultDialog(QDialog):
    def __init__(self, result, parent):
        super().__init__(parent)
        self.setWindowTitle("Resultado de la operación")
        self.resize(870, 450)
        layout = QVBoxLayout(self)
        done = sum(row["state"] == "complete" for row in result.rows)
        note = {"cancelled": " · Cancelada", "interrupted": " · Interrumpida", "running": " · En curso"}.get(result.state, "")
        layout.addWidget(QLabel(f"{done} de {len(result.rows)} imágenes procesadas · Registro {result.operation_id}{note}"))
        rows = []
        for row in result.rows:
            detail = STATES[row["state"]]
            if row["detail"]:
                detail += f" · {row['detail']}"
            rows.append((row["origin"], row["destination"] or "Papelera de reciclaje", detail))
        layout.addWidget(_table(rows, self))
        close = QPushButton("Cerrar")
        close.setToolTip("Cierra el informe de la operación.")
        close.clicked.connect(self.accept)
        layout.addWidget(close, alignment=Qt.AlignmentFlag.AlignRight)


class HistoryDialog(QDialog):
    def __init__(self, database, parent):
        super().__init__(parent)
        self.database = database
        self.index = 0
        self.resume_id = None
        self.setWindowTitle("Historial de archivos")
        self.resize(850, 450)
        layout = QVBoxLayout(self)
        self.table = _table([], self)
        self.table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        layout.addWidget(self.table)
        row = QHBoxLayout()
        self.before = QPushButton("← Anterior")
        self.before.setToolTip("Muestra las operaciones más recientes de la página anterior.")
        self.after = QPushButton("Siguiente →")
        self.after.setToolTip("Muestra operaciones anteriores del historial.")
        self.before.clicked.connect(lambda: self._page(self.index - 1))
        self.after.clicked.connect(lambda: self._page(self.index + 1))
        row.addWidget(self.before)
        row.addWidget(self.after)
        row.addStretch()
        self.details = QPushButton("Ver archivos")
        self.details.setToolTip("Muestra el resultado de cada archivo de la operación seleccionada.")
        self.resume = QPushButton("Reanudar lote…")
        self.resume.setToolTip("Revisa los archivos pendientes del lote seleccionado.")
        self.details.clicked.connect(self._details)
        self.resume.clicked.connect(self._resume)
        row.addWidget(self.details)
        row.addWidget(self.resume)
        layout.addLayout(row)
        self.table.doubleClicked.connect(lambda _: self._details())
        self._page(0)

    def _page(self, index):
        with closing(connect(self.database)) as conn:
            records = conn.execute(
                """SELECT o.*, j.root, EXISTS (SELECT 1 FROM file_operation_items i
                    WHERE i.operation_id=o.id AND i.state='planned') AS remaining
                    FROM file_operations o LEFT JOIN organization_jobs j ON j.operation_id=o.id
                    ORDER BY o.id DESC LIMIT 61 OFFSET ?""", (index * 60,),
            ).fetchall()
        self.records = records[:60]
        self.index = index
        rows = [
            (f"#{r['id']} · {r['started_at']}", r["root"] or TITLES[r["kind"]],
             {"complete": "Completada", "cancelled": "Cancelada", "interrupted": "Interrumpida",
              "running": "En curso"}[r["state"]])
            for r in self.records
        ]
        model = OperationTable(rows, self.table)
        old = self.table.model()
        self.table.setModel(model)
        old.deleteLater()
        self.table.selectionModel().selectionChanged.connect(self._selection)
        self.before.setEnabled(index > 0)
        self.after.setEnabled(len(records) > 60)
        self._selection()

    def _current(self):
        selected = self.table.selectionModel().selectedRows()
        return self.records[selected[0].row()] if selected else None

    def _selection(self):
        job = self._current()
        self.details.setEnabled(job is not None)
        self.resume.setEnabled(bool(job and job["root"] and job["remaining"]
                                    and job["state"] in ("cancelled", "interrupted")))

    def _details(self):
        job = self._current()
        if not job:
            return
        with closing(connect(self.database)) as conn:
            rows = conn.execute("SELECT * FROM file_operation_items WHERE operation_id=? ORDER BY image_id",
                                (job["id"],)).fetchall()
        ResultDialog(FileResult(job["id"], job["state"], rows), self).exec()

    def _resume(self):
        job = self._current()
        if job and self.resume.isEnabled():
            self.resume_id = job["id"]
            self.accept()


class FileActions(QObject):
    changed = Signal(object)
    recycled = Signal(object)
    idle = Signal()
    progress = Signal(object)

    def __init__(self, window, paths, roots, allowed):
        super().__init__(window)
        self.window, self.paths, self.roots, self.allowed = window, paths, roots, allowed
        self.pool = TaskPool(self)
        self.pool.setMaxThreadCount(1)
        self.active = False
        self.closing = False
        self.cancelled = Event()
        self.control = ScanControl()
        self._movement = None
        self._paused = False
        self.progress.connect(self._show_progress, Qt.ConnectionType.QueuedConnection)
        self._recycle_failures = None
        self._recycle_details = QToolButton()
        self._recycle_details.setText("Archivos sin enviar…")
        self._recycle_details.setToolTip("Muestra las rutas que fallaron al enviar y el motivo.")
        self._recycle_details.clicked.connect(self._show_recycle_failures)
        self.window.statusBar().addPermanentWidget(self._recycle_details)
        self._recycle_details.hide()

    def move(self, ids, *, preferred=None):
        if not self._available():
            return
        ids = tuple(dict.fromkeys(ids))
        if len(ids) > MOVEMENT_LIMIT:
            self.window.statusBar().showMessage(
                f"Hay {len(ids)} imágenes seleccionadas. Elige hasta {MOVEMENT_LIMIT} por movimiento.", 10000,
            )
            return
        dialog = DestinationDialog(self.window, preferred or self._manual_start(),
                                   self.paths.load_manual_destinations(), self.paths.data)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            destination = dialog.destination()
            self._prepare(lambda service: service.plan("move", ids, destination), ready=self._confirm_move)

    def propose_real_move(self, ids):
        self._prepare(lambda service: service.plan_real_move(ids), ready=self._confirm_move)

    def _manual_start(self):
        saved = self.paths.load_manual_destination()
        if saved is not None:
            try:
                return _accessible_destination(saved, self.paths.data)
            except (OSError, ValueError):
                self.window.statusBar().showMessage(
                    "El último destino manual ya no está disponible. Se abrió otra carpeta.", 10000
                )
        for candidate in self.roots():
            try:
                return move_destination(candidate, self.paths.data)
            except (ValueError, OSError):
                continue
        return self.paths.project_root

    def _confirm_move(self, plan):
        if self.closing:
            self._finish()
            return
        if not plan.eligible:
            self._error("No se puede mover ninguna imagen. " + plan.steps[0].problem)
            return
        folder = plan.steps[0].destination.parent
        selected = len(plan.steps)
        message = (f"¿Mover la imagen seleccionada a esta carpeta?\n{folder}" if selected == 1 else
                   f"¿Mover las {selected} imágenes seleccionadas a esta carpeta?\n{folder}")
        renamed = sum(not step.problem and step.destination.name != step.origin.name for step in plan.steps)
        if renamed:
            message += f"\nSe usarán nombres alternativos para {renamed} archivos en conflicto."
        if skipped := selected - plan.eligible:
            message += f"\nSe omitirán {skipped} archivos que no se pueden mover."
        if plan.outside:
            message += "\nAl confirmar, autorizas el destino fuera de las carpetas de origen."
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        if QMessageBox.question(self.window, "Confirmar movimiento", message, yes | no, no) != yes or self.closing:
            self._finish()
            return
        self._execute(plan, authorized=True, ready=self._manual_move_result)

    def _manual_move_result(self, result):
        completed = next((row for row in result.rows if row["state"] == "complete"), None)
        if completed is not None:
            try:
                self.paths.save_manual_destination(Path(completed["destination"]).parent)
            except OSError:
                if not self.closing:
                    QMessageBox.warning(self.window, "Destinos recientes",
                                        "El movimiento terminó, pero no se pudo guardar su destino.")
        self._result(result)

    def organize(self, root, *, proposal=None, approved=None):
        if proposal is None:
            self._prepare(lambda service: service.plan_organization(
                approved_targets(service.conn, root, MOVEMENT_LIMIT), root
            ))
            return

        def plan(service):
            if series_for_image_label(service.conn, *proposal.origin) != proposal.series:
                raise ValueError("El anime o su carpeta cambiaron. Vuelve a revisar las propuestas.")
            targets = ({"image_id": entry.id, "digest": entry.digest, "folder": proposal.series.folder}
                       for entry in proposal.entries)
            return service.plan_organization(targets, root)

        self._prepare(plan, ready=lambda preview: self._approve_proposal(preview, proposal, approved))

    def _approve_proposal(self, plan, proposal, approved):
        if self.closing:
            self._finish()
            return
        preview = PreviewDialog(plan, self.window, proposal=proposal)
        if (preview.exec() != QDialog.DialogCode.Accepted or self.closing
                or plan.eligible != len(plan.steps) or (proposal.conflicts and not preview.authorize.isChecked())):
            self._finish()
            return

        def save(service):
            assign(service.conn, proposal.entries, proposal.series, label_origin=proposal.origin,
                   reviewed_conflicts=proposal.conflicts, expected_folder=proposal.series.folder)

        def saved(_):
            self._finish()
            if not self.closing and approved is not None:
                approved(proposal)

        submit(self.pool, lambda: self._work((), save), saved, self._error)

    def reorganize_group(self, root, group_id):
        def plan(service):
            targets = tuple(group_reorganization_targets(service.conn, root, group_id, MOVEMENT_LIMIT))
            if not targets:
                raise ValueError("No hay imágenes disponibles de este grupo por reorganizar en el destino.")
            return service.plan_organization(targets, root)

        self._prepare(plan)

    def history(self):
        if not self._available():
            return
        dialog = HistoryDialog(self.paths.database, self.window)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.resume_id is not None:
            self._prepare(lambda service: service.plan_resume(dialog.resume_id))

    def recycle(self, ids, *, confirm=True):
        if not confirm and (QApplication.activeModalWidget() or QApplication.activePopupWidget()
                            or any(dialog.isVisible() for dialog in self.window.findChildren(QDialog))):
            return
        if not self._available(quiet=True):
            return
        self._recycle_details.hide()
        self._recycle_failures = None

        def prepare(service):
            require_recycle_bin()
            return service.plan("recycle", ids)

        roots = tuple(self.roots())
        self.active = True
        ready = self._confirm_recycle if confirm else self._execute_recycle
        submit(self.pool, lambda: self._work(roots, prepare), ready, self._recycle_error)

    def _confirm_recycle(self, plan):
        if self.closing:
            self._finish()
            return
        eligible = plan.eligible
        if not eligible:
            self._execute_recycle(plan)
            return
        question = ("¿Enviar 1 imagen a la Papelera de reciclaje?" if eligible == 1 else
                    f"¿Enviar {eligible} imágenes a la Papelera de reciclaje?")
        skipped = len(plan.steps) - eligible
        if skipped:
            question += f"\nSe omitirán {skipped} de las imágenes seleccionadas."
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        if QMessageBox.question(self.window, TITLES["recycle"], question, yes | no, no) != yes or self.closing:
            self._finish()
            return
        self._execute_recycle(plan)

    def _execute_recycle(self, plan):
        if self.closing:
            self._finish()
            return
        self.window.statusBar().showMessage("Enviando imágenes a la Papelera…")
        self._execute(plan, authorized=True, ready=self._recycle_result, failed=self._recycle_error)

    def _recycle_result(self, result):
        self._finish_progress()
        completed = {row["image_id"] for row in result.rows if row["state"] == "complete"}
        if completed:
            self.recycled.emit(completed)
        if not self.closing:
            count = len(completed)
            remaining = len(result.rows) - count
            message = "1 imagen enviada a la Papelera." if count == 1 else f"{count} imágenes enviadas a la Papelera."
            if remaining:
                failures = tuple(row for row in result.rows if row["state"] != "complete")
                first = failures[0]
                detail = first["detail"] or STATES[first["state"]]
                message = f"{message} Sin enviar {remaining}. {Path(first['origin']).name} · {detail}"
                self._recycle_failures = FileResult(result.operation_id, result.state, failures)
                self._recycle_details.show()
                self.window.banners.problem("files", "Envío a la Papelera parcial",
                                             f"{remaining} sin enviar.", details=self._show_recycle_failures)
            self.window.statusBar().showMessage(message, 10000 if remaining else 5000)
        self._finish()

    def _show_recycle_failures(self):
        if self._recycle_failures is not None:
            dialog = ResultDialog(self._recycle_failures, self.window)
            dialog.setWindowTitle("Archivos sin enviar a la Papelera")
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            dialog.show()

    def _recycle_error(self, message):
        self._finish_progress()
        if not self.closing:
            self.window.banners.problem("files", "Envío a la Papelera detenido",
                                         "Consulta el motivo en los detalles.", details=message)
            self.window.statusBar().showMessage(f"No se pudo enviar a la Papelera. {message}", 10000)
        self._finish()

    def undo(self):
        self._prepare(lambda service: service.plan_undo())

    def undo_latest(self):
        self._prepare(lambda service: service.plan_undo(include_recycle=True),
                      ready=self._undo_now, failed=self._undo_error, quiet=True)

    def _undo_now(self, plan):
        if self.closing:
            self._finish()
        elif not plan.eligible:
            self._undo_error(plan.steps[0].problem)
        else:
            self._execute(plan, authorized=True, ready=self._undo_result, failed=self._undo_error)

    def _undo_result(self, result):
        self._finish_progress()
        restored = {row["image_id"] for row in result.rows if row["state"] == "complete"}
        self.changed.emit(restored)
        if not self.closing:
            self._result_notice(result, restored=True)
        self._finish()

    def _undo_error(self, message):
        self._finish_progress()
        if not self.closing:
            self.window.banners.problem("files", "No se pudo deshacer",
                                         "Consulta el motivo en los detalles.", details=message)
            self.window.statusBar().showMessage(f"No se pudo deshacer. {message}", 10000)
        self._finish()

    def _available(self, *, quiet=False):
        if self.closing:
            return False
        if self.active or not self.allowed():
            message = "Espera a que termine la operación activa."
            if quiet:
                self.window.statusBar().showMessage(message, 5000)
            else:
                QMessageBox.information(self.window, "Archivos", message)
            return False
        return True

    def _work(self, roots, action):
        with closing(connect(self.paths.database)) as conn:
            return action(FileOperations(conn, self.paths.data, roots))

    def _prepare(self, action, *, ready=None, failed=None, quiet=False):
        if not self._available(quiet=quiet):
            return
        roots = tuple(self.roots())
        self.active = True
        self.window.banners.process("files", "Archivos", "Preparando vista previa", fill=True)

        def prepared(plan):
            self.window.banners.finish("files")
            (ready or self._preview)(plan)

        submit(self.pool, lambda: self._work(roots, action), prepared, failed or self._error)

    def _preview(self, plan):
        if self.closing:
            self._finish()
            return
        preview = PreviewDialog(plan, self.window)
        if preview.exec() != QDialog.DialogCode.Accepted:
            self._finish()
            return
        self._execute(plan, authorized=preview.authorize.isChecked())

    def _execute(self, plan, *, authorized, ready=None, failed=None):
        self.cancelled.clear()
        self.control = ScanControl()
        self._paused = False
        title = "Organizar por anime" if plan.organization_root else TITLES[plan.kind]
        total = len(plan.steps) if plan.resume_id is None else None
        self._movement = title, FileProgress(0, total, omitted=len(plan.steps) - plan.eligible)
        self.window.banners.resolve("files")
        self._movement_progress()
        submit(self.pool, lambda: self._work(
            (), lambda service: service.run(plan, authorized, self.cancelled.is_set,
                                             checkpoint=lambda: self.control.checkpoint(lambda: None),
                                             report_files=self.progress.emit)
        ), ready or self._result, failed or self._error)

    def _pause(self):
        self._paused = not self._paused
        if self._paused:
            self.control.pause()
        else:
            self.control.resume()
        self._movement_progress()

    def _cancel(self):
        self.cancelled.set()
        self.control.cancel()
        self._movement_progress()

    def _show_progress(self, totals):
        if self._movement is not None:
            self._movement = self._movement[0], totals
            self._movement_progress()

    def _movement_progress(self):
        if self._movement is not None and not self.closing:
            title, totals = self._movement
            status = "cancelling" if self.cancelled.is_set() else "paused" if self._paused else "running"
            errors = f"{totals.errors} errores"
            if totals.omitted:
                errors += f" · {totals.omitted} omitidas"
            self.window.banners.process("files", title, errors, status=status, fill=True,
                                        count=totals.completed, total=totals.total, pause=self._pause,
                                        cancel=self._cancel)

    def _result(self, result):
        self._finish_progress()
        self.changed.emit({
            row["image_id"] for row in result.rows if row["state"] in ("complete", "attention")
        })
        if not self.closing:
            self._result_notice(result)
        self._finish()

    def _result_notice(self, result, *, restored=False):
        done = sum(row["state"] == "complete" for row in result.rows)
        remaining = len(result.rows) - done
        if remaining or result.state == "cancelled":
            title = "Operación cancelada" if result.state == "cancelled" else "Operación de archivos parcial"
            errors = sum(row["state"] in ("failed", "attention") for row in result.rows)
            self.window.banners.problem(
                "files", title, f"{done} / {len(result.rows)} completadas · {errors} errores"
                f" · {remaining - errors} pendientes u omitidas.",
                details=lambda: self._result_details(result),
            )
        else:
            images = "imagen" if done == 1 else "imágenes"
            message = (f"Imágenes restauradas {done} de {len(result.rows)}." if restored else
                       f"Operación completada · {done} {images}.")
            self.window.statusBar().showMessage(message, 5500)

    def _result_details(self, result):
        dialog = ResultDialog(result, self.window)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.show()

    def _error(self, message):
        self._finish_progress()
        if not self.closing:
            self.window.banners.problem("files", "Operación de archivos detenida",
                                        "Consulta el motivo antes de volver a intentarlo.", details=message)
        self._finish()

    def _finish_progress(self):
        self._movement = None
        self.window.banners.finish("files")

    def _finish(self):
        self.window.banners.finish("files")
        self.active = False
        self.idle.emit()

    def restore_journal(self):
        with closing(connect(self.paths.database)) as conn:
            pending = conn.execute(
                """SELECT 1 FROM file_operations o WHERE state='running'
                   OR EXISTS (SELECT 1 FROM file_operation_items i
                              WHERE i.operation_id=o.id AND i.state='working') LIMIT 1"""
            ).fetchone()
        if pending:
            self.active = True
            submit(self.pool, lambda: self._work((), lambda service: service.recover()),
                   self._recovered, self._error)

    def _recovered(self, ids):
        self.changed.emit(ids)
        self._finish()

    def stop(self):
        self.closing = True
        self._cancel()
