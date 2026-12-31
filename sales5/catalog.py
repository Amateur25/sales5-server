"""Verified product cards plus explicitly labeled directory-derived candidates."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path

from .ingest import source_id
from .store import tokens, query_tokens, required_models, concept_matches
from .product_cards import CardValidator, resolve_citations


CATALOG_PATH = Path(__file__).resolve().parent.parent / "config" / "products.json"


class Catalog:
    def __init__(self, store, catalog_path=CATALOG_PATH, generated_path=None):
        self.store = store
        self.path = Path(catalog_path)
        self.generated_path = Path(generated_path) if generated_path else (store.path.parent / "product-cards" / "products.json" if self.path == CATALOG_PATH else None)
        self._verified_cache = None

    def _revision(self):
        files = []
        for path in (self.path, self.generated_path):
            stat = path.stat() if path and path.is_file() else None
            files.append((str(path), stat.st_mtime_ns if stat else None, stat.st_size if stat else None))
        # Query registered revisions on every call. A WAL connection may remain
        # open during ingestion, so filesystem timestamps alone are insufficient.
        with self.store.connection() as db:
            sources = tuple(tuple(row) for row in db.execute("""SELECT id,sha256,status,updated_at,extracted_at,
                source_path,category,brand,document_type FROM sources WHERE active=1 ORDER BY id"""))
        return tuple(files), sources

    def verified(self):
        revision = self._revision()
        if self._verified_cache is not None and self._verified_cache[0] == revision:
            return deepcopy(self._verified_cache[1])
        records = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else []
        generated = []
        if self.generated_path and self.generated_path.is_file():
            generated = json.loads(self.generated_path.read_text(encoding="utf-8"))
        # Stable seed IDs remain usable; generated publication excludes duplicate
        # identities and is validated independently before its atomic replacement.
        seed_ids = {record["id"] for record in records}
        published_ids = {record["id"] for record in generated}
        records = [(record, False) for record in records if record["id"] not in published_ids] + [(record, record["id"] not in seed_ids) for record in generated]
        validator = CardValidator(self.store, trusted_publication=True)
        active = validator.sources
        result = []
        seen = set()
        for record, strict in records:
            citations = record.get("evidence", [])
            if record.get("id") in seen or validator.validate(record, strict=strict):
                continue
            seen.add(record["id"])
            record = resolve_citations(deepcopy(record), active)
            record.setdefault("record_kind", "model" if len(record.get("models", [])) == 1 else "family")
            registered = [active[source_id(item["relative_path"])] for item in citations]
            record["provenance"] = "public_product_summary" if all(item["document_type"] == "public_card" for item in registered) else "page_verified_product_record"
            record["source_categories"] = list(dict.fromkeys(item["category"] for item in registered))
            record["source_document_types"] = list(dict.fromkeys(item["document_type"] for item in registered))
            record["source_brands"] = list(dict.fromkeys(item["brand"] for item in registered))
            result.append(record)
        self._verified_cache = revision, result
        return deepcopy(result)

    def coverage(self):
        records = self.verified()
        return {"verified_product_records": len(records),
                "model_product_records": sum(r["record_kind"] == "model" for r in records),
                "family_product_records": sum(r["record_kind"] == "family" for r in records)}

    def candidates(self):
        with self.store.connection() as db:
            groups = [dict(row) for row in db.execute("""SELECT category,brand,count(*) files,
                sum(candidate) document_candidates,sum(status IN ('parsed','partial')) searchable_files
                FROM sources WHERE active=1 GROUP BY category,brand""")]
        for group in groups:
            group["id"] = "group-" + hashlib.sha256((group["category"] + "/" + group["brand"]).encode()).hexdigest()[:16]
            group["name"] = group["brand"]
            group["provenance"] = "directory_candidate"
            group["note"] = "资料分组来自文件路径；品牌正式名称、独立型号及应用须读取资料核验。"
        return groups

    def product(self, product_id):
        for record in self.verified():
            if record["id"] == product_id:
                return {"ok": True, "product": record}
        for record in self.candidates():
            if record["id"] == product_id:
                documents = [row for row in self.store.sources() if row["category"] == record["category"] and row["brand"] == record["brand"]]
                documents.sort(key=lambda row: (row["document_type"] != "datasheet", not row["candidate"], row["relative_path"]))
                record["documents"] = [{key: row[key] for key in ("id", "relative_path", "source_path", "status", "document_type", "extension")} for row in documents[:25]]
                record["more_documents"] = max(0, len(documents) - 25)
                record["evidence"] = self.store.search(record["brand"], category=record["category"], brand=record["brand"], limit=5)
                return {"ok": True, "product": record}
        return {"ok": False, "error": "Unknown product ID. Search first; do not infer specifications.", "product_id": product_id}

    @staticmethod
    def _score(record, query, applications=False):
        text = " ".join(str(record.get(key, "")) for key in ("name", "brand", "models", "aliases", "category", "summary_zh"))
        if applications:
            text += " " + json.dumps(record.get("applications", []), ensure_ascii=False)
        if not concept_matches(query, text):
            return 0
        hay = set(tokens(text))
        if any(model not in hay for model in required_models(query)):
            return 0
        terms = query_tokens(query)
        return sum((3 if len(term) > 1 else 0.1) for term in terms if term in hay)

    def search(self, query, category=None, brand=None, document_type=None, limit=8, offset=0, applications=False):
        limit = max(1, min(int(limit), 20))
        evidence = self.store.search(query, category=category, brand=brand, document_type=document_type, limit=limit, offset=offset)
        records = []
        for record in self.verified():
            if category and category not in record["source_categories"]:
                continue
            if document_type and document_type not in record["source_document_types"]:
                continue
            if brand and brand.casefold() not in {value.casefold() for value in [record["brand"], *record["source_brands"]]}:
                continue
            score = self._score(record, query, applications)
            if score > 0:
                records.append((score, record))
        records.sort(key=lambda item: item[0], reverse=True)
        products = [{key: value for key, value in record.items() if key not in {"specifications", "evidence"}} for _, record in records[offset:offset + limit]]
        candidate_results = []
        if not applications:
            candidates = self.candidates()
            matching = {(row["category"], row["brand"]) for row in evidence}
            candidate_results = [record for record in candidates if (record["category"], record["brand"]) in matching][:limit]
        return {"ok": True, "query": query, "products": products, "directory_candidates": candidate_results, "evidence": evidence,
                "offset": offset, "next_offset": offset + limit if len(evidence) == limit or offset + limit < len(records) else None,
                "note": "原文证据覆盖已解析资料；结构化产品卡仅覆盖逐项核验的记录。目录候选不等于已确认产品型号。"}

    def compare(self, product_ids, fields=None):
        if not 2 <= len(product_ids) <= 5:
            return {"ok": False, "error": "Compare 2 to 5 registered product IDs."}
        records = []
        for pid in product_ids:
            found = self.product(pid)
            if not found["ok"]:
                return found
            records.append(found["product"])
        names = fields[:15] if fields else list(dict.fromkeys(spec["name"] for record in records for spec in record.get("specifications", [])))[:15]
        rows = []
        for name in names:
            cells = []
            for record in records:
                matches = [spec for spec in record.get("specifications", []) if spec["name"] == name]
                cells.append({"product_id": record["id"], "values": matches, "status": "documented" if matches else "unknown"})
            rows.append({"field": name, "products": cells})
        return {"ok": True, "products": [{"id": record["id"], "name": record["name"], "limitations": record.get("limitations", record.get("note"))} for record in records],
                "comparison": rows, "note": "参数的单位、配置和测量条件须同时比较；缺失项为未知。旧资料不代表当前在售规格或报价。"}
