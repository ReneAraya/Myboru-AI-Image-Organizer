from dataclasses import dataclass


PROFILES = {
    "art": ("Arte digital", "Muestra anime, ilustraciones y arte digital, con herramientas de anime."),
    "real": ("Vida real", "Muestra fotografías y otras imágenes de vida real."),
    "both": ("Ambos", "Muestra los dos tipos y permite revisar imágenes con el tipo pendiente."),
}
REAL_UNAVAILABLE = "El reconocimiento especializado de personas, animales y objetos se incorporará más adelante."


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
    art_enabled: bool = True

    @property
    def effective_theme(self) -> str:
        return self.profile

    def can_run(self, system: AnalysisSystem) -> bool:
        return system.available and self.profile in system.profiles and (system != ART or self.art_enabled)

    @classmethod
    def from_json(cls, value):
        if not isinstance(value, dict):
            return cls()
        profile, art = value.get("profile"), value.get("art_enabled")
        return cls(
            profile=profile if isinstance(profile, str) and profile in PROFILES else "art",
            art_enabled=art if isinstance(art, bool) else True,
        )
