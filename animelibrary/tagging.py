"""Tipos y normalización compartidos por el catálogo y los proveedores locales."""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal, Protocol
from unicodedata import normalize


def normalized_tag(name: str) -> str:
    return "_".join(normalize("NFC", name).casefold().split())


@dataclass(frozen=True, slots=True)
class TagSuggestion:
    kind: Literal["anime", "character", "visual", "style", "meta", "rating"]
    name: str
    source: str
    confidence: float | None = None


class TagProvider(Protocol):
    def suggest(self, image_id: int) -> Iterable[TagSuggestion]:
        """Devuelve sugerencias para el ID del catálogo."""
