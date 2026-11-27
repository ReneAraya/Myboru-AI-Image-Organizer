"""Interfaces and data shared by local facial model adapters."""
from dataclasses import dataclass
from math import hypot, isfinite
from struct import iter_unpack, pack
from typing import Callable, Iterable


@dataclass(frozen=True)
class Detection:
    box: tuple[float, float, float, float]
    confidence: float
    landmarks: object = None


@dataclass(frozen=True)
class Face:
    box: tuple[float, float, float, float]
    confidence: float
    embedding: bytes


def encode_embedding(values: Iterable[float]) -> bytes:
    vector = tuple(map(float, values))
    norm = hypot(*vector)
    if not isfinite(norm) or norm == 0:
        raise ValueError("La representación facial está vacía o no es válida.")
    return pack(f"<{len(vector)}f", *(value / norm for value in vector))


def decode_embedding(data: bytes) -> tuple[float, ...]:
    return tuple(value for (value,) in iter_unpack("<f", data))


def similarity(left: tuple[float, ...], right: tuple[float, ...]) -> float:
    return max(-1.0, min(1.0, sum(a * b for a, b in zip(left, right, strict=True))))


@dataclass
class FaceEngine:
    device: str
    detect: Callable[[object], Iterable[Detection]]
    embed: Callable[[object, Detection], Iterable[float]]
    prepare: Callable[[object], object] = lambda image: image

    def analyze(self, image, check_cancel=lambda: None) -> tuple[Face, ...]:
        check_cancel()
        frame = self.prepare(image)
        faces = []
        for detection in self.detect(frame):
            check_cancel()
            x0, y0, x1, y1 = detection.box
            if not all(map(isfinite, detection.box)):
                raise ValueError("El detector devolvió coordenadas inválidas.")
            x0, y0, x1, y1 = max(0.0, x0), max(0.0, y0), min(1.0, x1), min(1.0, y1)
            if x0 >= x1 or y0 >= y1:
                continue
            confidence = float(detection.confidence)
            if not 0 <= confidence <= 1:
                raise ValueError("El detector devolvió una puntuación inválida.")
            embedding = encode_embedding(self.embed(frame, detection))
            faces.append(Face((x0, y0, x1, y1), confidence, embedding))
        return tuple(faces)
