"""Local zero-shot image-type scoring; logits are not calibrated probabilities."""

import json
from contextlib import ExitStack
from dataclasses import dataclass, replace
from math import isfinite
from pathlib import Path

from PIL import ImageOps

from .ai_model import ModelUnavailable
from .analysis_timing import SIGLIP, count, cuda_copy, cuda_interval, device_used, span, torch_peak
from .files import open_original, quick_record, require_plain_directory, signature
from .general_labels import PROMPTS as GENERAL_PROMPTS
from .image_types import DIGITAL_ART, REAL_LIFE, UNCLASSIFIED
from .raster import reduced_image


PROMPTS = {
    "photo": ("a photograph taken with a camera of the real world",
              "a real-life camera photograph, including people, animals, nature or places"),
    "photo_people": ("a portrait photograph of a person", "a photographic portrait of a real person"),
    "photo_formal": ("a formal portrait photograph", "a posed portrait photo of a real person"),
    "photo_group": ("a photo of real people together", "a group photo taken with a camera"),
    "photo_places": ("an outdoor landscape photograph", "a photograph taken outdoors of real scenery"),
    "photo_street": ("a street photograph", "a photo of a real city street with buildings or vehicles"),
    "photo_outdoors": ("an outdoor photograph of people", "a camera photo of a real outdoor event"),
    "photo_reportage": ("a documentary photograph of a real scene", "a real-life reportage photo"),
    "photo_sport": ("a sports photograph of real people", "a camera photo of people at a sporting event"),
    "photo_environment": ("an environmental portrait photograph",
                          "a photograph of a real person with their surroundings visible"),
    "photo_edited": ("an edited camera photograph", "a digitally edited photograph taken with a camera"),
    "photo_subject": ("a photo of an animal or object", "a camera photograph of a real animal or physical object"),
    "anime": ("an anime or manga style two-dimensional illustration",
              "a hand-drawn anime character or scene, Japanese animation artwork"),
    "drawing": ("a two-dimensional illustration, concept painting, or drawing",
                "flat artwork drawn or painted by an artist, including digital concept art"),
    "render": ("a computer-generated 3D image with solid modeled forms and simulated shading",
               "a stylized render of three-dimensional geometry, made with 3D graphics software"),
    "render_character": ("a rendered three-dimensional CGI character with modeled surfaces",
                         "a digital 3D character or scene with volumetric geometry and computer-generated shading"),
    "render_realistic": ("a realistic computer-generated 3D render of a scene or product",
                         "a photorealistic CGI scene made in a renderer with simulated materials and lighting"),
    "document": ("a scan or camera photograph of a printed paper document",
                 "a scanned page or a photograph of a physical page with printed text"),
    "screen": ("a screen capture of a desktop, app, web page, game or digital document",
               "a screenshot of a user interface, digital PDF page or on-screen content"),
    "other": ("an ambiguous mixed-media image, collage, pattern, or blank image",
              "an abstract image without a clear photographic or illustrated medium"),
    "mixed": ("a side-by-side collage containing a real photograph and a cartoon illustration",
              "a composite image with a photographic panel next to a hand-drawn or digital artwork panel"),
    "photo_cosplay": ("a camera photograph of a real person cosplaying a fictional character",
                      "a photograph of a human cosplayer posing in a character costume in the real world"),
    "photo_costume_wig": ("a camera photograph of a real person wearing a character costume and a wig",
                          "a photographic portrait of a human cosplayer wearing a costume wig"),
    "photo_cosplay_makeup": ("a photographic portrait of a real cosplayer wearing makeup and a costume",
                             "a camera photo of a real person with theatrical character makeup and a cosplay outfit"),
    "photo_cosplay_convention": ("a documentary photograph of a real cosplayer at an anime convention",
                                 "a camera photo of people dressed in character costumes at a cosplay event"),
    "photo_fictional_costume": ("a camera photograph of a real person dressed as a fictional character",
                                "a real-life photograph of a person in a costume inspired by an imaginary character"),
    "photo_stylized_color": ("a camera photograph of the real world with stylized colors or heavy color grading",
                             "a real camera photograph digitally edited to have dramatic stylized colors"),
}
CATEGORY = {
    "photo": "photo", "photo_people": "photo", "photo_formal": "photo", "photo_group": "photo",
    "photo_places": "photo", "photo_street": "photo", "photo_outdoors": "photo", "photo_subject": "photo",
    "photo_reportage": "photo", "photo_sport": "photo", "photo_environment": "photo", "photo_edited": "photo",
    "document": "document", "anime": "anime", "drawing": "drawing",
    "render": "render", "render_character": "render", "render_realistic": "render",
    "screen": "screen", "other": "other", "mixed": "other",
    "photo_cosplay": "photo", "photo_costume_wig": "photo", "photo_cosplay_makeup": "photo",
    "photo_cosplay_convention": "photo", "photo_fictional_costume": "photo", "photo_stylized_color": "photo",
}
CATEGORY_TYPE = {
    "photo": REAL_LIFE, "anime": DIGITAL_ART, "drawing": DIGITAL_ART,
    "render": DIGITAL_ART, "document": REAL_LIFE,
}
PROMPT_TYPE = {key: CATEGORY_TYPE.get(category, category) for key, category in CATEGORY.items()}
CATEGORY_TITLES = {
    "photo": "Fotografía", "anime": "Anime 2D", "drawing": "Ilustración o dibujo",
    "render": "Render 3D", "document": "Documento físico", "illustration": "Ilustración", "sketch": "Dibujo",
}
DRAWING_PROMPTS = {
    "illustration": ("a finished color illustration", "a polished illustration with painted color and shading"),
    "sketch": ("a sketch or monochrome line drawing", "a pencil sketch or ink drawing made mostly of lines"),
}
METHOD = "myboru-siglip2-prompts-v5"
PRIOR_METHODS = ("myboru-siglip2-prompts-v1", "myboru-siglip2-prompts-v2",
                 "myboru-siglip2-prompts-v3", "myboru-siglip2-prompts-v4")
MIN_MEAN_LOGIT = -8.0
MIN_MARGIN = 1.25
LOOKALIKE_MARGIN = 2.5
# Weaker evidence needs independent separation in both descriptions of the same category.
MIN_COMPARATIVE_LOGIT = -10.0
REVIEW_REASONS = {
    "unsupported_medium": "Tipo visual ambiguo. Podría ser una captura, un medio mixto u otro tipo de imagen.",
    "type_disagreement": "Las descripciones favorecen tipos visuales distintos. La imagen necesita revisión.",
    "weak_evidence": "No hay evidencia suficiente para decidir el tipo visual.",
    "close_types": "La imagen podría corresponder a más de un tipo visual.",
    "document_screen": "La imagen podría ser un documento físico o una página digital.",
    "render_photo": "La imagen podría ser un render fotorrealista o una fotografía.",
}


@dataclass(frozen=True, slots=True)
class ImageTypeDecision:
    image_type: str
    category: str
    scores: dict[str, tuple[float, float]]
    score: float
    margin: float
    reason: str | None = None


def review_summary(decision):
    return REVIEW_REASONS.get(decision.reason, "La imagen necesita revisión manual.")


def score_comparison(scores):
    groups = {}
    for key, pair in scores.items():
        if key in PROMPT_TYPE:
            kind = PROMPT_TYPE[key]
            groups[kind] = max(groups.get(kind, float("-inf")), sum(pair) / 2)
    if DIGITAL_ART not in groups or REAL_LIFE not in groups:
        return ""
    real, art = groups[REAL_LIFE], groups[DIGITAL_ART]
    return f"Vida real {real:+.2f} · Arte digital {art:+.2f} · Vida real menos Arte digital {real - art:+.2f} logits."


def review_diagnostic(decision):
    rationale = review_summary(decision)
    if "aspect:photo" in decision.scores:
        rationale += " La vista con proporciones conservadas tampoco confirmó la fotografía."
    candidate = CATEGORY_TITLES.get(decision.category, decision.category)
    comparison = score_comparison(decision.scores)
    return f"{rationale} Candidata {candidate} ({decision.score:+.2f}) · Margen {decision.margin:.2f}. {comparison}".strip()


def image_type_decision(scores):
    if set(scores) != set(PROMPTS) or any(
        len(pair) != 2 or any(not isfinite(value) for value in pair) for pair in scores.values()
    ):
        raise ValueError("SigLIP 2 devolvió puntuaciones inválidas.")
    averages = {key: sum(pair) / 2 for key, pair in scores.items()}
    best_by_type = {}
    for key in sorted(averages, key=averages.get, reverse=True):
        best_by_type.setdefault(PROMPT_TYPE[key], key)
    kind, second_kind = tuple(best_by_type)[:2]
    top, second = best_by_type[kind], best_by_type[second_kind]
    score, margin = averages[top], averages[top] - averages[second]
    agreement = all(PROMPT_TYPE[max(scores, key=lambda key: scores[key][view])] == kind for view in range(2))
    category = CATEGORY[top]
    reason = None
    if kind not in (DIGITAL_ART, REAL_LIFE):
        reason = "unsupported_medium"
    elif not agreement:
        reason = "type_disagreement"
    elif margin < MIN_MARGIN:
        reason = "close_types"
    elif category == "document" and score - averages["screen"] < LOOKALIKE_MARGIN:
        reason = "document_screen"
    elif top == "render_realistic" and score - averages[best_by_type[REAL_LIFE]] < LOOKALIKE_MARGIN:
        reason = "render_photo"
    elif score < MIN_MEAN_LOGIT:
        alternative_peak = max(max(pair) for key, pair in scores.items() if PROMPT_TYPE[key] != kind)
        corroborated = (
            category != "document" and top != "render_realistic"
            and score >= MIN_COMPARATIVE_LOGIT and margin >= LOOKALIKE_MARGIN
            and min(scores[top]) - alternative_peak >= MIN_MARGIN
        )
        if not corroborated:
            reason = "weak_evidence"
    return ImageTypeDecision(UNCLASSIFIED if reason else kind, category, scores, score, margin, reason)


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
        # The verified checkpoint replaces every persistent tensor. Construct only
        # their metadata so random CPU weights are never allocated and initialized.
        with torch.device("meta"):
            self.model = TransformersSiglipModel(config)
        # Transformers computes these non-persistent position buffers rather than storing them.
        for embedding in (self.model.text_model.embeddings, self.model.vision_model.embeddings):
            positions = embedding.position_ids
            embedding.position_ids = torch.arange(
                positions.shape[-1], dtype=positions.dtype, device="cpu"
            ).expand(positions.shape)
        if any(buffer.is_meta for buffer in self.model.buffers()):
            # Preserve compatibility if a runtime introduces another non-persistent buffer.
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
        with span("transfer" if target == "cuda" else "load", SIGLIP):
            self.model.to(target)
        torch_peak(self.torch, target, "VRAM PyTorch · SigLIP 2")
        self.device = "CUDA" if target == "cuda" else "CPU"
        self.text = self._encode_text(PROMPTS, target)

    def _encode_text(self, prompts, target):
        texts = [text for pair in prompts.values() for text in pair]
        with span("prepare", SIGLIP):
            inputs = self.processor(
                text=texts, padding="max_length", max_length=64, truncation=True, return_tensors="pt",
            )
        with span("transfer" if target == "cuda" else "prepare", SIGLIP):
            inputs = inputs.to(target)
        count(SIGLIP, "text_calls")
        with self.torch.inference_mode():
            features = self.model.get_text_features(
                input_ids=inputs.input_ids, attention_mask=inputs.get("attention_mask"),
            )
            return self.torch.nn.functional.normalize(features, dim=-1)

    def _fallback(self, error):
        self.fallback = f"CUDA no pudo continuar. Se usará CPU. {error}"
        self.text = self.general_text = self.drawing_text = None
        torch_peak(self.torch, "cuda", "VRAM PyTorch · SigLIP 2")
        with span("transfer", SIGLIP):
            self.model.to("cpu")
        with span("cleanup", SIGLIP):
            self.torch.cuda.empty_cache()
        self._prepare("cpu")

    def _embedding(self, image, target):
        with span("prepare", SIGLIP):
            inputs = self.processor(images=image, return_tensors="pt")
        with span("transfer" if target == "cuda" else "prepare", SIGLIP):
            inputs = inputs.to(target)
        count(SIGLIP, "calls")
        device_used(SIGLIP, self.device)
        with cuda_interval(self.torch, target, SIGLIP, "gpu_image"):
            return self.torch.nn.functional.normalize(self.model.get_image_features(**inputs), dim=-1)

    def _logits(self, embedding, text, prompts):
        logits = (embedding @ text.T) * self.model.logit_scale.exp() + self.model.logit_bias
        values = cuda_copy(logits[0].float(), SIGLIP).tolist()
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
            if decision is not None:
                decision = self._check_photo_aspect(image, decision)
            if decision is not None and decision.image_type == DIGITAL_ART and decision.category == "drawing":
                decision = self._refine_drawing(embedding, decision)
            scores = None
            if tag_real and (decision is None or decision.image_type == REAL_LIFE):
                if self.general_text is None:
                    self.general_text = self._encode_text(GENERAL_PROMPTS, self.target)
                scores = self._logits(embedding, self.general_text, GENERAL_PROMPTS)
            return decision, scores

    def _check_photo_aspect(self, image, decision):
        # The default resize may distort a non-square photograph. Check the same frame without stretching.
        width, height = image.size
        if width == height or decision.category != "photo" or decision.reason != "weak_evidence":
            return decision
        if decision.margin < MIN_MARGIN:
            return decision
        side = max(width, height)
        with ImageOps.pad(image, (side, side), color=(127, 127, 127)) as preserved:
            scores = self._logits(self._embedding(preserved, self.target), self.text, PROMPTS)
        corroboration = image_type_decision(scores)
        accepted = corroboration if corroboration.image_type == REAL_LIFE and corroboration.category == "photo" else decision
        return replace(accepted, scores={**decision.scores, **{f"aspect:{key}": pair for key, pair in scores.items()}})

    def _refine_drawing(self, embedding, decision):
        if self.drawing_text is None:
            self.drawing_text = self._encode_text(DRAWING_PROMPTS, self.target)
        scores = self._logits(embedding, self.drawing_text, DRAWING_PROMPTS)
        top, second = sorted(scores, key=lambda category: sum(scores[category]), reverse=True)
        if all(best - other >= MIN_MARGIN for best, other in zip(scores[top], scores[second])):
            decision = replace(decision, category=top)
        return replace(decision, scores={**decision.scores, **scores})

    def _read_and_score(self, path, expected, score):
        with ExitStack() as original:
            with span("read", SIGLIP):
                stream, record = original.enter_context(open_original(path))
                if signature(record) != expected:
                    raise ValueError("La imagen cambió desde el escaneo.")
            with ExitStack() as images:
                with span("read", SIGLIP):
                    raster = images.enter_context(reduced_image(stream, record.size, (512, 512)))
                    image = images.enter_context(raster.convert("RGB"))
                try:
                    scores = score(image)
                except (RuntimeError, OSError) as error:
                    if self.device != "CUDA":
                        raise
                    self._fallback(error)
                    scores = score(image)
            with span("read", SIGLIP):
                if signature(quick_record(path)) != expected:
                    raise ValueError("La imagen cambió durante el análisis.")
            return scores

    def score(self, path, expected):
        return self._read_and_score(path, expected, self._score)

    def predict(self, path, expected):
        decision, _ = self.analyze(path, expected, classify=True, tag_real=False)
        return decision

    def analyze(self, path, expected, *, classify, tag_real):
        return self._read_and_score(path, expected, lambda image: self._analyze(image, classify, tag_real))

    def close(self):
        torch_peak(self.torch, self.target, "VRAM PyTorch · SigLIP 2")
        self.model = self.text = self.general_text = self.drawing_text = None
        if self.torch.cuda.is_initialized():
            self.torch.cuda.empty_cache()
