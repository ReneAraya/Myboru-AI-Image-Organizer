"""Shared commands for selected images in Biblioteca and Organización."""

from collections import Counter
from contextlib import closing
from sqlite3 import Error as SqlError

from PySide6.QtCore import QObject
from PySide6.QtWidgets import QMenu, QMessageBox

from . import selection_tags as tags
from .background import TaskPool, submit
from .database import connect


REMOVE = "Quitar etiquetas de imágenes seleccionadas"
RETAG = "Volver a etiquetar imágenes seleccionadas"
RESTORE = "Restaurar última retirada de etiquetas"


class SelectionTagActions(QObject):
    def __init__(self, window, database, available, operating, changed, launch):
        super().__init__(window)
        self.window, self.database, self.available = window, database, available
        self.operating, self.changed, self.launch = operating, changed, launch
        self.pool = TaskPool(self)
        self.pool.setMaxThreadCount(1)

    def bind(self, button, selected, *, selected_ids=None):
        def ids():
            return tuple(selected_ids()) if selected_ids is not None else tuple(entry.id for entry in selected())

        def remove_selected():
            try:
                entries = selected()
            except (OSError, SqlError, ValueError) as error:
                self._notice(str(error))
                return
            self.remove(entries)

        menu = QMenu(button)
        menu.setToolTipsVisible(True)
        remove = menu.addAction(REMOVE + "…", remove_selected)
        remove.setToolTip("Retira únicamente las etiquetas descriptivas automáticas y permite restaurarlas.")
        retag = menu.addAction(RETAG + "…", lambda: self.analyze(ids(), force=True))
        retag.setToolTip("Vuelve a ejecutar los modelos locales para la selección.")
        restore = menu.addAction(RESTORE + "…", self.restore)
        restore.setToolTip("Recupera las etiquetas guardadas en la última retirada del catálogo.")

        def update():
            available = self.available()
            has_selection = available and bool(ids())
            remove.setEnabled(has_selection)
            retag.setEnabled(has_selection)
            restore.setEnabled(available)

        menu.aboutToShow.connect(update)
        button.setMenu(menu)
        update()

    def _notice(self, message):
        self.window.statusBar().showMessage(message, 9000)

    def _run(self, work, ready):
        if not self.available():
            self._notice("Espera a que termine la operación activa.")
            return
        self.operating(True)

        def query():
            with closing(connect(self.database)) as conn:
                return work(conn)

        def done(payload, callback):
            self.operating(False)
            callback(payload)

        submit(self.pool, query, lambda result: done(result, ready), lambda error: done(error, self._notice))

    def _confirm(self, title, message):
        return QMessageBox.question(
            self.window, title, message, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes

    def remove(self, entries):
        selection = tuple(sorted((entry.id, entry.digest) for entry in entries))
        if selection:
            self._run(lambda conn: tags.removal_preview(conn, selection), self._confirm_removal)

    def _confirm_removal(self, preview):
        if not preview.automatic:
            self._notice("La selección no tiene etiquetas descriptivas automáticas disponibles.")
            return
        counts = Counter(row[3] for row in preview.automatic)
        sources = "\n".join(f"{title} · {counts[source]}" for source, title in tags.AUTOMATIC_MODELS.items()
                            if counts[source])
        message = (f"Imágenes afectadas · {preview.images}\nEtiquetas automáticas que se quitarán · "
                   f"{len(preview.automatic)}\nEtiquetas manuales que se conservarán · {preview.manual}\n\n"
                   f"{sources}\n\nPuedes recuperar esta retirada desde el mismo menú.")
        if self._confirm(REMOVE, message):
            self._run(lambda conn: tags.remove(conn, preview), self._removed)

    def _removed(self, count):
        self.changed()
        self._notice(f"Etiquetas automáticas retiradas · {count}")

    def restore(self):
        self._run(tags.last_removal, self._confirm_restore)

    def _confirm_restore(self, batch):
        if batch is None:
            self._notice("No hay retiradas de etiquetas pendientes de restauración.")
            return
        message = (f"Imágenes · {batch['images']}\nEtiquetas archivadas · {batch['tags']}\n"
                   f"Fecha de retirada · {batch['removed_at']} UTC\n\n"
                   "Se recuperarán las etiquetas faltantes de las imágenes que conserven la misma huella.")
        if self._confirm(RESTORE, message):
            self._run(lambda conn: tags.restore(conn, batch["id"]), self._restored)

    def _restored(self, result):
        restored, existing, changed = result
        self.changed()
        self._notice(f"Etiquetas restauradas · {restored} · Ya presentes · {existing} · Archivos cambiados · {changed}")

    def analyze(self, ids, *, force, pick=None):
        def collect(conn):
            selection = pick(conn) if pick is not None else ids
            return tags.analysis_selection(conn, selection)

        def ready(entries):
            if entries:
                self.launch(entries, force=force)
            else:
                self._notice("No hay imágenes disponibles en el alcance elegido.")

        self._run(collect, ready)
