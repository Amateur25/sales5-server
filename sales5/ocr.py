"""Local, read-only PDF OCR with hash-isolated, atomic page checkpoints.

RapidOCR's bundled Chinese/English PP-OCR models run on CPU. Machine text is
always partial evidence requiring original-page review; this module never
changes source PDFs or marks an unreadable image page successfully parsed.
"""
from __future__ import annotations

import atexit
from functools import lru_cache
import hashlib
from importlib import metadata, util
import json
import math
import multiprocessing
import os
from pathlib import Path
import queue
import threading
import time
import uuid

from .extractors import _append


RENDER_DPI = 300
MAX_PIXELS = 12_000_000
MAX_SIDE = 2600
PAGE_TIMEOUT = 120.0
NATIVE_MIN_ALNUM = 40
OCR_OPTIONS = {
    "intra_op_num_threads": 1,
    "inter_op_num_threads": 1,
    "det_use_cuda": False,
    "cls_use_cuda": False,
    "rec_use_cuda": False,
    "det_use_dml": False,
    "cls_use_dml": False,
    "rec_use_dml": False,
    "text_score": 0.30,
    "det_limit_side_len": 1920,
    "det_limit_type": "max",
    "max_side_len": 6000,
    "rec_batch_num": 6,
}
REVIEW_WARNING = "OCR machine recognition requires original-page review; model names, units and values are not manually verified"


def _sha256(path):
    try:
        with Path(path).open("rb") as source:
            return hashlib.file_digest(source, "sha256").hexdigest()
    except OSError:
        # Synology placeholders can require the project's normal read-only reader.
        from .source_io import native_hash
        return native_hash(path)


@lru_cache(maxsize=1)
def _rapid_identity():
    """Hash the shipped model bytes and config, rather than trusting filenames."""
    identity = {}
    for package in ("rapidocr_onnxruntime", "onnxruntime", "pymupdf"):
        try:
            identity[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            identity[package] = "unavailable"
    spec = util.find_spec("rapidocr_onnxruntime")
    if spec and spec.origin:
        package_root = Path(spec.origin).parent
        assets = sorted((package_root / "models").glob("*.onnx"))
        assets += [package_root / "config.yaml"]
        identity["assets"] = {str(p.relative_to(package_root)): _sha256(p) for p in assets if p.is_file()}
    return identity


def _backend():
    backend = os.environ.get("SALES5_OCR_BACKEND", "tesseract").lower()
    if backend not in {"tesseract", "rapidocr"}:
        raise ValueError("SALES5_OCR_BACKEND must be tesseract or rapidocr")
    return backend


def _engine_identity():
    if _backend() == "rapidocr":
        return _rapid_identity()
    from .tesseract import identity
    return identity()


def _preprocess_mode():
    mode = os.environ.get("SALES5_OCR_PREPROCESS", "none").lower()
    if mode not in {"none", "adaptive"}:
        raise ValueError("SALES5_OCR_PREPROCESS must be none or adaptive")
    return mode


def _configuration():
    config = {
        "schema": "sales5-pdf-ocr-v1",
        "backend": _backend(),
        "engine": _engine_identity(),
        "options": OCR_OPTIONS,
        "onnx_cpu_memory_arena": True,
        "render_dpi": RENDER_DPI,
        "max_pixels": MAX_PIXELS,
        "max_side": MAX_SIDE,
        "native_min_alnum": NATIVE_MIN_ALNUM,
        "rotations": [0, 90, 270, 180],
        "rotation_retry_confidence": 0.75,
    }
    if _preprocess_mode() == "adaptive":
        import cv2
        config["preprocess"] = {
            "mode": "adaptive", "implementation": "opencv", "opencv_version": cv2.__version__,
            "grayscale": "COLOR_RGB2GRAY", "method": "ADAPTIVE_THRESH_GAUSSIAN_C",
            "threshold_type": "THRESH_BINARY", "max_value": 255, "block_size": 51, "C": 15,
            "output": "COLOR_GRAY2RGB",
        }
    return config


def ocr_cache_identity() -> str:
    """Return the engine/model/config SHA used by page and outer-file caches."""
    return hashlib.sha256(json.dumps(_configuration(), sort_keys=True).encode("utf-8")).hexdigest()


def _create_engine():
    """Enable ORT allocation reuse without changing model pixels or weights.

    RapidOCR 1.4.4 hardcodes its CPU arena off. Its documented session factory
    exposes the SessionOptions but no constructor flag for this setting. Apply
    the override only while constructing this isolated worker's three sessions,
    then immediately restore the upstream factory.
    """
    from rapidocr_onnxruntime import RapidOCR
    from rapidocr_onnxruntime.utils import OrtInferSession

    original = OrtInferSession._init_sess_opts

    def options(config):
        configured = original(config)
        configured.enable_cpu_mem_arena = True
        return configured

    OrtInferSession._init_sess_opts = staticmethod(options)
    try:
        return RapidOCR(**OCR_OPTIONS)
    finally:
        OrtInferSession._init_sess_opts = staticmethod(original)


def _ocr_process(requests, replies):
    """Persistent isolated engine: parent can terminate an overdue native call."""
    try:
        engine = _create_engine()
    except Exception as exc:
        replies.put({"error": f"{type(exc).__name__}: {exc}"})
        return
    while True:
        image = requests.get()
        if image is None:
            return
        try:
            results, timings = engine(image, use_cls=True)
            # Convert NumPy scalars/arrays before crossing the process boundary.
            normalized = _normalize_results(results)
            replies.put({"results": normalized, "timings": timings})
        except Exception as exc:
            replies.put({"error": f"{type(exc).__name__}: {exc}"})


class _Worker:
    def __init__(self):
        context = multiprocessing.get_context("spawn")
        self.requests = context.Queue(maxsize=1)
        self.replies = context.Queue(maxsize=1)
        self.process = context.Process(target=_ocr_process, args=(self.requests, self.replies), daemon=True)
        self.process.start()

    def call(self, image, *, timeout):
        started = time.monotonic()
        try:
            self.requests.put(image, timeout=timeout)
            payload = self.replies.get(timeout=max(0.001, timeout - (time.monotonic() - started)))
        except (queue.Empty, queue.Full) as exc:
            self.close()
            raise TimeoutError(f"OCR exceeded {PAGE_TIMEOUT:g} seconds; worker terminated; page remains retryable") from exc
        if "error" in payload:
            raise RuntimeError(payload["error"])
        # Preserve the public RapidOCR result shape for fault-injection tests.
        return [[r["box"], r["text"], r["confidence"]] for r in payload["results"]], payload["timings"]

    def close(self):
        if self.process.is_alive():
            self.process.terminate()
            self.process.join(timeout=3)
            if self.process.is_alive():
                self.process.kill()
                self.process.join(timeout=2)
        self.requests.cancel_join_thread()
        self.replies.cancel_join_thread()
        self.requests.close()
        self.replies.close()


_local = threading.local()
_workers = []
_workers_lock = threading.Lock()


def close_ocr_workers():
    """Release persistent OCR processes at shutdown (also useful for batch tools)."""
    with _workers_lock:
        workers, _workers[:] = list(_workers), []
    for worker in workers:
        worker.close()


atexit.register(close_ocr_workers)


def _run_ocr(image):
    worker = getattr(_local, "worker", None)
    alive = worker is not None and (worker.is_alive() if hasattr(worker, "is_alive") else worker.process.is_alive())
    if not alive:
        if _backend() == "tesseract":
            from .tesseract import TesseractWorker
            worker = TesseractWorker()
        else:
            worker = _Worker()
        _local.worker = worker
        with _workers_lock:
            _workers.append(worker)
    remaining = min(PAGE_TIMEOUT, getattr(_local, "deadline", time.monotonic() + PAGE_TIMEOUT) - time.monotonic())
    if remaining <= 0:
        raise TimeoutError("OCR page time budget exhausted; page remains retryable")
    return worker.call(image, timeout=remaining)


def _normalize_results(results):
    normalized = []
    for item in results or []:
        if isinstance(item, dict):
            box, text, confidence = item["box"], item["text"], item["confidence"]
        else:
            box, text, confidence = item[:3]
        if text and str(text).strip():
            normalized.append({"box": [[float(x), float(y)] for x, y in box], "text": str(text), "confidence": float(confidence)})
    return normalized


def _native_usable(text):
    return sum(c.isalnum() for c in text) >= NATIVE_MIN_ALNUM and text.count("\ufffd") <= max(1, len(text) // 50)


def _render(page):
    import numpy as np
    import pymupdf

    width, height = page.rect.width, page.rect.height
    if width <= 0 or height <= 0:
        raise ValueError("PDF page has invalid dimensions")
    scale = min(RENDER_DPI / 72, math.sqrt(MAX_PIXELS / (width * height)), MAX_SIDE / max(width, height))
    # MuPDF rounds pixel dimensions upward; leave enough margin only when that
    # rounding would exceed the configured bound.
    while math.ceil(width * scale) * math.ceil(height * scale) > MAX_PIXELS or math.ceil(max(width, height) * scale) > MAX_SIDE:
        scale *= 0.999
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csRGB, alpha=False)
    image = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(pixmap.height, pixmap.width, 3).copy()
    return image, {"requested_dpi": RENDER_DPI, "effective_dpi": round(scale * 72, 3), "width": pixmap.width, "height": pixmap.height, "pdf_rotation": page.rotation}


def _pixel_blank(image):
    # Intentionally conservative. Uniform white pixels qualify; an unreadable
    # figure, watermark or small text does not become a "blank page" guess.
    return bool(image.size and image.min() >= 250 and int(image.max()) - int(image.min()) <= 5)


def _quality(results):
    count = sum(sum(c.isalnum() for c in r["text"]) for r in results)
    score = sum(r["confidence"] * len(r["text"]) for r in results) / max(1, sum(len(r["text"]) for r in results))
    return count, score


def _recognize(image):
    import numpy as np

    started = time.monotonic()
    attempts, best = [], None
    previous_deadline = getattr(_local, "deadline", None)
    _local.deadline = started + PAGE_TIMEOUT
    try:
        for rotation in (0, 90, 270, 180):
            # Four attempts share one per-page budget; a single hung call is
            # killed by _Worker, with only the remaining time allowed.
            if time.monotonic() - started >= PAGE_TIMEOUT:
                break
            rotated = image if rotation == 0 else np.ascontiguousarray(np.rot90(image, rotation // 90))
            raw, timings = _run_ocr(rotated)
            results = _normalize_results(raw)
            count, score = _quality(results)
            attempt = {"rotation_ccw": rotation, "results": results, "timings": timings, "alnum_count": count, "mean_confidence": score}
            attempts.append(attempt)
            # Penalize low-confidence hallucinations rather than preferring quantity.
            rank = count * score * score
            if best is None or rank > best[0]:
                best = (rank, attempt)
            if count >= 8 and score >= 0.75:
                break
    finally:
        if previous_deadline is None:
            del _local.deadline
        else:
            _local.deadline = previous_deadline
    selected = best[1] if best else {"rotation_ccw": 0, "results": [], "mean_confidence": 0.0}
    return {"results": selected["results"], "rotation_ccw": selected["rotation_ccw"], "mean_confidence": selected["mean_confidence"], "attempts": attempts, "elapsed_seconds": round(time.monotonic() - started, 3)}


def _write_json(path, payload):
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_checkpoint(path, source_hash, config_hash, page):
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload["source_sha256"] == source_hash and payload["config_sha256"] == config_hash and payload["page"] == page and payload["status"] in {"native", "blank", "ocr"}:
            if payload["status"] == "ocr" and not payload.get("results"):
                return None
            return payload
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


class _PageSelectionError(ValueError):
    """Reject invalid physical page scheduling before recognizing any page."""


def extract_pdf_ocr(path: Path, cache_dir: Path, *, source_sha256: str | None = None,
                    page_numbers=None) -> dict:
    """Extract native/OCR page evidence; every generated file goes in cache_dir.

    Successful page checkpoints survive interruption. Failed/no-text pages are
    recorded but retried next call. Cache identity includes source/model bytes,
    renderer/engine versions and inference settings. OCR confidence/boxes refer
    to the selected rendered image after ``rotation_ccw`` and are never claims
    of factual correctness. ``page_numbers`` contains unique physical page
    numbers starting at 1; it only schedules checkpoint prefill and never
    changes the source/configuration identity or claims whole-document success.
    """
    _preprocess_mode()  # Reject a misspelled explicit mode before reading sources.
    requested = None
    if page_numbers is not None:
        try:
            requested = list(page_numbers)
        except TypeError as exc:
            raise _PageSelectionError("page_numbers must be a nonempty sequence of physical page numbers") from exc
        if (not requested or any(type(number) is not int or number < 1 for number in requested)
                or len(set(requested)) != len(requested)):
            raise _PageSelectionError("page_numbers must contain unique positive integer physical page numbers")
        requested.sort()
    path, cache_dir = Path(path), Path(cache_dir)
    chunks, warnings, page_reports = [], [], []
    report = {"status": "failed", "chunks": chunks, "error": None, "parser": "pymupdf+tesseract.js" if _backend() == "tesseract" else "pymupdf+rapidocr_onnxruntime", "ocr": {"pages": page_reports}}
    if requested is not None:
        report["scope"] = "page_subset"
        report["ocr"]["requested_pages"] = requested
    had_ocr = False
    unresolved = []
    try:
        if not path.is_file():
            raise FileNotFoundError(f"PDF source not found: {path}")
        source_hash = _sha256(path)
        if source_sha256 is not None and source_sha256.lower() != source_hash:
            raise ValueError("Source SHA256 changed before OCR; old cached evidence was not used")
        config = _configuration()
        config_hash = ocr_cache_identity()
        # A single full SHA256 still isolates source+configuration while leaving
        # room for atomic temporary filenames below Windows' common path limit.
        cache_key = hashlib.sha256(f"{source_hash}:{config_hash}".encode("ascii")).hexdigest()
        checkpoint_dir = cache_dir / "pdf-ocr" / cache_key
        checkpoint_dir.mkdir(parents=True, exist_ok=True)
        _write_json(checkpoint_dir / "config.json", config)
        report["ocr"].update({"source_sha256": source_hash, "config_sha256": config_hash, "checkpoint_dir": str(checkpoint_dir)})
        import pymupdf
        with pymupdf.open(path) as document:
            if document.needs_pass:
                raise ValueError("Encrypted PDF requires a password")
            if requested is not None:
                if requested[-1] > len(document):
                    raise _PageSelectionError(f"Requested physical page {requested[-1]} exceeds total pages {len(document)}")
                report["ocr"]["total_pages"] = len(document)
                warnings.append("Page subset prefill: only requested physical pages were processed; whole document remains incomplete")
            for number in requested if requested is not None else range(1, len(document) + 1):
                page = document.load_page(number - 1)
                checkpoint = checkpoint_dir / f"page-{number:06d}.json"
                entry = {"source_sha256": source_hash, "config_sha256": config_hash, "page": number}
                native_text = ""
                try:
                    native_text = page.get_text("text", sort=True)
                    _append(chunks, f"page {number}", native_text)
                except Exception as exc:
                    warnings.append(f"page {number} native extraction failed: {type(exc).__name__}: {exc}")
                try:
                    cached = _read_checkpoint(checkpoint, source_hash, config_hash, number)
                    if cached:
                        entry = cached
                        if not native_text and cached.get("native_text"):
                            _append(chunks, f"page {number}", cached["native_text"])
                    elif _native_usable(native_text):
                        entry.update({"status": "native", "native_text": native_text})
                        _write_json(checkpoint, entry)
                    else:
                        image, rendered = _render(page)
                        entry.update({"native_text": native_text, "render": rendered})
                        if not native_text.strip() and _pixel_blank(image):
                            entry.update({"status": "blank", "blank_method": "all rendered RGB pixels >=250 and range <=5; no native text", "results": []})
                        else:
                            had_ocr = True
                            preprocess = config.get("preprocess")
                            if preprocess:
                                import cv2
                                gray = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY)
                                binary = cv2.adaptiveThreshold(
                                    gray, preprocess["max_value"], cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                    cv2.THRESH_BINARY, preprocess["block_size"], preprocess["C"])
                                image = cv2.cvtColor(binary, cv2.COLOR_GRAY2RGB)
                                entry["preprocess"] = dict(preprocess)
                            recognized = _recognize(image)
                            entry.update(recognized)
                            entry["status"] = "ocr" if recognized["results"] else "unresolved"
                            if not recognized["results"]:
                                entry["error"] = "nonblank page has no recognized text; not verified blank"
                        _write_json(checkpoint, entry)
                    if entry["status"] == "ocr":
                        had_ocr = True
                        text = "\n".join(result["text"] for result in entry["results"])
                        _append(chunks, f"page {number}, OCR (machine recognition; verify original)", text)
                    elif entry["status"] == "unresolved":
                        unresolved.append(number)
                        warnings.append(f"page {number}: {entry['error']}")
                    elif entry["status"] == "blank":
                        warnings.append(f"page {number}: rendered pixel-blank; no text evidence")
                    page_reports.append({"page": number, "status": entry["status"], "checkpoint": str(checkpoint), "rotation_ccw": entry.get("rotation_ccw"), "mean_confidence": entry.get("mean_confidence")})
                except Exception as exc:
                    unresolved.append(number)
                    message = f"{type(exc).__name__}: {exc}"
                    warnings.append(f"page {number} OCR failed: {message}")
                    entry.update({"status": "failed", "error": message})
                    try:
                        _write_json(checkpoint, entry)
                    except OSError as cache_exc:
                        warnings.append(f"page {number} checkpoint write failed: {cache_exc}")
                    page_reports.append({"page": number, "status": "failed", "checkpoint": str(checkpoint), "error": message})
        if _sha256(path) != source_hash:
            chunks.clear()
            raise ValueError("Source SHA256 changed during OCR; extracted evidence discarded")
        if had_ocr:
            warnings.insert(0, REVIEW_WARNING)
        report["status"] = "partial" if requested is not None else "partial" if chunks and (had_ocr or warnings) else "parsed" if chunks else "ocr_needed" if unresolved else "partial"
        if not chunks and not warnings:
            warnings.append("PDF contains no text evidence")
    except _PageSelectionError:
        raise
    except Exception as exc:
        report["status"] = "partial" if chunks else "failed"
        warnings.append(f"{type(exc).__name__}: {exc}")
    report["error"] = "; ".join(warnings) or None
    return report
