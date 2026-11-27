"""Local zero-shot image-type scoring; logits are not calibrated probabilities."""

import json
from dataclasses import dataclass, replace
from math import isfinite
from pathlib import Path

from .ai_model import ModelUnavailable
from .files import open_original, quick_record, require_plain_directory, signature
from .general_labels import PROMPTS as GENERAL_PROMPTS
from .image_types import DIGITAL_ART, REAL_LIFE, UNCLASSIFIED
from .raster import reduced_image


PROMPTS = {
    "photo": ("a photograph taken with a camera of the real world",
              "a real-life camera photograph, including people, animals, nature or places"),
    "anime": ("an anime or manga style two-dimensional illustration",
              "a hand-drawn anime character or scene, Japanese animation artwork"),
    "drawing": ("a two-dimensional digital illustration, painting or drawing",
                "flat digital artwork drawn or painted by an artist"),
    "render": ("a computer-generated three-dimensional CGI render",
               "a rendered image from a 3D scene with modeled geometry, including photorealistic CGI"),
    "document": ("a scan or camera photograph of a printed paper document",
                 "a scanned page or a photograph of a physical page with printed text"),
    "screen": ("a screen capture of a desktop, app, web page, game or digital document",
               "a screenshot of a user interface, digital PDF page or on-screen content"),
    "other": ("an ambiguous mixed-media image, collage, pattern, or blank image",
              "an abstract image without a clear photographic or illustrated medium"),
}
CATEGORY_TYPE = {
    "photo": REAL_LIFE, "anime": DIGITAL_ART, "drawing": DIGITAL_ART,
    "render": DIGITAL_ART, "document": REAL_LIFE,
}
CATEGORY_TITLES = {
    "photo": "Fotografía", "anime": "Anime 2D", "drawing": "Ilustración o dibujo",
    "render": "Render 3D", "document": "Documento físico", "illustration": "Ilustración", "sketch": "Dibujo",
}
DRAWING_PROMPTS = {
    "illustration": ("a finished color illustration", "a polished illustration with painted color and shading"),
    "sketch": ("a sketch or monochrome line drawing", "a pencil sketch or ink drawing made mostly of lines"),
}
METHOD = "myboru-siglip2-prompts-v1"
# Pilot cutoff: weakest accepted mean -7.67; clear margins >=1.47; mixed collage margin 1.15.
# Documents require extra separation from digital pages and screenshots.
MIN_MEAN_LOGIT = -8.0
MIN_MARGIN = 1.25
DOCUMENT_MARGIN = 2.5


@dataclass(frozen=True, slots=True)
class ImageTypeDecision:
    image_type: str
    category: str
    scores: dict[str, tuple[float, float]]
    score: float
    margin: float


def image_type_decision(scores):
    if set(scores) != set(PROMPTS) or any(
        len(pair) != 2 or any(not isfinite(value) for value in pair) for pair in scores.values()
    ):
        raise ValueError("SigLIP 2 devolvió puntuaciones inválidas.")
    averages = {category: sum(pair) / len(pair) for category, pair in scores.items()}
    top, second = sorted(averages, key=averages.get, reverse=True)[:2]
    score, margin = averages[top], averages[top] - averages[second]
    agreement = all(max(scores, key=lambda candidate: scores[candidate][i]) == top for i in range(2))
    required_margin = DOCUMENT_MARGIN if top == "document" else MIN_MARGIN
    kind = UNCLASSIFIED
    if agreement and top in CATEGORY_TYPE and score >= MIN_MEAN_LOGIT and margin >= required_margin:
        kind = CATEGORY_TYPE[top]
    return ImageTypeDecision(kind, top, scores, score, margin)


class SiglipModel:
    def __init__(self, folder, device="auto"):
        folder = Path(folder).absolute()
        assets = {name: folder / name for name in (
            "config.json", "preprocessor_config.json", "tokenizer_config.json", "tokenizer.json", "model.safetensors",
        )}
        try:
            require_plain_directory(folder)
            for path in assets.values():
                quick_record(path)
        except OSError as error:
            raise ModelUnavailable(f"SigLIP 2 requiere una instalación local completa. {error}") from error

        try:
            import torch
            from safetensors.torch import load_file
            from transformers import GemmaTokenizerFast, SiglipConfig, SiglipImageProcessorFast, SiglipProcessor
            from transformers import SiglipModel as TransformersSiglipModel
        except ImportError as error:
            raise ModelUnavailable("Instala las dependencias locales del clasificador SigLIP 2.") from error

        self.torch = torch
        self.device = "CPU"
        self.fallback = ""
        # These constructors consume direct local assets and do not resolve Hub identifiers.
        tokenizer_config = json.loads(assets["tokenizer_config.json"].read_text(encoding="utf-8"))
        tokenizer = GemmaTokenizerFast(
            tokenizer_file=str(assets["tokenizer.json"]),
            **{key: tokenizer_config[key] for key in (
                "add_bos_token", "add_eos_token", "bos_token", "eos_token", "pad_token", "unk_token",
                "do_lower_case", "padding_side", "model_input_names", "model_max_length",
            )},
        )
        image_config = json.loads(assets["preprocessor_config.json"].read_text(encoding="utf-8"))
        self.processor = SiglipProcessor(SiglipImageProcessorFast(**image_config), tokenizer)
        config = SiglipConfig.from_json_file(assets["config.json"])
        config._attn_implementation = "sdpa"
        with torch.device("cpu"):
            self.model = TransformersSiglipModel(config)
        self.model.load_state_dict(load_file(assets["model.safetensors"], device="cpu"), strict=True, assign=True)
        self.model.eval()
        self.text = self.general_text = self.drawing_text = None
        try:
            if device == "auto" and torch.cuda.is_available():
                try:
                    self._prepare("cuda")
                except (RuntimeError, OSError) as error:
                    self._fallback(error)
            else:
                self._prepare("cpu")
        except BaseException:
            self.close()
            raise

    def _prepare(self, target):
        self.model.to(target)
        self.device = "CUDA" if target == "cuda" else "CPU"
        self.text = self._encode_text(PROMPTS, target)

    def _encode_text(self, prompts, target):
        texts = [text for pair in prompts.values() for text in pair]
        inputs = self.processor(
            text=texts, padding="max_length", max_length=64, truncation=True, return_tensors="pt",
        ).to(target)
        with self.torch.inference_mode():
            features = self.model.get_text_features(
                input_ids=inputs.input_ids, attention_mask=inputs.get("attention_mask"),
            )
            return self.torch.nn.functional.normalize(features, dim=-1)

    def _fallback(self, error):
        self.fallback = f"CUDA no pudo continuar. Se usará CPU. {error}"
        self.text = self.general_text = self.drawing_text = None
        self.model.to("cpu")
        self.torch.cuda.empty_cache()
        self._prepare("cpu")

    def _embedding(self, image, target):
        inputs = self.processor(images=image, return_tensors="pt").to(target)
        return self.torch.nn.functional.normalize(self.model.get_image_features(**inputs), dim=-1)

    def _logits(self, embedding, text, prompts):
        logits = (embedding @ text.T) * self.model.logit_scale.exp() + self.model.logit_bias
        values = logits[0].float().cpu().tolist()
        return {label: tuple(values[2 * index:2 * index + 2]) for index, label in enumerate(prompts)}

    @property
    def target(self):
        return "cuda" if self.device == "CUDA" else "cpu"

    def _score(self, image):
        with self.torch.inference_mode():
            return self._logits(self._embedding(image, self.target), self.text, PROMPTS)

    def _analyze(self, image, classify, tag_real):
        with self.torch.inference_mode():
            embedding = self._embedding(image, self.target)
            decision = image_type_decision(self._logits(embedding, self.text, PROMPTS)) if classify else None
            if decision is not None and decision.image_type == DIGITAL_ART and decision.category == "drawing":
                decision = self._refine_drawing(embedding, decision)
            scores = None
            if tag_real and (decision is None or decision.image_type == REAL_LIFE):
                if self.general_text is None:
                    self.general_text = self._encode_text(GENERAL_PROMPTS, self.target)
                scores = self._logits(embedding, self.general_text, GENERAL_PROMPTS)
            return decision, scores

    def _refine_drawing(self, embedding, decision):
        if self.drawing_text is None:
            self.drawing_text = self._encode_text(DRAWING_PROMPTS, self.target)
        scores = self._logits(embedding, self.drawing_text, DRAWING_PROMPTS)
        top, second = sorted(scores, key=lambda category: sum(scores[category]), reverse=True)
        if all(best - other >= MIN_MARGIN for best, other in zip(scores[top], scores[second])):
            decision = replace(decision, category=top)
        return replace(decision, scores={**decision.scores, **scores})

    def _read_and_score(self, path, expected, score):
        with open_original(path) as (stream, record):
            if signature(record) != expected:
                raise ValueError("La imagen cambió desde el escaneo.")
            with reduced_image(stream, record.size, (512, 512)) as raster, raster.convert("RGB") as image:
                try:
                    scores = score(image)
                except (RuntimeError, OSError) as error:
                    if self.device != "CUDA":
                        raise
                    self._fallback(error)
                    scores = score(image)
            if signature(quick_record(path)) != expected:
                raise ValueError("La imagen cambió durante el análisis.")
            return scores

    def score(self, path, expected):
        return self._read_and_score(path, expected, self._score)

    def predict(self, path, expected):
        return image_type_decision(self.score(path, expected))

    def analyze(self, path, expected, *, classify, tag_real):
        return self._read_and_score(path, expected, lambda image: self._analyze(image, classify, tag_real))

    def close(self):
        self.model = self.text = self.general_text = self.drawing_text = None
        if self.torch.cuda.is_initialized():
            self.torch.cuda.empty_cache()
