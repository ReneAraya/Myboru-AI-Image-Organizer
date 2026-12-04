"""Settings for the adjustable thresholds used by artwork and proposals."""

from contextlib import closing
from sqlite3 import Error as SqlError

from PySide6.QtCore import QSignalBlocker, Signal
from PySide6.QtWidgets import (
    QComboBox, QDoubleSpinBox, QFormLayout, QGroupBox, QHBoxLayout, QInputDialog, QLabel, QMenu,
    QMessageBox, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from . import threshold_profiles as profiles
from .ai_model import read_options
from .database import connect


FIELDS = {
    "general": ("WD SwinV2", "Etiquetas generales", "Filtra descripciones por su puntuación."),
    "character": ("WD SwinV2", "Personajes", "Filtra las etiquetas de personajes por su puntuación."),
    "pixai_general": ("PixAI v1.0", "Etiquetas generales", "Filtra las características visibles que se guardarán."),
    "pixai_character": ("PixAI v1.0", "Personajes", "Filtra personajes. Una puntuación cerca del corte puede requerir revisión."),
    "pixai_copyright": ("PixAI v1.0", "Obra o franquicia", "Filtra obras. Una puntuación cerca del corte puede requerir revisión."),
    "pixai_style": ("PixAI v1.0", "Estilo", "Filtra las etiquetas de estilo guardadas."),
    "pixai_meta": ("PixAI v1.0", "Metadatos", "Filtra metadatos predichos por el modelo."),
    "pixai_rating": ("PixAI v1.0", "Clasificación de contenido", "Filtra las etiquetas de contenido. Un corte alto puede dejar más imágenes sin rating."),
    "confidence": ("Organizar", "Identificación", "Fija la puntuación mínima de la propuesta automática. Las contradicciones siguen en revisión."),
    "candidate": ("Organizar", "Candidatas", "Fija la puntuación para considerar alternativas. Un corte bajo puede mostrar más opciones y generar más confirmaciones."),
}


class ThresholdPane(QScrollArea):
    changed = Signal(str)

    def __init__(self, paths, can_edit):
        super().__init__(widgetResizable=True)
        self.paths, self.can_edit = paths, can_edit
        page = QWidget()
        self.setWidget(page)
        layout = QVBoxLayout(page)
        actions = QHBoxLayout()
        self.choice = QComboBox(accessibleName="Perfil activo de umbrales")
        self.choice.setToolTip("Aplica el perfil guardado al próximo análisis y a las próximas propuestas.")
        actions.addWidget(QLabel("Perfil activo"))
        actions.addWidget(self.choice, 1)
        tools = QPushButton("Administrar perfiles")
        menu = QMenu(tools)
        menu.addAction("Nuevo desde Predeterminado…", lambda: self._duplicate(profiles.DEFAULT_ID))
        menu.addAction("Duplicar perfil activo…", lambda: self._duplicate(self.identifier))
        self.rename_action = menu.addAction("Renombrar…", self._rename)
        self.delete_action = menu.addAction("Eliminar…", self._delete)
        tools.setMenu(menu)
        actions.addWidget(tools)
        layout.addLayout(actions)
        self.controls, self.resets, sections = {}, {}, {}
        for key, (task, label, _) in FIELDS.items():
            if task not in sections:
                group = QGroupBox(task)
                sections[task] = QFormLayout(group)
                layout.addWidget(group)
            spin = QDoubleSpinBox(accessibleName=f"{task} · {label}")
            spin.setRange(0 if task == "Organizar" else .01, 1 if task == "Organizar" else .99)
            spin.setDecimals(2)
            spin.setSingleStep(.01)
            self.controls[key] = spin
            spin.valueChanged.connect(lambda _, key=key: self._help(key))
            reset = QPushButton("Restaurar", clicked=lambda _, key=key: self._reset(key))
            reset.setAccessibleName(f"Restaurar {label} de {task}")
            self.resets[key] = reset
            row = QHBoxLayout()
            row.addWidget(spin, 1)
            row.addWidget(reset)
            sections[task].addRow(label, row)
        actions = QHBoxLayout()
        self.save = QPushButton("Guardar perfil", clicked=self._save)
        self.reset = QPushButton("Restaurar todos", clicked=self._reset_all)
        actions.addWidget(self.save)
        actions.addWidget(self.reset)
        actions.addStretch()
        layout.addLayout(actions)
        self.notice = QLabel(wordWrap=True)
        layout.addWidget(self.notice)
        layout.addStretch()
        self.identifier = profiles.DEFAULT_ID
        self.active_name = profiles.DEFAULT_TITLE
        self.choice.currentIndexChanged.connect(self._select)
        try:
            with closing(connect(paths.database)) as conn:
                profiles.initialize(conn, read_options(paths))
            self._sync()
        except (OSError, SqlError, ValueError) as error:
            self.notice.setText(str(error))
            self.choice.setEnabled(False)
            tools.setEnabled(False)
            self.save.setEnabled(False)
            self.reset.setEnabled(False)
            for control in (*self.controls.values(), *self.resets.values()):
                control.setEnabled(False)

    def _help(self, key):
        control = self.controls[key]
        task, _, description = FIELDS[key]
        if key == "candidate":
            effect = "Subirlo exige más evidencia a cada alternativa. Bajar el umbral admite más alternativas."
        elif key == "confidence":
            effect = "Subirlo exige más evidencia para identificar. Bajarlo permite más propuestas. Debe ser al menos el de candidatas."
        else:
            effect = "Subirlo conserva menos etiquetas. Bajarlo admite más etiquetas débiles."
        text = (f"{task}. {description}\nRango {control.minimum():.2f}–{control.maximum():.2f}. "
                f"Actual {control.value():.2f}. Predeterminado {profiles.DEFAULTS[key]:.2f}.\n{effect}")
        control.setToolTip(text)
        control.setAccessibleDescription(text)
        control.setWhatsThis(text)

    def _sync(self):
        with closing(connect(self.paths.database)) as conn:
            current = profiles.active(conn)
            rows = conn.execute("SELECT id,name FROM threshold_profiles ORDER BY id").fetchall()
            values = profiles.values_for(conn, current["id"])
        self.identifier, self.active_name = current["id"], current["name"]
        custom = self.identifier != profiles.DEFAULT_ID
        with QSignalBlocker(self.choice):
            self.choice.clear()
            for row in rows:
                self.choice.addItem(row["name"], row["id"])
            self.choice.setCurrentIndex(self.choice.findData(self.identifier))
        for key, value in values.items():
            self.controls[key].setValue(value)
            self.controls[key].setEnabled(custom)
            self.resets[key].setEnabled(custom)
            self._help(key)
        for control in (self.save, self.reset, self.rename_action, self.delete_action):
            control.setEnabled(custom)
        self.changed.emit(self.active_name)

    def _run(self, work):
        if not self.can_edit():
            self.notice.setText("Espera a que termine el análisis activo.")
            with QSignalBlocker(self.choice):
                self.choice.setCurrentIndex(self.choice.findData(self.identifier))
            return
        try:
            with closing(connect(self.paths.database)) as conn:
                work(conn)
            self._sync()
            self.notice.setText("Perfil aplicado al próximo análisis.")
        except (OSError, SqlError, ValueError) as error:
            self.notice.setText(str(error))

    def _select(self, _):
        identifier = self.choice.currentData()
        if identifier is not None and identifier != self.identifier:
            self._run(lambda conn: profiles.select(conn, identifier))

    def _duplicate(self, identifier):
        name, accepted = QInputDialog.getText(self, "Nuevo perfil de umbrales", "Nombre")
        if accepted:
            self._run(lambda conn: profiles.duplicate(conn, identifier, name))

    def _rename(self):
        name, accepted = QInputDialog.getText(self, "Renombrar perfil", "Nombre", text=self.active_name)
        if accepted:
            self._run(lambda conn: profiles.rename(conn, self.identifier, name))

    def _delete(self):
        if QMessageBox.question(self, "Eliminar perfil", f"¿Eliminar «{self.active_name}» y activar Predeterminado?",
                                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            self._run(lambda conn: profiles.delete(conn, self.identifier))

    def _reset(self, key):
        self.controls[key].setValue(profiles.DEFAULTS[key])
        self.notice.setText("Pulsa Guardar perfil para aplicar los valores restaurados.")

    def _reset_all(self):
        for key in self.controls:
            self._reset(key)

    def _save(self):
        values = {key: control.value() for key, control in self.controls.items()}
        self._run(lambda conn: profiles.save(conn, self.identifier, values))
