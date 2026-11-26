from dataclasses import dataclass


PROFILES = {
    "art": ("Arte", "Anime, ilustraciones y arte digital."),
    "real": ("Vida real", "Personas, animales, objetos y documentos."),
    "both": ("Ambos", "Utiliza las dos familias de herramientas conforme estén disponibles."),
}
REAL_UNAVAILABLE = "El análisis de vida real se incorporará en versiones posteriores."


@dataclass(frozen=True, slots=True)
class AnalysisSystem:
    title: str
    profiles: frozenset[str]
    available: bool


# Each family has its own availability and model entry points.
ART = AnalysisSystem("Análisis de arte", frozenset({"art", "both"}), True)
REAL = AnalysisSystem("Análisis de vida real", frozenset({"real", "both"}), False)


@dataclass(frozen=True, slots=True)
class Preferences:
    profile: str = "art"
    theme: str | None = None
    art_enabled: bool = True

    @property
    def effective_theme(self) -> str:
        return self.theme or self.profile

    def can_run(self, system: AnalysisSystem) -> bool:
        return system.available and self.profile in system.profiles and (system != ART or self.art_enabled)

    @classmethod
    def from_json(cls, value):
        if not isinstance(value, dict):
            return cls()
        profile, theme, art = value.get("profile"), value.get("theme"), value.get("art_enabled")
        return cls(
            profile=profile if isinstance(profile, str) and profile in PROFILES else "art",
            theme=theme if isinstance(theme, str) and theme in PROFILES else None,
            art_enabled=art if isinstance(art, bool) else True,
        )
