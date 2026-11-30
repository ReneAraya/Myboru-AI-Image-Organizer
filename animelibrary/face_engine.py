"""Interfaces and data shared by local facial model adapters."""
from dataclasses import dataclass
from math import hypot, isfinite
from struct import iter_unpack, pack
from time import perf_counter
from typing import Callable, Iterable

from .analysis_timing import count, device_used, span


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
    pixels: float | None = None


def overlapping_boxes(left, right):
    a, b, c, d = left
    x, y, u, v = right
    intersection = max(0, min(c, u) - max(a, x)) * max(0, min(d, v) - max(b, y))
    smaller, larger = sorted(((c - a) * (d - b), (u - x) * (v - y)))
    return intersection >= 0.7 * smaller and smaller >= 0.25 * larger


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

    def analyze(self, image, check_cancel=lambda: None, *, timings=None) -> tuple[Face, ...]:
        check_cancel()
        start = perf_counter()
        with span("prepare", "YuNet"):
            frame = self.prepare(image)
        stage = "runtime" if self.device == "CUDA" else "inference"
        count("YuNet", "attempted")
        count("YuNet", "calls")
        device_used("YuNet", self.device)
        with span(stage, "YuNet"):
            detections = tuple(self.detect(frame))
        count("YuNet", "images")
        if timings is not None:
            timings["detection_ms"] = (perf_counter() - start) * 1000
        start = perf_counter()
        width, height = image.size
        faces = []
        for detection in detections:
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
            count("SFace", "calls")
            device_used("SFace", self.device)
            with span(stage, "SFace"):
                values = self.embed(frame, detection)
            with span("post", "SFace"):
                embedding = encode_embedding(values)
            pixels = min((x1 - x0) * width, (y1 - y0) * height)
            faces.append(Face((x0, y0, x1, y1), confidence, embedding, pixels))
        if faces:
            count("SFace", "images")
        if timings is not None:
            timings["extraction_ms"] = (perf_counter() - start) * 1000
        return tuple(faces)
