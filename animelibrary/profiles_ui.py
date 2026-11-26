from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (
    QButtonGroup, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QLabel,
    QRadioButton, QVBoxLayout, QWidget,
)

from .profiles import ART, PROFILES, REAL, REAL_UNAVAILABLE, Preferences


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

    def __init__(self, paths, preferences, can_change_analysis):
        super().__init__()
        self.paths, self.preferences = paths, preferences
        self.can_change_analysis = can_change_analysis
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
        self.art = QCheckBox(ART.title)
        self.art.setToolTip("Permite ejecutar PixAI y WD SwinV2 con el perfil Arte digital o Ambos.")
        layout.addWidget(self.art)
        self.real = QCheckBox(REAL.title)
        self.real.setEnabled(False)
        self.real.setToolTip(REAL_UNAVAILABLE)
        layout.addWidget(self.real)
        note = QLabel(REAL_UNAVAILABLE)
        note.setProperty("muted", True)
        note.setWordWrap(True)
        layout.addWidget(note)
        self.notice = QLabel()
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)
        layout.addStretch()
        self._sync()
        self.profile.currentIndexChanged.connect(self._save)
        self.art.toggled.connect(self._save)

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
        self.preferences = proposed
        self._sync()
        self.notice.clear()
        self.changed.emit(proposed)
