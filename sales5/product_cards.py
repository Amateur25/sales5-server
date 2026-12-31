"""Validate product claims against registered evidence and immutable sources.

Source files are opened only by an explicit publishing audit. MCP lookup uses
the index and source-bound publication receipts, never hydrates documents.
"""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re

from .ingest import source_id


def compact(value):
    return re.sub(r"\s+", "", str(value))


def citations(value):
    if isinstance(value, list):
        for item in value:
            yield from citations(item)
    elif isinstance(value, dict):
        if "relative_path" in value and "quote" in value:
            yield value
        else:
            for key, item in value.items():
                if key != "original_quote_verification":
                    yield from citations(item)


def locator(item):
    return item.get("locator") or (f"page {item['page']}" if type(item.get("page")) is int else None)


def evidence_list(value):
    return (isinstance(value, list) and bool(value) and all(
        isinstance(item, dict) and isinstance(item.get("relative_path"), str)
        and bool(item["relative_path"]) and isinstance(item.get("quote"), str)
        and bool(compact(item["quote"])) and isinstance(locator(item), str)
        and bool(locator(item)) and isinstance(item.get("source_sha256"), str)
        and bool(item["source_sha256"]) for item in value))


def quote_identity(item):
    fields = {key: item.get(key) for key in ("relative_path", "source_sha256", "quote", "extraction_method", "visual_review", "page")}
    fields["locator"] = locator(item)
    return hashlib.sha256(json.dumps(fields, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def resolve_citations(value, sources):
    if isinstance(value, list):
        return [resolve_citations(item, sources) for item in value]
    if not isinstance(value, dict):
        return value
    result = {key: resolve_citations(item, sources) for key, item in value.items()}
    if "relative_path" in value and "quote" in value:
        sid = source_id(value["relative_path"])
        source = sources.get(sid)
        result.update(source_id=sid, locator=locator(value),
                      source_path=source["source_path"] if source else None,
                      registration_status=source["status"] if source else "not_registered")
    return result


class CardValidator:
    def __init__(self, store, *, verify_originals=False, trusted_publication=False):
        self.store = store
        self.verify_originals = verify_originals
        self.trusted_publication = trusted_publication
        with store.connection() as db:
            self.sources = {row["id"]: dict(row) for row in db.execute("SELECT * FROM sources WHERE active=1")}
        self._chunks, self._source_chunks, self._hashes, self._pages = {}, {}, {}, {}
        self._documents = {}

    def _source_hash(self, source):
        key = source["source_path"]
        if key not in self._hashes:
            try:
                with Path(key).open("rb") as stream:
                    self._hashes[key] = hashlib.file_digest(stream, "sha256").hexdigest()
            except OSError as exc:
                if exc.errno != 22:
                    raise
                from .source_io import native_hash
                self._hashes[key] = native_hash(Path(key))
        return self._hashes[key]

    def _indexed(self, sid, where):
        key = sid, where
        if key not in self._chunks:
            if sid not in self._source_chunks:
                with self.store.connection() as db:
                    self._source_chunks[sid] = [dict(row) for row in db.execute("SELECT locator,text FROM chunks WHERE source_id=? ORDER BY ordinal", (sid,))]
            pieces = [r["text"] for r in self._source_chunks[sid] if r["locator"] == where or r["locator"].startswith(where + ", ")]
            self._chunks[key] = "".join(pieces)
        return self._chunks[key]

    def _original_pdf(self, source, item):
        page = item.get("page")
        if page is None:
            match = re.match(r"page ([1-9][0-9]*)(?:,|$)", locator(item) or "")
            page = int(match[1]) if match else None
        if not page or source["extension"] != ".pdf":
            return None
        method = str(item.get("extraction_method", ""))
        ordered = "sort=False" not in method and "sort=false" not in method
        key = source["source_path"], page, ordered
        if key not in self._pages:
            import pymupdf
            with pymupdf.open(source["source_path"]) as document:
                self._pages[key] = document[page - 1].get_text("text", sort=ordered)
        return self._pages[key]

    @staticmethod
    def _visual_review(item, source):
        review = item.get("visual_review")
        match = re.match(r"page ([1-9][0-9]*)(?:,|$)", locator(item) or "")
        return (isinstance(review, dict) and review.get("reviewed") is not False
                and bool(review.get("reviewer")) and bool(review.get("conclusion"))
                and review.get("source_sha256") == source["sha256"]
                and match is not None and review.get("page") == int(match[1])
                and isinstance(review.get("image"), str) and Path(review["image"]).is_file())

    def _original_document(self, source, where):
        from .extractors import extract_document
        key = source["source_path"]
        if key not in self._documents:
            if source["extension"] in {".doc", ".ppt"}:
                from .legacy import convert_legacy
                converted = convert_legacy(Path(key), self.store.path.parent / "converted",
                                           source_sha256=source["sha256"])
                result = extract_document(converted)
                result["chunks"] = [dict(chunk, locator="converted document, " + chunk["locator"])
                                    for chunk in result["chunks"]]
            else:
                result = extract_document(Path(key))
            if result["status"] in {"failed", "unsupported"}:
                raise ValueError(result.get("error") or "Original document extraction failed")
            self._documents[key] = result["chunks"]
        return "".join(c["text"] for c in self._documents[key]
                       if c["locator"] == where or c["locator"].startswith(where + ", "))

    def check_citation(self, item, *, attest=False):
        if not evidence_list([item]):
            return "malformed_citation"
        sid = source_id(item["relative_path"])
        source = self.sources.get(sid)
        label = f"{item['relative_path']} [{locator(item)}]"
        if not source or not item.get("source_sha256") or source["sha256"] != item["source_sha256"]:
            return f"source_hash_or_registration: {label}"
        if not locator(item) or not isinstance(item.get("quote"), str) or not compact(item["quote"]):
            return f"missing_quote_or_locator: {label}"
        page_match = re.match(r"page ([1-9][0-9]*)(?:,|$)", locator(item))
        if source["extension"] == ".pdf" and not page_match:
            return f"original_page_required: {label}"
        if "page" in item and (type(item["page"]) is not int or item["page"] < 1
                               or (page_match and int(page_match[1]) != item["page"])):
            return f"page_locator_disagreement: {label}"
        try:
            if self.verify_originals and self._source_hash(source) != item["source_sha256"]:
                return f"original_hash_changed: {label}"
            receipt = item.get("original_quote_verification", {})
            receipt_matches = (isinstance(receipt, dict) and receipt.get("source_sha256") == source["sha256"]
                               and receipt.get("quote_identity_sha256") == quote_identity(item))
            if self.trusted_publication and not self.verify_originals and receipt_matches:
                return None
            quote = compact(item["quote"])
            indexed = self._indexed(sid, locator(item))
            found = quote in compact(indexed)
            verification_method = "source_hash_and_registered_text"
            if self.verify_originals:
                original = self._original_pdf(source, item)
                if original is not None:
                    original_found = quote in compact(original)
                    if not original_found and not item.get("extraction_method"):
                        alternate = dict(item, extraction_method="pymupdf.get_text(text, sort=False)")
                        original_found = quote in compact(self._original_pdf(source, alternate) or "")
                        if original_found and attest:
                            item["extraction_method"] = alternate["extraction_method"]
                    reviewed = self._visual_review(item, source)
                    if not original_found and not (found and reviewed and "OCR (" in locator(item)):
                        return f"original_quote_not_found: {label}"
                    verification_method = "original_pdf_text" if original_found else "source_hash_and_visually_reviewed_ocr"
                    found = original_found or found
                elif source["extension"] == ".pdf":
                    return f"original_page_required: {label}"
                elif source["extension"] != ".pdf":
                    if quote not in compact(self._original_document(source, locator(item))):
                        return f"original_quote_not_found: {label}"
                    found = True
                    verification_method = "original_document_text"
            if not found and not (self.trusted_publication and receipt_matches):
                return f"quote_not_found: {label}"
            if attest and self.verify_originals:
                item["original_quote_verification"] = {
                    "source_sha256": source["sha256"], "quote_identity_sha256": quote_identity(item),
                    "method": verification_method,
                }
        except (OSError, ValueError, IndexError, RuntimeError) as exc:
            return f"source_read_error: {label}: {type(exc).__name__}: {exc}"
        return None

    def validate(self, record, *, strict=False, attest=False):
        issues = []
        if not isinstance(record, dict) or not record.get("id") or not evidence_list(record.get("evidence")):
            return ["missing_record_identity_or_evidence"]
        if strict:
            for field in ("brand", "name", "summary_zh", "models", "identity_evidence"):
                if not record.get(field):
                    issues.append("missing_" + field)
            if record.get("verification_state") != "source_verified":
                issues.append("not_source_verified")
            if record.get("record_kind") not in {"model", "family"}:
                issues.append("record_kind_required")
            if record.get("record_kind") == "model" and len(record.get("models", [])) != 1:
                issues.append("one_model_per_card_required")
            fields = record.get("field_evidence", {})
            for name in ("brand", "name", "models", "summary_zh"):
                if not evidence_list(fields.get(name)):
                    issues.append("field_evidence_missing_" + name)
            identity = compact(" ".join(c["quote"] for c in citations(record.get("identity_evidence", [])))).casefold()
            for model in record.get("models", []):
                if compact(model).casefold() not in identity:
                    issues.append("identity_model_not_in_quote: " + model)
            for application in record.get("applications", []):
                if not isinstance(application, dict) or not evidence_list(application.get("evidence")):
                    issues.append("application_evidence_missing")
            for spec in record.get("specifications", []):
                if not isinstance(spec, dict) or not evidence_list(spec.get("evidence")):
                    issues.append("specification_evidence_missing")
        unique = {}
        for item in citations(record):
            unique.setdefault(quote_identity(item), []).append(item)
        for copies in unique.values():
            issue = self.check_citation(copies[0], attest=attest)
            if issue:
                issues.append(issue)
            elif attest and copies[0].get("original_quote_verification"):
                for item in copies[1:]:
                    if copies[0].get("extraction_method"):
                        item["extraction_method"] = copies[0]["extraction_method"]
                    item["original_quote_verification"] = deepcopy(copies[0]["original_quote_verification"])
        return list(dict.fromkeys(issues))
