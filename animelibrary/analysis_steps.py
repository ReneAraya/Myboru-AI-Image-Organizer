"""Compact visual timeline for the actual stages reported by the analysis worker."""
from PySide6.QtCore import QVariantAnimation, Qt
from PySide6.QtWidgets import QGraphicsOpacityEffect, QHBoxLayout, QLabel, QWidget


LABELS = ("Descubrir", "Indexar y verificar", "Tipo visual", "Etiquetas", "Rostros", "Guardar")
STATES = {
    "pending": ("○", "Pendiente"),
    "active": ("●", "En curso"),
    "done": ("✓", "Completada"),
    "skipped": ("–", "Omitida"),
    "paused": ("Ⅱ", "En pausa"),
    "cancelled": ("×", "Cancelada"),
    "error": ("!", "Requiere revisión"),
}


class AnalysisSteps(QWidget):
    def __init__(self, reduced_motion):
        super().__init__(accessibleName="Etapas del análisis")
        self.motion_reduced = reduced_motion
        self.active = ()
        self.current = ()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)
        self.labels = []
        self.effects = []
        for name in LABELS:
            label = QLabel(name, alignment=Qt.AlignmentFlag.AlignCenter, wordWrap=True)
            label.setObjectName("analysisStep")
            effect = QGraphicsOpacityEffect(label, opacity=1.0)
            label.setGraphicsEffect(effect)
            self.labels.append(label)
            self.effects.append(effect)
            layout.addWidget(label, 1)
        self.pulse = QVariantAnimation(self, duration=1350, loopCount=-1)
        self.pulse.setStartValue(1.0)
        self.pulse.setKeyValueAt(.5, .80)
        self.pulse.setEndValue(1.0)
        self.pulse.valueChanged.connect(self._animate)
        self.hide()

    def update_steps(self, values, status="running"):
        if not values:
            return
        states = tuple(
            "paused" if status == "paused" and value == "active" else
            "cancelled" if status == "cancelled" and value in ("active", "paused") else value for value in values
        )
        if states == self.current:
            return
        self.current = states
        self.pulse.stop()
        for index, (label, name, state) in enumerate(zip(self.labels, LABELS, states, strict=True)):
            symbol, detail = STATES[state]
            label.setText(f"{symbol} {name}")
            label.setToolTip(f"{name} · {detail}")
            label.setAccessibleName(f"{name} · {detail}")
            label.setProperty("phaseState", state)
            label.style().unpolish(label)
            label.style().polish(label)
            self.effects[index].setOpacity(1.0)
        self.active = tuple(index for index, state in enumerate(states) if state == "active")
        self.show()
        if self.active and not self.motion_reduced:
            self.pulse.start()

    def _animate(self, value):
        for index in self.active:
            self.effects[index].setOpacity(value)
