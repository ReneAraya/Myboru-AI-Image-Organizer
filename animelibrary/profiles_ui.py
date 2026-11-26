from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (
    QButtonGroup, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout,
    QLabel, QPushButton, QRadioButton, QVBoxLayout, QWidget,
)

from .model_registry import missing_model_dependencies
from .profiles import ART, PROFILES, REAL_UNAVAILABLE, Preferences
from .siglip_assets import REAL_MODEL_NAMES
from .tag_store import AI_SOURCE, MODEL_NAMES, PIXAI_SOURCE


ART_MODEL_NAMES = {source: MODEL_NAMES[source] for source in (PIXAI_SOURCE, AI_SOURCE)}


class WelcomeDialog(QDialog):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Bienvenido a Myboru")
        layout = QVBoxLayout(self)
        question = QLabel("¿Qué tipo de imágenes quieres organizar?")
        question.setObjectName("sectionTitle")
        layout.addWidget(question)
        self.choices = QButtonGroup(self)
        for index, title in enumerate((
            "Arte digital, anime e ilustraciones",
            "Fotografías, personas y objetos reales",
            "Ambos tipos de imágenes",
        )):
            option = QRadioButton(title)
            self.choices.addButton(option, index)
            layout.addWidget(option)
        self.choices.button(0).setChecked(True)
        note = QLabel(REAL_UNAVAILABLE)
        note.setWordWrap(True)
        note.setProperty("muted", True)
        layout.addWidget(note)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Continuar")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Cancelar")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def preferences(self):
        return Preferences(profile=tuple(PROFILES)[self.choices.checkedId()])


class ProfilePane(QWidget):
    changed = Signal(object)

    def __init__(self, paths, preferences, can_change_analysis, art_models, real_models):
        super().__init__()
        self.paths, self.preferences = paths, preferences
        self.can_change_analysis = can_change_analysis
        self.art_models, self.real_models = art_models, real_models
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.profile = QComboBox()
        self.profile.setToolTip("Cambia las herramientas disponibles sin modificar el catálogo.")
        for key, (title, detail) in PROFILES.items():
            self.profile.addItem(title, key)
            self.profile.setItemData(self.profile.count() - 1, detail, Qt.ItemDataRole.ToolTipRole)
        form.addRow("Perfil", self.profile)
        layout.addLayout(form)
        self.explanation = QLabel()
        self.explanation.setWordWrap(True)
        layout.addWidget(self.explanation)
        behavior = QLabel("Cambiar de perfil modifica las imágenes y herramientas visibles y aplica su tema. "
                          "Conserva los archivos, las rutas, las etiquetas y el catálogo.")
        behavior.setWordWrap(True)
        layout.addWidget(behavior)
        heading = QLabel("Modelos activos")
        heading.setObjectName("sectionTitle")
        layout.addWidget(heading)
        self.model_status = QLabel()
        self.model_status.setTextFormat(Qt.TextFormat.PlainText)
        self.model_status.setWordWrap(True)
        layout.addWidget(self.model_status)
        self.real_note = QLabel(REAL_UNAVAILABLE)
        self.real_note.setProperty("muted", True)
        self.real_note.setWordWrap(True)
        layout.addWidget(self.real_note)

        self.change_model = QCheckBox("Cambiar modelo")
        self.change_model.setToolTip("Habilita la edición del modelo principal de este perfil.")
        layout.addWidget(self.change_model)
        self.model_editor = QWidget()
        row = QHBoxLayout(self.model_editor)
        row.setContentsMargins(0, 0, 0, 0)
        self.model_choice = QComboBox()
        self.model_choice.setAccessibleName("Modelo principal")
        self.model_choice.setToolTip("Elige el modelo que se usará en próximos análisis.")
        row.addWidget(self.model_choice, 1)
        self.save_model = QPushButton("Guardar modelo")
        self.save_model.setToolTip("Guarda la selección para los próximos análisis de este perfil.")
        self.save_model.clicked.connect(self._save_model)
        row.addWidget(self.save_model)
        layout.addWidget(self.model_editor)
        self.both_note = QLabel(
            "Para cambiar un modelo, selecciona primero Arte digital o Vida real y realiza el cambio allí. "
            "Las selecciones se aplicarán automáticamente al perfil Ambos."
        )
        self.both_note.setWordWrap(True)
        layout.addWidget(self.both_note)

        self.art = QCheckBox(ART.title)
        self.art.setToolTip("Permite ejecutar PixAI y WD SwinV2 con el perfil Arte digital o Ambos.")
        layout.addWidget(self.art)
        self.completion_sound = QCheckBox("Reproducir sonido al finalizar procesos")
        self.completion_sound.setToolTip("Activa o desactiva el aviso sonoro al finalizar escaneos y procesos de etiquetado.")
        self.completion_sound.setChecked(paths.load_completion_sound())
        self.completion_sound.toggled.connect(self._save_completion_sound)
        layout.addWidget(self.completion_sound)
        self.notice = QLabel()
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)
        layout.addStretch()
        self._sync()
        self._reset_model_editor()
        self._update_model_status()
        self.profile.currentIndexChanged.connect(self._save)
        self.art.toggled.connect(self._save)
        self.change_model.toggled.connect(self._sync_model_editor)
        self.art_models.model_status_changed.connect(self._update_model_status)
        self.real_models.model_changed.connect(self._update_model_status)

    def showEvent(self, event):
        super().showEvent(event)
        self.art_models.refresh_model_status()
        self.real_models.refresh_model_status()

    @staticmethod
    def _availability(source, installed, error, *, enabled=True):
        if error:
            return "Archivos locales inválidos · No disponible"
        if not installed:
            return "Pendiente de instalar · No disponible"
        if not enabled:
            return "Instalado · Análisis de arte desactivado"
        if missing_model_dependencies(source):
            return "Instalado · Faltan dependencias para analizar"
        return "Instalado · Disponible"

    def _update_model_status(self):
        profile = self.preferences.profile
        lines, errors = [], []
        if profile in ART.profiles:
            for source, title in ART_MODEL_NAMES.items():
                selected = source == self.art_models.active_source
                if profile == "both" and not selected:
                    continue
                error = self.art_models.bundle_errors.get(source)
                state = self._availability(source, self.art_models.bundles.get(source) is not None, error,
                                           enabled=self.preferences.art_enabled)
                family = "Arte digital · " if profile == "both" else ""
                role = "Seleccionado" if selected else "Alternativa"
                lines.append(f"{family}{title} · {role} · {state}")
                if error:
                    errors.append(f"{title} · {error}")
        if profile != "art":
            source = self.real_models.active_source
            title = REAL_MODEL_NAMES[source]
            error = self.real_models.installation_error
            state = self._availability(source, self.real_models.folder is not None, error)
            family = "Vida real · " if profile == "both" else ""
            lines.append(f"{family}{title} · Seleccionado · {state}")
            if error:
                errors.append(f"{title} · {error}")
        self.model_status.setText("\n".join(lines))
        self.model_status.setToolTip("\n".join(errors))
        self.real_note.setVisible(profile != "art")

    def _reset_model_editor(self):
        profile = self.preferences.profile
        with QSignalBlocker(self.change_model):
            self.change_model.setChecked(False)
        editable = profile != "both"
        self.change_model.setVisible(editable)
        self.change_model.setEnabled(editable)
        self.model_editor.setVisible(editable)
        self.both_note.setVisible(not editable)
        self.model_choice.clear()
        if editable:
            models = ART_MODEL_NAMES if profile == "art" else REAL_MODEL_NAMES
            for source, title in models.items():
                self.model_choice.addItem(title, source)
        self._sync_model_editor()

    def _sync_model_editor(self):
        profile = self.preferences.profile
        enabled = profile != "both" and self.change_model.isChecked()
        self.model_choice.setEnabled(enabled)
        self.save_model.setEnabled(enabled)
        if not enabled and profile != "both":
            family = self.art_models if profile == "art" else self.real_models
            self.model_choice.setCurrentIndex(self.model_choice.findData(family.active_source))

    def _save_model(self):
        profile = self.preferences.profile
        if profile == "both" or not self.change_model.isChecked():
            return
        if not self.can_change_analysis():
            self.notice.setText("Espera a que termine el análisis activo para guardar otro modelo.")
            return
        family = self.art_models if profile == "art" else self.real_models
        try:
            family.select_model(self.model_choice.currentData())
        except (OSError, ValueError) as error:
            self.notice.setText(f"No se pudo guardar el modelo. {error}")
            return
        self.notice.setText("Modelo guardado para los próximos análisis.")

    def _save_completion_sound(self, enabled):
        try:
            self.paths.save_completion_sound(enabled)
        except OSError as error:
            with QSignalBlocker(self.completion_sound):
                self.completion_sound.setChecked(self.paths.load_completion_sound())
            self.notice.setText(f"No se pudo guardar la preferencia de sonido. {error}")

    def _sync(self):
        with QSignalBlocker(self.profile), QSignalBlocker(self.art):
            self.profile.setCurrentIndex(self.profile.findData(self.preferences.profile))
            self.explanation.setText(PROFILES[self.preferences.profile][1])
            art_in_profile = self.preferences.profile in ART.profiles
            self.art.setEnabled(art_in_profile)
            self.art.setChecked(art_in_profile and self.preferences.art_enabled)

    def _save(self):
        profile = self.profile.currentData()
        art_enabled = self.art.isChecked() if self.art.isEnabled() else self.preferences.art_enabled
        proposed = Preferences(profile, art_enabled)
        if proposed.can_run(ART) != self.preferences.can_run(ART) and not self.can_change_analysis():
            self.notice.setText("Espera a que termine el análisis activo para cambiar su disponibilidad.")
            self._sync()
            return
        try:
            self.paths.save_preferences(proposed)
        except OSError as error:
            self.notice.setText(f"No se pudo guardar el perfil. {error}")
            self._sync()
            return
        profile_changed = proposed.profile != self.preferences.profile
        self.preferences = proposed
        self._sync()
        if profile_changed:
            self._reset_model_editor()
        self._update_model_status()
        self.notice.clear()
        self.changed.emit(proposed)
