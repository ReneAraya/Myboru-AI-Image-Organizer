"""Pinned local OpenCV YuNet and SFace adapters."""
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from .ai_model import ModelUnavailable
from .analysis_timing import span
from .face_engine import Detection, FaceEngine
from .files import open_original, require_plain_directory


@dataclass(frozen=True)
class FaceModel:
    name: str
    version: str


MODEL = FaceModel("opencv-yunet-sface", "yunet-2023mar+sface-2021dec/pipeline-1")
DIRECTORY = "opencv-yunet-sface"
ASSETS = (
    ("face_detection_yunet_2023mar.onnx", 232589,
     "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4"),
    ("face_recognition_sface_2021dec.onnx", 38696353,
     "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79"),
)


def _read_asset(path: Path, asset) -> bytes:
    name, size, digest = asset
    with open_original(path, locked=True) as (stream, record):
        if record.size == size:
            data = stream.read(size + 1)
            if len(data) == size and sha256(data).hexdigest() == digest:
                return data
    raise ModelUnavailable(f"{path.name} no coincide con los pesos oficiales de {name}.")


def import_weights(paths, selected: tuple[Path, Path]) -> None:
    paths.models.mkdir(exist_ok=True)
    require_plain_directory(paths.models)
    destination = paths.models / DIRECTORY
    if destination.exists():
        require_plain_directory(destination)
        for asset in ASSETS:
            _read_asset(destination / asset[0], asset)
        return
    with TemporaryDirectory(prefix=".faces-", dir=paths.models) as staging:
        bundle = Path(staging) / "bundle"
        bundle.mkdir()
        for path, asset in zip(selected, ASSETS, strict=True):
            (bundle / asset[0]).write_bytes(_read_asset(path, asset))
        bundle.rename(destination)


def open_engine(paths, prefer_cuda=False) -> FaceEngine:
    folder = paths.models / DIRECTORY
    try:
        weights = tuple(_read_asset(folder / asset[0], asset) for asset in ASSETS)
    except FileNotFoundError as error:
        raise ModelUnavailable("Importa los pesos locales de YuNet y SFace en Rostros.") from error
    try:
        import cv2
        import numpy as np
    except ImportError as error:
        raise ModelUnavailable("Falta el entorno opcional de OpenCV para rostros.") from error

    def engine(backend, target, device):
        net, recognizer = (np.frombuffer(data, dtype=np.uint8) for data in weights)
        config = np.empty(0, dtype=np.uint8)
        detector = cv2.FaceDetectorYN.create(
            "onnx", net, config, (320, 320), 0.9, 0.3, 5000, backend, target,
        )
        extractor = cv2.FaceRecognizerSF.create("onnx", recognizer, config, backend, target)

        def prepare(image):
            return cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2BGR)

        def detect(frame):
            height, width = frame.shape[:2]
            detector.setInputSize((width, height))
            _, rows = detector.detect(frame)
            if rows is not None:
                for row in rows:
                    x, y, w, h = map(float, row[:4])
                    yield Detection((x / width, y / height, (x + w) / width, (y + h) / height),
                                    float(row[14]), row)

        def embed(frame, face):
            with span("prepare", "SFace"):
                aligned = extractor.alignCrop(frame, face.landmarks)
            return extractor.feature(aligned).ravel()

        return FaceEngine(device, detect, embed, prepare)

    cpu = cv2.dnn.DNN_BACKEND_OPENCV, cv2.dnn.DNN_TARGET_CPU, "CPU"
    gpu = cv2.dnn.DNN_BACKEND_CUDA, cv2.dnn.DNN_TARGET_CUDA, "CUDA"
    if prefer_cuda and gpu[1] in cv2.dnn.getAvailableTargets(gpu[0]):
        try:
            return engine(*gpu)
        except cv2.error:
            pass
    try:
        return engine(*cpu)
    except cv2.error as error:
        raise ModelUnavailable(f"OpenCV no pudo abrir los pesos faciales locales: {error}") from error
