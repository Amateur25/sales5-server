"""Resumable source scanning and extraction; only the coordinator writes SQLite."""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys
import threading
import uuid

from .extractors import extract_document
from .store import now

DOCUMENTS = {".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".xlsm",
             ".csv", ".tsv", ".txt", ".md", ".html", ".htm", ".rtf", ".srt", ".vtt"}
SKIP_DIRS = {".SynologyWorkingDirectory", ".git", "@eaDir", "#recycle"}
CACHE_VERSION = "native-v2"
ENHANCED_CACHE_VERSION = "remediation-v1"
_cache_locks = {}
_cache_registry_lock = threading.Lock()


def source_id(relative_path):
    return hashlib.sha256(str(relative_path).replace("\\", "/").casefold().encode("utf-8")).hexdigest()[:24]


def document_type(relative):
    value = relative.lower()
    for name, words in (
        ("quotation", ("报价", "价格", "price", "quotation", "quote")),
        ("customer", ("客户", "合同", "订单")),
        ("application", ("应用", "案例", "application", "case study")),
        ("datasheet", ("datasheet", "data sheet", "specification", "技术指标", "技术参数", "规格", "参数")),
        ("manual", ("manual", "手册", "使用说明", "user guide")),
        ("software", ("sdk", "software", "软件", "安装")),
        ("paper", ("论文", "文献", "paper")),
    ):
        if any(word in value for word in words):
            return name
    return "unclassified"


def scan(store, root):
    root = Path(root).resolve()
    if not root.is_dir():
        raise ValueError(f"Source directory does not exist: {root}")
    present, changed, category_counts, records = [], 0, Counter(), []
    # Incomplete enumeration must fail before deactivation, preserving existing evidence.
    def fail(error):
        raise error
    for folder, dirs, files in os.walk(root, onerror=fail):
        dirs[:] = [name for name in dirs if name not in SKIP_DIRS]
        for name in files:
            if name.lower() in {"desktop.ini", "thumbs.db"}:
                continue
            path = Path(folder) / name
            relative = path.relative_to(root).as_posix()
            parts, stat = Path(relative).parts, path.stat()
            category = parts[0] if len(parts) > 1 else "根目录"
            brand = parts[1] if len(parts) > 2 else category
            if brand.lower() in {"datasheet", "datasheets", "资料", "报价单", "应用", "软件", "客户", "手册", "文献"}:
                brand = category
            record = dict(id=source_id(relative), relative_path=relative, source_path=str(path),
                          category=category, brand=brand, document_type=document_type(relative),
                          extension=path.suffix.lower(), bytes=stat.st_size, mtime_ns=stat.st_mtime_ns,
                          candidate=int(path.suffix.lower() in DOCUMENTS))
            records.append(record)
            present.append(record["id"])
            category_counts[category] += 1
    with store.batch():
        changed = sum(store.register(record) for record in records)
        removed = store.deactivate_missing(present)
        with store.connection() as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES('source_root',?)", (str(root),))
            db.execute("INSERT OR REPLACE INTO settings VALUES('last_scan',?)", (now(),))
    return {"ok": True, "files": len(present), "changed": changed, "removed": removed,
            "categories": dict(category_counts)}


def _extract_one(source, cache_dir, reuse_cache, *, ocr=False, convert_legacy=False):
    path = Path(source["source_path"])
    sha = None
    try:
        try:
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            sha = digest.hexdigest()
        except OSError as exc:
            if os.name != "nt" or exc.errno != 22:
                raise
            from .source_io import native_hash
            sha = native_hash(path)
        suffix = path.suffix.lower()
        enhanced = (ocr and suffix == ".pdf") or (convert_legacy and suffix in {".doc", ".ppt"})
        version = ENHANCED_CACHE_VERSION if enhanced else CACHE_VERSION
        mode = "-ocr" if ocr and suffix == ".pdf" else "-converted" if enhanced else ""
        cache_digest = sha
        if ocr and suffix == ".pdf":
            from .ocr import ocr_cache_identity
            cache_digest = hashlib.sha256(f"{sha}:{ocr_cache_identity()}".encode("utf-8")).hexdigest()
        cache_file = cache_dir / f"{version}{mode}-{cache_digest}{suffix}.json"
        # Duplicate source paths may contain identical bytes. Share expensive work,
        # while retaining every registered path in the coordinator's SQLite writes.
        with _cache_registry_lock:
            lock = _cache_locks.setdefault(str(cache_file.resolve()), threading.Lock())
        with lock:
            if reuse_cache and cache_file.exists():
                try:
                    result = json.loads(cache_file.read_text(encoding="utf-8"))
                    retry_pages = any(page.get("status") in {"failed", "unresolved"} for page in result.get("ocr", {}).get("pages", []))
                    complete = result.get("status") not in {"failed", "unsupported", "ocr_needed"} and not retry_pages
                    derived = result.get("derived_path")
                    if derived and (not Path(derived).is_file() or hashlib.sha256(Path(derived).read_bytes()).hexdigest() != result.get("derived_sha256")):
                        complete = False
                    if isinstance(result.get("chunks"), list) and result.get("status") and (complete or not enhanced):
                        return result, sha, True
                except (ValueError, OSError, AttributeError):
                    pass
            if ocr and suffix == ".pdf":
                from .ocr import extract_pdf_ocr
                result = extract_pdf_ocr(path, cache_dir.parent, source_sha256=sha)
            elif convert_legacy and suffix in {".doc", ".ppt"}:
                from .legacy import convert_legacy
                converted = convert_legacy(path, cache_dir.parent / "converted", source_sha256=sha)
                result = extract_document(converted)
                result["derived_path"] = str(converted)
                result["derived_sha256"] = hashlib.sha256(Path(converted).read_bytes()).hexdigest()
                result["parser"] = "libreoffice+" + result["parser"]
                for chunk in result["chunks"]:
                    chunk["locator"] = "converted document, " + chunk["locator"]
                result["error"] = "; ".join(filter(None, [result.get("error"), "Legacy Office conversion: locators refer to derived document; verify original layout and specifications"]))
                if result["status"] == "parsed":
                    result["status"] = "partial"
            else:
                result = extract_document(path)
            temporary = cache_file.with_suffix(f".{uuid.uuid4().hex}.tmp")
            try:
                temporary.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
                temporary.replace(cache_file)
            except OSError as exc:
                # Cache persistence is optional; it must not discard extracted evidence.
                result["cache_warning"] = str(exc)
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
        return result, sha, False
    except Exception as exc:
        parser = "ocr-error" if ocr and path.suffix.lower() == ".pdf" else "libreoffice+error" if convert_legacy and path.suffix.lower() in {".doc", ".ppt"} else "ingest"
        return {"status": "failed", "chunks": [], "error": f"{type(exc).__name__}: {exc}", "parser": parser}, sha, False


def priority(source):
    order = {"datasheet": 0, "manual": 1, "application": 2, "unclassified": 3,
             "quotation": 4, "customer": 5, "paper": 6, "software": 7}
    return order.get(source["document_type"], 8), source["bytes"], source["relative_path"]


def ingest(store, cache_dir=None, workers=4, retry=False, categories=None, limit=None, progress=None, retry_failed=False,
           ocr=False, convert_legacy=False, statuses=None, source_ids=None):
    cache_dir = Path(cache_dir or store.path.parent / "cache")
    cache_dir.mkdir(parents=True, exist_ok=True)
    if statuses is None:
        if ocr or convert_legacy:
            statuses = (["ocr_needed"] if ocr else []) + (["unsupported"] if convert_legacy else [])
            statuses += ["failed", "partial"] if retry else ["failed"] if retry_failed else []
        else:
            statuses = ["pending"] + (["failed", "unsupported", "ocr_needed", "partial"] if retry else ["failed"] if retry_failed else [])
    allowed = {"pending", "failed", "unsupported", "ocr_needed", "partial", "parsed"}
    if not set(statuses).issubset(allowed):
        raise ValueError("Invalid ingestion status selection")
    rows = [row for row in store.sources(statuses) if row["candidate"] and
            (source_ids is None or row["id"] in source_ids) and
            (not categories or row["category"] in categories) and
            ((ocr and row["extension"] == ".pdf") or (convert_legacy and row["extension"] in {".doc", ".ppt"}) if ocr or convert_legacy else
             not ("ocr" in (row["parser"] or "").lower() or "tesseract" in (row["parser"] or "").lower() or (row["parser"] or "").startswith("libreoffice+")))]
    # Start the longest OCR jobs while other workers still have distinct work.
    # Byte size is the available scheduling proxy; native extraction keeps its
    # document-type/small-file priority.
    rows.sort(key=(lambda row: (0, -row["bytes"], priority(row)) if row["extension"] == ".pdf"
                   else (1, 0, priority(row))) if ocr else priority)
    # A duplicate waiting on the same expensive cache lock must not occupy a
    # worker while other, distinct content is still queued.
    seen_hashes, unique_rows, duplicate_rows = set(), [], []
    for row in rows:
        key = (row["sha256"], row["extension"])
        if row["sha256"] and key in seen_hashes:
            duplicate_rows.append(row)
        else:
            unique_rows.append(row)
            if row["sha256"]:
                seen_hashes.add(key)
    rows = unique_rows + duplicate_rows
    if limit is not None:
        rows = rows[:max(0, int(limit))]
    report = {"ok": True, "queued": len(rows), "processed": 0, "cache_hits": 0, "statuses": {}, "started_at": now()}
    counts = Counter()
    with store.connection() as db:
        run_id = db.execute("INSERT INTO runs(started_at,kind) VALUES(?,?)", (now(), "ingest")).lastrowid
    workers = max(1, min(int(workers), 8))
    iterator = iter(rows)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {}
        def submit():
            row = next(iterator, None)
            if row:
                reuse = row["status"] == "pending" or not (retry or retry_failed)
                options = dict(ocr=ocr, convert_legacy=convert_legacy) if ocr or convert_legacy else {}
                futures[pool.submit(_extract_one, row, cache_dir, reuse, **options)] = row
                return True
            return False
        for _ in range(workers * 2):
            submit()
        while futures:
            ready, _ = wait(futures, return_when=FIRST_COMPLETED, timeout=10)
            if not ready and progress:
                progress({**report, "statuses": dict(counts), "waiting_on": [row["relative_path"] for row in futures.values()][:workers]})
            for future in ready:
                row = futures.pop(future)
                result, sha, cached = future.result()
                # Do not index a file under metadata captured before an in-place change.
                try:
                    current = Path(row["source_path"]).stat()
                    if current.st_size != row["bytes"] or current.st_mtime_ns != row["mtime_ns"]:
                        result = {"status": "failed", "chunks": [], "error": "Source changed during extraction; rescan and retry", "parser": "ingest"}
                except OSError as exc:
                    result = {"status": "failed", "chunks": [], "error": str(exc), "parser": "ingest"}
                if not result.get("chunks") and sha and sha == row["sha256"]:
                    with store.connection() as db:
                        previous = [dict(item) for item in db.execute("SELECT locator,text FROM chunks WHERE source_id=? ORDER BY ordinal", (row["id"],))]
                    if previous:
                        result["chunks"] = previous
                        result["status"] = "partial"
                        result["error"] = "; ".join(filter(None, [result.get("error"), row["error"], "Enhancement failed; retained previously indexed evidence for the same original SHA256"]))
                store.replace_evidence(row["id"], result, sha)
                report["processed"] += 1
                report["cache_hits"] += int(cached)
                counts[result["status"]] += 1
                if progress and (report["processed"] % 10 == 0 or report["processed"] == len(rows)):
                    progress({**report, "statuses": dict(counts), "last_file": row["relative_path"]})
                submit()
    report.update(statuses=dict(counts), finished_at=now())
    with store.connection() as db:
        db.execute("UPDATE runs SET finished_at=?,summary=? WHERE id=?", (now(), json.dumps(report, ensure_ascii=False), run_id))
    return report
