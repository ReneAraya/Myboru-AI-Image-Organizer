import json
from collections import OrderedDict
from contextlib import closing
from dataclasses import replace

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QAbstractItemView, QListWidget, QListWidgetItem, QMenu, QMessageBox, QPushButton,
    QToolButton, QVBoxLayout, QWidget,
)

from .analysis_store import GENERAL_LABEL_COUNT
from .background import TaskPool, submit
from .content_rating import LEVELS, rating_for, set_rating
from .database import connect
from .general_labels import SOURCE as GENERAL_SOURCE
from .image_types import REAL_LIFE, TYPE_LABELS, TYPE_TAG_KEYS, UNCLASSIFIED, image_label_names
from .organization import REVIEW, visual_identification_state
from .library_widgets import tag_button
from .siglip import CATEGORY_TITLES, score_comparison
from .tagging import normalized_tag
from .tag_store import (
    KIND_NAMES, MODEL_NAMES, confirm_label, edit_label, labels_for, needs_review, remove_label, set_review,
)


class LabelDialog(QDialog):
    def __init__(self, parent=None, label=None):
        super().__init__(parent)
        self.setWindowTitle("Editar etiqueta" if label else "Añadir etiqueta")
        layout = QFormLayout(self)
        self.kind = QComboBox()
        for key, label_text in KIND_NAMES.items():
            self.kind.addItem(label_text, key)
        self.kind.setCurrentIndex(self.kind.findData(label.kind if label else "visual"))
        self.name = QLineEdit(label.name if label else "")
        self.name.setMaxLength(240)
        self.name.setPlaceholderText("blue_eyes")
        layout.addRow("Categoría", self.kind)
        layout.addRow("Etiqueta", self.name)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save |
                                   QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("Guardar")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Cancelar")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)
        self.name.setFocus()


class TagEditor(QWidget):
    changed = Signal()
    search_tag = Signal(str)
    presentation_changed = Signal(object)
    labels_loaded = Signal(object, object)

    def __init__(self, database, parent=None, *, content_rating=False):
        super().__init__(parent)
        self.database = database
        self.content_rating = content_rating
        self.entry = None
        self.pool = TaskPool(self)
        self.pool.setMaxThreadCount(1)
        self._generation = 0
        self._snapshots = OrderedDict()
        self.pending = self._loaded = False
        self.diagnostic = None
        self.active_tags = set()
        self.buttons = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        if self.content_rating:
            self.rating_label = QLabel("Sin clasificar")
            self.rating_label.setWordWrap(True)
            layout.addWidget(self.rating_label)
            self.rating_button = QPushButton("Cambiar clasificación…")
            self.rating_button.setToolTip("Elige una clasificación de contenido para la imagen.")
            menu = QMenu(self.rating_button)
            menu.setToolTipsVisible(True)
            for code, label in LEVELS.items():
                action = menu.addAction(label)
                action.triggered.connect(lambda _, level=code: self._set_rating(level))
            menu.addSeparator()
            self.reset_rating = menu.addAction("Quitar corrección manual")
            self.reset_rating.setToolTip("Recupera la clasificación automática cuando corresponda.")
            self.reset_rating.triggered.connect(lambda: self._set_rating(None))
            self.rating_button.setMenu(menu)
            layout.addWidget(self.rating_button)

        heading = QLabel("Etiquetas")
        heading.setObjectName("sectionTitle")
        layout.addWidget(heading)
        self.labels = QListWidget()
        self.labels.setAccessibleName("Etiquetas de la imagen")
        self.labels.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.labels.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        layout.addWidget(self.labels, 1)

        first = QHBoxLayout()
        self.add_button = QPushButton("Añadir")
        self.add_button.setToolTip("Añade una etiqueta manual a la imagen abierta.")
        first.addWidget(self.add_button)
        first.addStretch()
        self.add_button.clicked.connect(lambda: self._edit(None))
        layout.addLayout(first)

        self.review = QPushButton("Marcar para revisión")
        self.review.setToolTip("Cambia el estado de revisión de las etiquetas de esta imagen.")
        self.review.clicked.connect(self._toggle_review)
        layout.addWidget(self.review)
        self.diagnostic_button = QPushButton("Diagnóstico de tipo…")
        self.diagnostic_button.setToolTip("Consulta la evaluación guardada para esta versión de la imagen.")
        self.diagnostic_button.clicked.connect(self._show_type_diagnostic)
        self.diagnostic_button.hide()
        layout.addWidget(self.diagnostic_button)
        self._sync()

    def set_active_tags(self, active):
        self.active_tags = active
        for label, button in self.buttons:
            name = normalized_tag(label.name)
            button.setChecked(
                (False, None, name) in active or (False, label.kind, name) in active
            )

    def _tag_menu(self, label, anchor):
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        edit = menu.addAction("Editar etiqueta")
        edit.setToolTip("Corrige el nombre o la categoría de la etiqueta.")
        remove = menu.addAction("Quitar etiqueta")
        remove.setToolTip("Oculta la etiqueta de esta imagen.")
        confirm = menu.addAction("Confirmar etiqueta")
        confirm.setToolTip("Guarda la etiqueta como confirmada manualmente.")
        confirm.setEnabled(not label.manual)
        picked = menu.exec(anchor.mapToGlobal(anchor.rect().bottomLeft()))
        if picked is edit:
            self._edit(label)
        elif picked is remove:
            self._apply(lambda conn: remove_label(conn, self.entry.id, label.id))
        elif picked is confirm:
            self._apply(lambda conn: confirm_label(conn, self.entry.id, label.id))

    def set_entry(self, entry):
        self.entry = entry
        self._refresh()

    def invalidate(self):
        self._snapshots.clear()
        if self.entry is not None:
            self._refresh()

    def busy(self):
        return bool(self.pool.activeThreadCount())

    def _add_read_only_label(self, text, object_name, detail=""):
        badge = QLabel(text)
        badge.setObjectName(object_name)
        badge.setTextFormat(Qt.TextFormat.PlainText)
        badge.setToolTip(detail)
        item = QListWidgetItem(text)
        item.setSizeHint(badge.sizeHint())
        self.labels.addItem(item)
        self.labels.setItemWidget(item, badge)

    def _show_type_diagnostic(self):
        if self.entry is None:
            return
        dialog = QMessageBox(self)
        dialog.setWindowTitle("Diagnóstico de tipo visual")
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        if self.diagnostic is None:
            dialog.setText("No hay datos de diagnóstico para la versión abierta de la imagen.")
        else:
            result, reason = self.diagnostic
            current = f"Tipo actual · {TYPE_LABELS[result['image_type']]}"
            if result["image_type_source"] == "manual":
                current += " · Manual"
            status = result["prediction_status"]
            if status is None:
                dialog.setText(current)
                dialog.setInformativeText("SigLIP 2 aún no tiene un resultado guardado para esta versión de la imagen.")
            else:
                method, date = result["method"], result["analyzed_at"]
                heading = f"{current}\nCriterio · {method}\nAnálisis · {date} UTC"
                if status == "error":
                    dialog.setText(heading)
                    dialog.setInformativeText("El análisis falló antes de generar puntuaciones.")
                    if result["message"]:
                        dialog.setDetailedText(result["message"])
                else:
                    category = result["category"]
                    candidate = CATEGORY_TITLES.get(category, category or "Sin candidata")
                    dialog.setText(f"{heading}\nCandidata · {candidate}")
                    self._show_prediction_details(dialog, result, reason)
        dialog.exec()

    def _show_prediction_details(self, dialog, result, reason):
        summary = [f"Resultado de SigLIP 2 · {TYPE_LABELS[result['predicted_type']]}"]
        score, margin = result["score"], result["margin"]
        if score is not None and margin is not None:
            summary.append(f"Logit medio {score:+.2f} · Margen sobre el siguiente tipo o medio {margin:.2f}")
        if reason:
            summary.append(reason)
        if result["scores"] is None:
            summary.append("El resultado guardado no incluye puntuaciones por descripción.")
        else:
            try:
                scores = json.loads(result["scores"])
                details = "\n".join(f"{name}  {pair[0]:+.2f} / {pair[1]:+.2f}" for name, pair in scores.items())
                original = score_comparison(scores)
                preserved = score_comparison({
                    name.removeprefix("aspect:"): pair for name, pair in scores.items() if name.startswith("aspect:")
                })
            except (AttributeError, IndexError, TypeError, ValueError):
                summary.append("No se pudieron leer las puntuaciones por descripción.")
            else:
                if original:
                    summary.append(f"Encuadre original · {original}")
                if preserved:
                    summary.append(f"Encuadre sin estirar · {preserved}")
                if details:
                    dialog.setDetailedText(details)
        dialog.setInformativeText("\n".join(summary))

    def _refresh(self):
        self._generation += 1
        token, entry = self._generation, self.entry
        self.pool.clear()
        self.labels.clear()
        self.buttons.clear()
        self.pending = self._loaded = False
        self.diagnostic = None
        self.presentation_changed.emit(entry)
        self.diagnostic_button.setVisible(entry is not None)
        self.diagnostic_button.setEnabled(False)
        self.review.setText("Marcar para revisión")
        self._show_rating(None)
        self._sync()
        if entry is None:
            return

        stamp = (entry.id, entry.digest)
        fingerprint = (entry.image_type, entry.labels, entry.people)
        cached = self._snapshots.get(stamp)

        def ready(snapshot):
            if token != self._generation:
                return
            self._snapshots[stamp] = fingerprint, snapshot
            self._snapshots.move_to_end(stamp)
            if len(self._snapshots) > 16:
                self._snapshots.popitem(last=False)
            self._render_snapshot(entry, snapshot, token)

        def failed(error):
            if token == self._generation:
                self.labels.addItem(f"No se pudieron cargar etiquetas. {error}")

        if cached is not None and cached[0] == fingerprint:
            ready(cached[1])
        else:
            submit(self.pool, lambda: self._read_snapshot(entry), ready, failed)

    def _read_snapshot(self, entry):
        with closing(connect(self.database)) as conn:
            conn.execute("BEGIN")
            image_type = conn.execute(
                f"""SELECT i.image_type,i.image_type_source,p.category,p.message,p.method,p.score,p.margin,
                           p.scores,p.analyzed_at,p.status AS prediction_status,p.image_type AS predicted_type,
                           CASE WHEN i.image_type='real_life' THEN {GENERAL_LABEL_COUNT} END AS general_count
                    FROM images i LEFT JOIN image_type_predictions p
                    ON p.image_id=i.id AND p.digest=i.sha256
                    WHERE i.id=? AND i.sha256=?""", (entry.id, entry.digest),
            ).fetchone()
            if image_type is None:
                return None, (), False, None
            kind = image_type["image_type"]
            entries = labels_for(conn, entry.id, descriptive=True)
            pending = kind in (REAL_LIFE, UNCLASSIFIED) and visual_identification_state(conn, entry.id) == REVIEW
            if kind != REAL_LIFE and not pending:
                pending = needs_review(conn, entry.id)
            rating = rating_for(conn, entry.id) if self.content_rating else None
        return image_type, entries, pending, rating

    def _show_rating(self, rating):
        if self.content_rating:
            self.reset_rating.setEnabled(rating is not None and rating.source == "manual")
            if rating is None:
                self.rating_label.setText("Sin clasificar")
            else:
                source = "Manual" if rating.source == "manual" else MODEL_NAMES[rating.source]
                self.rating_label.setText(f"{LEVELS[rating.code]} · {source}")

    def _render_snapshot(self, entry, snapshot, token):
        image_type, entries, self.pending, rating = snapshot
        if image_type is None:
            return
        self._loaded = True
        kind = image_type["image_type"]
        detail = ""
        reason = None
        message = image_type["message"]
        if image_type["prediction_status"] == "review" and message:
            reason = message.split(" Candidata ", 1)[0]
            if reason.startswith("La puntuación de la categoría es insuficiente."):
                reason = "No hay evidencia suficiente para decidir el tipo visual."
        self.diagnostic = (image_type, reason)
        self.diagnostic_button.setEnabled(True)
        if image_type["image_type_source"] == "manual":
            detail = "Tipo visual confirmado manualmente."
        elif kind == image_type["predicted_type"] and image_type["prediction_status"] in ("classified", "review"):
            detail = reason or CATEGORY_TITLES.get(image_type["category"], "")
        if kind == REAL_LIFE:
            count = image_type["general_count"]
            general = ("Análisis general pendiente." if count is None else
                       "Análisis general completado sin etiquetas descriptivas suficientes." if count == 0 else
                       f"Análisis general completado · {count} etiquetas.")
            detail = "\n".join(part for part in (detail, general) if part)
        presentation = replace(entry, image_type=kind, type_detail=detail).with_labels(
            (label.name, label.id if label.kind == "anime" else None) for label in entries
        )
        kind_title, *people = image_label_names(kind, (), confirmed_people=entry.confirmed_people)
        self._add_read_only_label(kind_title, "imageTypeBadge", detail)
        for name in people:
            self._add_read_only_label(name, "confirmedPersonLabel")
        self._show_rating(rating)
        self.review.setText("Marcar como revisada" if self.pending else "Marcar para revisión")
        self._sync()
        self.presentation_changed.emit(presentation)
        self.labels_loaded.emit(entry, entries)
        visible = tuple(label for label in entries if normalized_tag(label.name) not in TYPE_TAG_KEYS)

        def append(offset=0):
            if token != self._generation:
                return
            for label in visible[offset:offset + 12]:
                self._add_editable_label(label)
            if offset + 12 < len(visible):
                QTimer.singleShot(0, self, lambda: append(offset + 12))

        append()

    def _add_editable_label(self, label):
        row = QWidget()
        line = QHBoxLayout(row)
        line.setContentsMargins(1, 1, 1, 1)
        line.setSpacing(4)
        button = tag_button(label.name if len(label.name) <= 28 else label.name[:26] + "…")
        button.setCheckable(True)
        button.setChecked(normalized_tag(label.name) in self.active_tags)
        button.setAccessibleName(f"Buscar {label.name}")
        sources = ["SigLIP 2 · Etiqueta general" if source == GENERAL_SOURCE else MODEL_NAMES.get(source, source)
                   for source, _, _, _ in label.origins]
        if label.manual:
            sources.insert(0, "Confirmada")
        button.setToolTip("\n".join([label.name, KIND_NAMES[label.kind], *sources]))
        button.clicked.connect(lambda _, value=label.name: self.search_tag.emit(value))
        more = QToolButton()
        more.setText("⋯")
        more.setToolTip("Abre las acciones para gestionar esta etiqueta.")
        more.setAccessibleName(f"Gestionar etiqueta {label.name}")
        more.clicked.connect(lambda _, value=label, anchor=more: self._tag_menu(value, anchor))
        line.addWidget(button, 1)
        line.addWidget(more)
        item = QListWidgetItem()
        item.setSizeHint(row.sizeHint())
        self.labels.addItem(item)
        self.labels.setItemWidget(item, row)
        self.buttons.append((label, button))


    def _sync(self):
        self.add_button.setEnabled(self.entry is not None)
        self.review.setEnabled(self.entry is not None and self._loaded)
        if self.content_rating:
            self.rating_button.setEnabled(self.entry is not None)

    def _set_rating(self, code):
        if self.entry is not None:
            entry = self.entry
            self._apply(lambda conn: set_rating(conn, entry.id, entry.digest, code))

    def _apply(self, mutation):
        try:
            with closing(connect(self.database)) as conn:
                mutation(conn)
        except Exception as error:
            QMessageBox.warning(self, "Etiquetas", str(error))
            return
        self.invalidate()
        self.changed.emit()

    def _edit(self, label):
        if self.entry is None:
            return
        dialog = LabelDialog(self, label)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self._apply(lambda conn: edit_label(
            conn, self.entry.id, dialog.kind.currentData(), dialog.name.text(),
            label.id if label else None,
        ))

    def _toggle_review(self):
        self._apply(lambda conn: set_review(conn, self.entry.id, self.entry.digest, self.pending))
