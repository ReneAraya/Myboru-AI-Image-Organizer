"""Compara PixAI FP32, FP16 mixto e híbrido con imágenes sintéticas o una carpeta elegida."""
import argparse
import json
import os
import sys
from collections import Counter
from contextlib import closing, nullcontext, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

import numpy as np

from benchmark_pixai_cuda import ROOT, GpuProbe, UnsafeGPU, autocast_fp16, fixtures, measure, varied_fixtures

sys.path.insert(0, str(ROOT))

from animelibrary.ai_jobs import InferenceJob
from animelibrary.ai_model import AiOptions
from animelibrary.analysis_timing import AnalysisTiming, PIXAI, span
from animelibrary.config import AppPaths
from animelibrary.content_rating import RATING_NAMES, rating_for
from animelibrary.database import connect, initialize
from animelibrary.files import (EXTENSIONS, is_link, native_path, open_original,
                                quick_record, require_plain_directory, signature)
from animelibrary.indexer import ScanControl
from animelibrary.organization import REVIEW, anime_name, rebuild_reviews, settings
from animelibrary.pixai_assets import load_pixai
from animelibrary.pixai_worker import LocalPixai, interpret, prepare_pixels
from animelibrary.tag_store import PIXAI_SOURCE
from animelibrary.tagging import TagSuggestion
from validate_faces_live import memory_mib, offline


REVIEW_WIDTH = .003
WIDTHS = (.001, REVIEW_WIDTH, .005)
MODES = ("fp32", "amp_fp16", "hybrid")
RECOVERABLE_GPU_ERRORS = (RuntimeError, ValueError)


def selected_files(folder):
    folder = Path(os.path.abspath(folder))
    if os.name == "nt" and (len(folder.drive) != 2 or not folder.drive.endswith(":")):
        raise ValueError("La comparación requiere una carpeta local")
    require_plain_directory(folder)
    with os.scandir(native_path(folder)) as listing:
        return sorted((folder / item.name for item in listing
                       if Path(item.name).suffix.lower() in EXTENSIONS
                       and item.is_file(follow_symlinks=False) and not is_link(item.stat(follow_symlinks=False))),
                      key=lambda path: (path.name.casefold(), path.name))


def prepare_samples(paths, model):
    trace = AnalysisTiming()
    tensors, errors = [], 0
    with trace.activate():
        for path in paths:
            try:
                with span("read", PIXAI), open_original(path, locked=True) as (stream, info):
                    pixels = prepare_pixels(stream, info.size, model.processor)
                    if signature(quick_record(path)) != signature(info):
                        raise OSError("La entrada cambió durante la lectura")
                tensors.append(pixels)
            except (OSError, ValueError):
                errors += 1
    buckets = {name: elapsed / 1e6 for name, source, elapsed in trace.snapshot().stages if source == PIXAI}
    return tensors, {"read_decode_ms": buckets.get("read", 0), "prepare_ms": buckets.get("prepare", 0),
                     "unreadable_or_rejected": errors}


class ProposalLab:
    """Reuse the real tag persistence and proposal rules in a disposable SQLite database."""

    def __init__(self, conn, bundle, options):
        self.conn = conn
        self.writer = InferenceJob(conn, options, bundle, ScanControl(), lambda _: None, lambda _: None)
        self.digest = b"\x01" * 32
        with conn:
            scan = conn.execute("INSERT INTO scans(roots,status) VALUES ('[]','complete')").lastrowid
            self.image = conn.execute(
                """INSERT INTO images(path_key,path,name,directory,extension,sha256,seen_run,image_type)
                   VALUES ('fixture','fixture','fixture','','.png',?,?,'digital_art')""",
                (self.digest, scan),
            ).lastrowid
        rule = settings(conn)
        self.candidate, self.confidence = rule["candidate"], rule["confidence"]

    def evaluate(self, labels, uncertain):
        conn, image = self.conn, self.image
        # Roll back each evaluation, including its tag vocabulary, so modes see identical input state.
        conn.execute("SAVEPOINT precision_comparison")
        try:
            self.writer._save_labels(image, [TagSuggestion(kind, name, PIXAI_SOURCE, value)
                                             for kind, name, value in labels])
            conn.execute("INSERT INTO pixai_inference VALUES (?,?,?,'done',?,NULL)",
                         (image, self.digest, self.writer.key, uncertain))
            rebuild_reviews(conn, (image,))
            status, anime, candidates, crossover = conn.execute(
                """SELECT r.state,t.name,r.candidates,r.crossover FROM organization_review r
                   LEFT JOIN tags t ON t.id=r.tag_id WHERE r.image_id=?""", (image,),
            ).fetchone()
            rating = rating_for(conn, image)
            ordered = sorted(json.loads(candidates),
                             key=lambda item: (-(item[1] if item[1] is not None else -1),
                                               anime_name(item[0]).casefold()))
            proposal = (status, anime, tuple(item[0] for item in ordered), bool(crossover))
            return proposal, rating.code if rating is not None else None
        finally:
            conn.execute("ROLLBACK TO precision_comparison")
            conn.execute("RELEASE precision_comparison")


@dataclass(frozen=True)
class Outcome:
    scores: np.ndarray
    labels: tuple
    confidence_order: tuple
    rating: str | None
    uncertain: bool
    proposal: tuple


def outcome(scores, model, lab):
    labels, uncertain = interpret(scores.tolist(), model.tags, model.groups, model.thresholds)
    proposal, rating = lab.evaluate(labels, uncertain)
    ordered = sorted(labels, key=lambda label: -label[2])
    return Outcome(scores, tuple((kind, name) for kind, name, _ in labels),
                   tuple((kind, name) for kind, name, _ in ordered), rating, uncertain, proposal)


class ReviewRule:
    def __init__(self, model, lab):
        self.groups = {}
        self.thresholds = model.thresholds
        offset = 0
        for category, count in model.groups:
            self.groups[category] = slice(offset, offset + count)
            offset += count
        rating = self.groups.get("rating", slice(0, 0))
        self.rating_indexes = [index for index in range(rating.start, rating.stop)
                               if model.tags[index] in RATING_NAMES]
        self.anime_boundaries = (lab.candidate, lab.confidence)

    def reasons(self, prediction, width):
        scores = prediction.scores.astype(np.float64, copy=False)
        reasons = set()
        for kind, section in self.groups.items():
            values, threshold = scores[section], self.thresholds[kind]
            if np.any(np.abs(values - threshold) <= width):
                reasons.add(f"threshold:{kind}")
            if kind in ("character", "copyright"):
                if np.any(np.abs(values - (threshold - .035)) <= width):
                    reasons.add("uncertainty_boundary")
                ranked = np.sort(values[values > threshold])
                if np.any(np.diff(ranked) <= 2 * width):
                    reasons.add(f"confidence_gap:{kind}")
            if kind == "copyright" and any(np.any(np.abs(values - limit) <= width)
                                           for limit in self.anime_boundaries):
                reasons.add("proposal_boundary")
        ratings = sorted(value for value in scores[self.rating_indexes]
                         if value > self.thresholds.get("rating", 1))
        if len(ratings) >= 2 and ratings[-1] - ratings[-2] <= 2 * width:
            reasons.add("rating_gap")
        if prediction.uncertain:
            reasons.add("uncertain")
        if prediction.proposal[0] == REVIEW:
            reasons.add("proposal_review")
        return reasons


def decisions_changed(reference, other):
    fields = {
        "labels": set(reference.labels) != set(other.labels),
        "label_order": reference.labels != other.labels,
        "confidence_order": reference.confidence_order != other.confidence_order,
        "anime_labels": {name for kind, name in reference.labels if kind == "anime"}
        != {name for kind, name in other.labels if kind == "anime"},
        "character_labels": {name for kind, name in reference.labels if kind == "character"}
        != {name for kind, name in other.labels if kind == "character"},
        "rating": reference.rating != other.rating,
        "uncertainty": reference.uncertain != other.uncertain,
        "proposal": reference.proposal != other.proposal,
        "proposal_state": reference.proposal[0] != other.proposal[0],
        "proposal_anime": reference.proposal[1] != other.proposal[1],
        "proposal_candidates": set(reference.proposal[2]) != set(other.proposal[2]),
        "proposal_candidate_order": reference.proposal[2] != other.proposal[2],
        "proposal_crossover": reference.proposal[3] != other.proposal[3],
    }
    return {key for key, changed in fields.items() if changed}


def distribution(values):
    values = np.asarray(values)
    if not values.size:
        return {"count": 0}
    p50, p95, p99 = np.percentile(values, (50, 95, 99))
    return {"count": int(values.size), "mean": float(np.mean(values)), "p50": float(p50),
            "p95": float(p95), "p99": float(p99), "max": float(np.max(values))}


def coverage(predictions):
    labels = Counter()
    states = Counter()
    for result in predictions:
        labels.update({kind for kind, _ in result.labels})
        states[result.proposal[0]] += 1
    return {"images_with_emitted_labels": {kind: labels[kind] for kind in ("anime", "character", "visual")},
            "proposal_states": dict(states)}


def quality(reference, candidates, rule):
    pairs = [(reference[index], candidate) for index, candidate in candidates.items() if index in reference]
    changes = Counter()
    policy = {str(width): Counter(selected=0, false_negatives=0, false_positives=0,
                                  margins_only_false_negatives=0) for width in WIDTHS}
    delta, crossings, near = [], Counter(), Counter()
    changed_pairs = 0
    for base, other in pairs:
        different = decisions_changed(base, other)
        changed_pairs += bool(different)
        changes.update(different)
        delta.append(np.abs(base.scores - other.scores))
        for name, section in rule.groups.items():
            threshold = rule.thresholds[name]
            before, after = base.scores[section].astype(np.float64), other.scores[section].astype(np.float64)
            crossings[name] += int(np.count_nonzero((before > threshold) != (after > threshold)))
            near[name] += int(np.count_nonzero(np.abs(after - threshold) <= REVIEW_WIDTH))
        for width in WIDTHS:
            reasons = rule.reasons(other, width)
            row = policy[str(width)]
            row["selected"] += bool(reasons)
            row["false_negatives"] += bool(different and not reasons)
            row["false_positives"] += bool(reasons and not different)
            row["margins_only_false_negatives"] += bool(different and not (reasons - {"uncertain", "proposal_review"}))
    matrix = np.stack(delta) if delta else np.empty((0, 0))
    return {"pairs": len(pairs), "changed_pairs": changed_pairs,
            "baseline_coverage": coverage(base for base, _ in pairs),
            "candidate_coverage": coverage(other for _, other in pairs),
            "decision_differences": dict(sorted(changes.items())), "absolute_score_delta": distribution(matrix),
            "score_delta_by_group": {kind: distribution(matrix[:, section]) for kind, section in rule.groups.items()},
            "emission_crossings": dict(crossings), "scores_near_fp16_threshold": dict(near),
            "review_rule": {width: {**row,
                                    "review_percent": 100 * row["selected"] / len(pairs) if pairs else None,
                                    "miss_percent_of_changed": 100 * row["false_negatives"] / changed_pairs
                                    if changed_pairs else None}
                            for width, row in policy.items()}}


def attempt(model, pixels, mode, lab):
    torch = model.torch

    def checked_forward(value):
        raw = model.model(value)
        return torch.where(torch.isfinite(raw), raw, torch.nan)

    try:
        with autocast_fp16(model) if mode == "amp_fp16" else nullcontext():
            scores, _, stream = measure(model, pixels, checked_forward)
        result = outcome(scores, model, lab)
    except RECOVERABLE_GPU_ERRORS as error:
        if isinstance(error, torch.OutOfMemoryError):
            category = "out_of_memory"
        elif isinstance(error, ValueError):
            category = "invalid_scores"
        else:
            category = "incompatible_or_runtime"
        return None, None, category
    return result, stream, None


def hybrid_attempt(model, image, lab, rule, probe):
    mixed, stream, error = attempt(model, image, "amp_fp16", lab)
    reasons = {error} if error else rule.reasons(mixed, REVIEW_WIDTH)
    streams = {"amp_fp16": stream} if stream is not None else {}
    if not reasons:
        return mixed, streams, reasons, None
    probe.check()
    if error == "out_of_memory":
        model.torch.cuda.empty_cache()
    output, stream32, failure = attempt(model, image, "fp32", lab)
    if stream32 is not None:
        streams["fp32"] = stream32
    return output, streams, reasons, failure


def run_pass(model, images, mode, probe, lab, rule, preparation_ms):
    results, streams, reasons, errors = {}, {mode: []} if mode != "hybrid" else {"fp32": [], "amp_fp16": []}, Counter(), Counter()
    reviewed, attempted, stop = 0, 0, None
    torch = model.torch
    torch.cuda.reset_peak_memory_stats()
    ram_samples = []
    begin = perf_counter()
    try:
        for index, pixels in enumerate(images):
            probe.check()
            attempted += 1
            if mode == "hybrid":
                output, intervals, flags, failure = hybrid_attempt(model, pixels, lab, rule, probe)
                reviewed += bool(flags)
                reasons.update(flags)
                for precision, interval in intervals.items():
                    streams[precision].append(interval)
            else:
                output, interval, failure = attempt(model, pixels, mode, lab)
                if interval is not None:
                    streams[mode].append(interval)
            if failure:
                errors[failure] += 1
            else:
                results[index] = output
            if (rss := memory_mib().get("rss_mib")) is not None:
                ram_samples.append(rss)
            probe.check()
    except UnsafeGPU as error:
        stop = str(error)
    elapsed = perf_counter() - begin
    complete = len(results) == len(images)
    summary = {"mode": mode, "attempted": attempted, "completed": len(results), "errors": dict(errors),
               "wall_ms": elapsed * 1000, "images_per_second": len(results) / elapsed if elapsed else None,
               "stream_ms": {kind: {"calls": len(values), "median": median(values), "total": sum(values)}
                             for kind, values in streams.items() if values},
               "total_including_preparation_ms": elapsed * 1000 + preparation_ms if complete else None,
               "reviewed": reviewed, "review_percent": 100 * reviewed / attempted if attempted else None,
               "review_reasons": dict(sorted(reasons.items())),
               "vram_peak_allocated_mib": round(torch.cuda.max_memory_allocated() / 2**20, 1),
               "vram_peak_reserved_mib": round(torch.cuda.max_memory_reserved() / 2**20, 1),
               "ram_sampled_max_mib": max(ram_samples, default=None), "stopped": stop}
    return results, summary


def run_comparison(model, images, probe, lab, rounds, preparation_ms):
    torch = model.torch
    rule = ReviewRule(model, lab)
    settings = torch.nn.attention
    warmup = {}
    performed = []
    with torch.inference_mode(), settings.sdpa_kernel([settings.SDPBackend.EFFICIENT_ATTENTION,
                                                       settings.SDPBackend.MATH]):
        for mode in MODES[:2]:
            probe.check()
            started = perf_counter()
            _, _, failure = attempt(model, images[0], mode, lab)
            warmup[mode] = {"ms": (perf_counter() - started) * 1000, "error": failure}
            if failure == "out_of_memory":
                torch.cuda.empty_cache()
        for turn in range(rounds):
            summaries, outcomes = [], {}
            for mode in MODES if turn % 2 == 0 else reversed(MODES):
                torch.cuda.empty_cache()
                outcome_by_index, summary = run_pass(model, images, mode, probe, lab, rule, preparation_ms)
                summaries.append(summary)
                outcomes[mode] = outcome_by_index
                if summary["stopped"]:
                    break
            baseline = outcomes.get("fp32", {})
            performed.append({"passes": summaries,
                              "comparison": {mode: quality(baseline, results, rule)
                                             for mode, results in outcomes.items() if mode != "fp32"}})
            if summaries[-1]["stopped"]:
                break
    return {"warmup": warmup, "rounds": performed, "active_review_width": REVIEW_WIDTH}


def compare_folder(args):
    root = ROOT / "temp"
    root.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=root, prefix="compare-pixai-") as directory:
        temp = Path(directory)
        paths = selected_files(args.folder) if args.folder is not None else varied_fixtures(
            list(fixtures(temp / "synthetic", min(args.limit, 6)))
        )
        if not paths:
            return {"status": "no_supported_files"}
        tests = paths[:args.limit]
        bundle = load_pixai(AppPaths())
        if bundle is None:
            return {"status": "no_verified_weights"}
        options = AiOptions(model=PIXAI_SOURCE)
        database = temp / "precision.sqlite3"
        initialize(database)
        with GpuProbe() as probe, closing(connect(database)) as conn:
            probe.check()
            started = perf_counter()
            model = LocalPixai(bundle.path, True, options.pixai_thresholds)
            load_ms = (perf_counter() - started) * 1000
            if not model.cuda or model.torch.cuda.device_count() != 1:
                return {"status": "requires_one_visible_cuda_gpu"}
            images, preparation = prepare_samples(tests, model)
            if not images:
                return {"status": "no_readable_images", "requested": len(tests), **preparation}
            lab = ProposalLab(conn, bundle, options)
            comparison_started = perf_counter()
            result = run_comparison(model, images, probe, lab, args.rounds,
                                    preparation["read_decode_ms"] + preparation["prepare_ms"])
            status = "partial" if any(item["completed"] != len(images)
                                      for turn in result["rounds"] for item in turn["passes"]) else "complete"
            if any(item["stopped"] for turn in result["rounds"] for item in turn["passes"]):
                status = "stopped_for_gpu_safety"
            return {"status": status, "input": "selected_folder" if args.folder else "synthetic",
                    "eligible_files": len(paths), "requested": len(tests), "prepared": len(images),
                    "model_load_ms": load_ms, "model": model.describe(), "resolution": list(images[0].shape[-2:]),
                    "gpu": probe.summary(comparison_started, perf_counter()), **memory_mib(), **preparation, **result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--folder", type=Path, help="Carpeta local elegida expresamente, sin recorrer subcarpetas")
    source.add_argument("--synthetic", action="store_true", help="Usar imágenes temporales generadas por la herramienta")
    parser.add_argument("--limit", type=int, choices=range(1, 17), default=6)
    parser.add_argument("--rounds", type=int, choices=(1, 2), default=2)
    args = parser.parse_args()
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1", DO_NOT_TRACK="1")
    sys.addaudithook(offline)
    try:
        with redirect_stdout(sys.stderr):
            report = compare_folder(args)
    except UnsafeGPU as error:
        report = {"status": "stopped_for_gpu_safety", "reason": str(error)}
    except KeyboardInterrupt:
        report = {"status": "cancelled"}
    except (OSError, RuntimeError, ValueError):
        report = {"status": "failed", "reason": "No se pudo preparar la entrada local o ejecutar PixAI"}
    print(json.dumps(report, ensure_ascii=True, allow_nan=False))
    return int(report["status"] != "complete")


if __name__ == "__main__":
    raise SystemExit(main())
