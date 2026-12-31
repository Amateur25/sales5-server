"""Explicit, source-verifying publication of curated product cards."""
from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unicodedata

from .product_cards import CardValidator, compact


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                         prefix=path.name + ".", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary and temporary.exists():
            temporary.unlink()


def identity(record):
    def spelling(value):
        # These glyphs do not distinguish orderable variants. Keep +, suffixes,
        # numerals and ordinary punctuation intact, and retain source spellings.
        value = str(value).translate(str.maketrans({"®": "", "™": "", "\u00ad": "", "‑": "-", "‐": "-"}))
        return compact(unicodedata.normalize("NFKC", value)).casefold()
    return (spelling(record.get("brand", "")),
            record.get("record_kind", "model" if len(record.get("models", [])) == 1 else "family"),
            tuple(sorted(spelling(m) for m in record.get("models", []))))


def union(left, right):
    seen, result = set(), []
    for item in [*left, *right]:
        key = json.dumps(item, ensure_ascii=False, sort_keys=True)
        if key not in seen:
            seen.add(key)
            result.append(deepcopy(item))
    return result


def merge(target, incoming):
    # Keep source-specific values and conditions together. Publication never
    # resolves differing specifications by selecting the most favorable value.
    for key in ("evidence", "identity_evidence", "applications", "specifications", "aliases"):
        target[key] = union(target.get(key, []), incoming.get(key, []))
    target["aliases"] = union(target.get("aliases", []),
                               [m for m in incoming.get("models", []) if m not in target.get("models", [])])
    for field, evidence in incoming.get("field_evidence", {}).items():
        fields = target.setdefault("field_evidence", {})
        fields[field] = union(fields.get(field, []), evidence)
    variant = {key: incoming[key] for key in ("id", "brand", "name", "summary_zh", "source_scope", "limitations")
               if key in incoming}
    target["source_variants"] = union(target.get("source_variants", []), [variant])
    target["alternate_ids"] = union(target.get("alternate_ids", []),
                                     [incoming["id"]] if incoming["id"] != target["id"] else [])


def publish(store, candidates, seeds, output, *, allow_quarantine=False):
    """Validate every claim, retain stable seed IDs, then atomically replace.

    A failed default publication leaves the previous catalog untouched. An
    explicit partial checkpoint may publish valid cards with a rejection audit.
    """
    validator = CardValidator(store, verify_originals=True)
    seed_ids = {r["id"] for r in seeds}
    report = {"started_at": datetime.now(timezone.utc).isoformat(), "published": False,
              "candidate_records": len(candidates), "seed_records": len(seeds),
              "rejected": [], "duplicates": [], "original_sources": []}
    by_identity, by_id = {}, {}
    for original, strict in [(r, False) for r in seeds] + [(r, True) for r in candidates]:
        record = deepcopy(original)
        issues = validator.validate(record, strict=strict, attest=True)
        key = identity(record)
        if record.get("id") in by_id and by_id[record["id"]] != key:
            issues.append("id_identity_collision")
        if issues:
            report["rejected"].append({"id": record.get("id"), "issues": issues,
                                       "models": record.get("models"), "brand": record.get("brand")})
            continue
        record.setdefault("record_kind", key[1])
        if key in by_identity:
            target = by_identity[key]
            report["duplicates"].append({"kept_id": target["id"], "incoming_id": record["id"],
                                         "brand": record["brand"], "models": record.get("models", [])})
            merge(target, record)
        else:
            by_identity[key] = record
        by_id[record["id"]] = key
    records = list(by_identity.values())
    # Merging must not invalidate any nested evidence or a strict model card.
    runtime = CardValidator(store, trusted_publication=True)
    for record in records:
        issues = runtime.validate(record, strict=record["id"] not in seed_ids)
        if issues:
            report["rejected"].append({"id": record["id"], "issues": ["merged_" + issue for issue in issues]})
    for source in validator.sources.values():
        if source["source_path"] in validator._hashes:
            report["original_sources"].append({"source_id": source["id"], "relative_path": source["relative_path"],
                "source_sha256": validator._hashes[source["source_path"]],
                "registered_sha256": source["sha256"]})
    report.update(validated_records=len(records), model_product_records=sum(r["record_kind"] == "model" for r in records),
                  family_product_records=sum(r["record_kind"] == "family" for r in records),
                  by_category=dict(Counter(r.get("category", "unknown") for r in records)),
                  by_brand=dict(Counter(r.get("brand", "unknown") for r in records)),
                  output=str(output))
    if not report["rejected"] or allow_quarantine:
        bad_ids = {entry["id"] for entry in report["rejected"] if any(i.startswith("merged_") for i in entry["issues"])}
        records = [r for r in records if r["id"] not in bad_ids]
        atomic_json(output, records)
        report["published"] = True
        report["published_records"] = len(records)
        report["catalog_sha256"] = hashlib.sha256(Path(output).read_bytes()).hexdigest()
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    return report
