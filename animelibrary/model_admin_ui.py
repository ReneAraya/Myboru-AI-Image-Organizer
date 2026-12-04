"""On-demand, cancellable model verification and release management."""

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox, QFormLayout, QHBoxLayout, QLabel, QMessageBox, QProgressBar, QPushButton, QVBoxLayout, QWidget,
)

from . import model_admin as admin
from .background import TaskPool, submit
from .indexer import ScanCancelled, ScanControl
from .tag_store import AI_SOURCE


class ModelAdminPane(QWidget):
    changed = Signal()
    idle = Signal()
    bytes_received = Signal(int, int)

    def __init__(self, paths, can_edit):
        super().__init__()
        self.paths, self.can_edit = paths, can_edit
        self.pool = TaskPool(self)
        self.pool.setMaxThreadCount(1)
        self.busy = self.closing = False
        self.control = ScanControl()
        self.candidate = None
        self.reports = {}
        layout = QVBoxLayout(self)
        self.choice = QComboBox(accessibleName="Modelo de IA")
        for key, model in admin.MODELS.items():
            self.choice.addItem(model.name, key)
        layout.addWidget(self.choice)
        fields = QFormLayout()
        self.details = {}
        for label in ("Función", "Versión instalada", "Ubicación local", "Estado", "Integridad",
                      "Dispositivo", "Licencia", "Procedencia", "Actualización"):
            widget = QLabel(wordWrap=True, textFormat=Qt.TextFormat.PlainText)
            widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                           | Qt.TextInteractionFlag.TextSelectableByKeyboard)
            self.details[label] = widget
            fields.addRow(label, widget)
        layout.addLayout(fields)
        actions = QHBoxLayout()
        self.verify = QPushButton("Verificar instalación", clicked=self._verify)
        self.search = QPushButton("Buscar actualizaciones", clicked=self._discover)
        self.update = QPushButton("Actualizar…", clicked=self._update)
        self.restore = QPushButton("Restaurar anterior…", clicked=self._restore)
        self.cancel = QPushButton("Cancelar", clicked=lambda: self.control.cancel())
        self.verify.setToolTip("Lee los archivos locales y comprueba las huellas y dependencias sin conexión.")
        self.search.setToolTip("Comprueba solo las revisiones de la fuente aprobada para este modelo.")
        self.update.setToolTip("Instala la revisión anunciada conservando los archivos de la versión anterior.")
        for button in (self.verify, self.search, self.update, self.restore, self.cancel):
            actions.addWidget(button)
        layout.addLayout(actions)
        self.bar = QProgressBar(accessibleName="Descarga de modelo")
        self.bar.hide()
        self.bytes_received.connect(self._progress)
        layout.addWidget(self.bar)
        self.notice = QLabel(wordWrap=True, textFormat=Qt.TextFormat.PlainText)
        layout.addWidget(self.notice)
        self.choice.currentIndexChanged.connect(self._choose)
        self.refresh()

    def _choose(self, _):
        self.candidate = None
        self.notice.clear()
        self.refresh()

    def refresh(self):
        key = self.choice.currentData()
        model = admin.MODELS[key]
        current = admin.installation(self.paths, key)
        report = self.reports.get(key)
        if current.status == "Instalado" and report and current.folder == report.folder:
            current = report
        candidate = ("Fuente no configurada" if key != AI_SOURCE else "Revisión oficial fijada · " + admin.WD_REVISION[:10])
        values = (model.job, current.version, str(current.folder), current.status, current.integrity,
                  current.backend, model.license, model.origin, candidate)
        for field, value in zip(self.details.values(), values, strict=True):
            field.setText(value)
        try:
            restorable = key == AI_SOURCE and admin.can_restore_wd(self.paths)
        except (OSError, ValueError, KeyError, TypeError):
            restorable = False
        self.choice.setEnabled(not self.busy)
        self.verify.setEnabled(not self.busy)
        self.search.setEnabled(not self.busy and key == AI_SOURCE)
        self.update.setEnabled(not self.busy and key == AI_SOURCE and self.candidate is not None)
        self.restore.setEnabled(not self.busy and restorable)
        self.cancel.setVisible(self.busy)

    def _run(self, work, done, message):
        if self.busy or self.closing or not self.can_edit():
            self.notice.setText("Espera a que termine la operación activa.")
            return
        self.busy = True
        self.control = ScanControl()
        check = self.control.check_cancel
        self.notice.setText(message)
        self.refresh()

        def worker():
            try:
                return False, work(check)
            except ScanCancelled:
                return True, None

        def finish(callback, result):
            self.busy = False
            self.bar.hide()
            if not self.closing:
                callback(result)
                self.refresh()
            self.idle.emit()

        def success(result):
            cancelled, value = result
            if cancelled:
                self.notice.setText("Operación cancelada. Puedes volver a intentarlo.")
            else:
                done(value)

        def failure(message):
            self.reports.pop(self.choice.currentData(), None)
            self.notice.setText(message)

        submit(self.pool, worker, lambda result: finish(success, result), lambda error: finish(failure, error))

    def _verify(self):
        source = self.choice.currentData()
        def done(report):
            self.reports[source] = report
            self.notice.setText(report.integrity)
        self._run(lambda check: admin.verify_installation(self.paths, source, check), done, "Verificando los archivos locales…")

    def _discover(self):
        def done(sizes):
            self.candidate = sizes
            self.notice.setText("La instalación coincide con la revisión oficial disponible." if sizes is None else
                                f"Revisión oficial compatible · {sum(sizes.values()) / 1024**2:.1f} MiB.")
        self.candidate = None
        self._run(lambda check: admin.discover_wd(self.paths, check), done, "Consultando la fuente oficial de WD…")

    def _confirm(self, title, message):
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        return QMessageBox.question(self, title, message, yes | no, no) == yes

    def _update(self):
        sizes = self.candidate
        if sizes and self._confirm("Actualizar WD", f"¿Descargar {sum(sizes.values()) / 1024**2:.1f} MiB de SmilingWolf "
                                   "y activar la revisión oficial? Los pesos locales anteriores quedarán disponibles."):
            self.bar.setRange(0, 0)
            self.bar.show()
            self._run(lambda check: admin.install_wd(self.paths, sizes, check, self.bytes_received.emit),
                      self._version_changed, "Descargando y verificando la revisión oficial…")
            if not self.busy:
                self.bar.hide()

    def _restore(self):
        if self._confirm("Restaurar WD", "¿Verificar y activar la instalación anterior de WD?"):
            self._run(lambda check: admin.restore_wd(self.paths, check), self._version_changed, "Verificando la versión anterior…")

    def _version_changed(self, _):
        self.candidate = None
        self.reports.pop(AI_SOURCE, None)
        self.notice.setText("Versión activada para las próximas inferencias.")
        self.changed.emit()

    def _progress(self, received, total):
        if self.busy:
            self.bar.setRange(0, total)
            self.bar.setValue(received)
            self.bar.setFormat(f"{received / 1024**2:.1f} / {total / 1024**2:.1f} MiB")

    def stop(self):
        self.closing = True
        self.control.cancel()
