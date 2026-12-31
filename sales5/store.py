"""SQLite evidence storage and bilingual retrieval. Source files are never opened here."""
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3
import unicodedata


ALIASES = {
    "方阻": ["sheet resistance", "suragus", "eddycus"],
    "非接触": ["non contact", "contactless"],
    "单光子": ["single photon", "spad"],
    "时间标记": ["time tagger", "swabian", "qutools"],
    "微腔光梳": ["microcomb", "deeplight"],
    "光频梳": ["frequency comb", "menhir", "octave"],
    "太赫兹": ["terahertz", "terasense"],
    "寿命成像": ["flim", "lifetime imaging"],
    "波长计": ["wavelength meter", "bristol"],
    "锁相": ["lock in", "zurich", "hf2li", "mfli"],
    "亮度": ["luminance", "admesy"],
    "色度": ["colorimeter", "chromaticity"],
    "纳米压印": ["nanoimprint", "nilt"],
    "光刻": ["lithography", "microlight3d"],
    "探测器": ["detector"],
    "示波器": ["oscilloscope", "tiepie"],
    "超导": ["superconducting", "scontel"],
}

CONCEPTS = {
    "锁相相机": [("lock", "in", "camera"), ("lock", "in", "cameras"), ("helicam",), ("heliotis",), ("锁相", "相机")],
    "时间标记": [("时间", "标记"), ("time", "tagger"), ("time", "tagging"), ("swabian",), ("qutools",)],
    "方阻": [("方阻",), ("sheet", "resistance"), ("eddycus",)],
    "微腔光梳": [("微腔",), ("microcomb",), ("deeplight",)],
}


def concept_matches(query, text):
    hay = set(tokens(text))
    return all(any(all(term in hay for term in group) for group in groups)
               for concept, groups in CONCEPTS.items() if concept in query)


def now():
    return datetime.now(timezone.utc).isoformat()


def tokens(text):
    text = unicodedata.normalize("NFKC", text).lower()
    result = re.findall(r"[a-z0-9]+(?:[._-][a-z0-9]+)*", text)
    # Also index components so 671-Series, WS6D and their full tokens remain useful.
    result += re.findall(r"[a-z0-9]+", text)
    for run in re.findall(r"[\u3400-\u9fff]+", text):
        result.extend(run)
        result.extend(run[i:i + 2] for i in range(len(run) - 1))
    return list(dict.fromkeys(result))


def query_tokens(query):
    query = unicodedata.normalize("NFKC", str(query or ""))[:400]
    expansion = " ".join(value for key, values in ALIASES.items() if key in query for value in values)
    result = tokens(query + " " + expansion)
    stop = {"or", "near", "and", "not", "the", "for", "with", "which", "what", "产品", "应用", "哪些", "推荐", "什么", "如何", "查询", "帮我"}
    return [token for token in result if token not in stop and (len(token) > 1 or token.isascii())][:100]


def required_models(query):
    values = re.findall(r"(?<![a-z0-9])[a-z]*[-_]?\d+[a-z0-9._-]*", unicodedata.normalize("NFKC", str(query)).lower())
    return [v for v in values if (any(c.isalpha() for c in v) or (v.isdigit() and len(v) >= 3 and not 1900 <= int(v) <= 2099))]


def fts_query(query, terms, brand_anchors=()):
    quote = lambda value: '"' + value.replace('"', '""') + '"'
    result = "(" + " OR ".join(map(quote, terms)) + ")"
    models = required_models(query)
    for model in models:
        result += " AND " + quote(model)
    for anchor in brand_anchors:
        result += " AND " + quote(anchor)
    for concept, groups in CONCEPTS.items():
        if concept in query:
            expression = " OR ".join("(" + " AND ".join(map(quote, group)) + ")" for group in groups)
            result += " AND (" + expression + ")"
    return result


def excerpt(text, terms, size=1600):
    folded = unicodedata.normalize("NFKC", text).lower()
    useful = [term for term in terms if len(term) > 1]
    positions = [folded.find(term) for term in useful if term in folded]
    start = max(0, min(positions) - 160) if positions else 0
    return text[start:start + size]


class Store:
    def __init__(self, db_path, read_only=False):
        self.path = Path(db_path).resolve()
        self.read_only = read_only
        if read_only:
            if not self.path.is_file():
                raise FileNotFoundError("Run source scan and ingestion before starting MCP")
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS sources (
                    id TEXT PRIMARY KEY, relative_path TEXT UNIQUE NOT NULL,
                    source_path TEXT NOT NULL, category TEXT, brand TEXT,
                    document_type TEXT, extension TEXT, bytes INTEGER,
                    mtime_ns INTEGER, candidate INTEGER, status TEXT,
                    error TEXT, sha256 TEXT, parser TEXT, active INTEGER DEFAULT 1,
                    updated_at TEXT, extracted_at TEXT);
                CREATE INDEX IF NOT EXISTS source_hash ON sources(sha256);
                CREATE INDEX IF NOT EXISTS source_status ON sources(active,status);
                CREATE TABLE IF NOT EXISTS chunks (
                    id INTEGER PRIMARY KEY, source_id TEXT NOT NULL REFERENCES sources(id),
                    ordinal INTEGER, locator TEXT NOT NULL, text TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS chunk_source ON chunks(source_id,ordinal);
                CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts USING fts5(
                    tokens, source_id UNINDEXED, chunk_id UNINDEXED);
                CREATE TABLE IF NOT EXISTS fts_map(chunk_id INTEGER PRIMARY KEY,fts_rowid INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY, started_at TEXT, finished_at TEXT,
                    kind TEXT, summary TEXT);
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY,value TEXT);
            """)
            if not db.execute("SELECT 1 FROM settings WHERE key='fts_map_version'").fetchone():
                db.execute("INSERT OR REPLACE INTO fts_map SELECT CAST(chunk_id AS INTEGER),rowid FROM chunk_fts")
                db.execute("INSERT INTO settings VALUES('fts_map_version','1')")

    @contextmanager
    def connection(self):
        batch = getattr(self, "_batch_connection", None)
        if batch is not None:
            yield batch
            return
        db = sqlite3.connect(self.path.as_uri() + "?mode=ro", timeout=30, uri=True) if self.read_only else sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=NORMAL")
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @contextmanager
    def batch(self):
        """Single atomic transaction for a completed source enumeration."""
        with self.connection() as db:
            self._batch_connection = db
            try:
                yield
            finally:
                self._batch_connection = None

    def register(self, record):
        with self.connection() as db:
            previous = db.execute("SELECT * FROM sources WHERE id=?", (record["id"],)).fetchone()
            changed = not previous or not previous["active"] or any(
                previous[key] != record[key] for key in ("bytes", "mtime_ns", "source_path"))
            if not changed:
                return False
            if previous:
                self._delete_evidence(db, record["id"])
            keys = ["id", "relative_path", "source_path", "category", "brand", "document_type", "extension", "bytes", "mtime_ns", "candidate"]
            values = [record[key] for key in keys] + ["pending" if record["candidate"] else "attachment", now()]
            columns = keys + ["status", "updated_at"]
            assignments = ",".join(f"{key}=excluded.{key}" for key in columns if key != "id")
            db.execute(f"INSERT INTO sources ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)}) "
                       f"ON CONFLICT(id) DO UPDATE SET {assignments},active=1,error=NULL,sha256=NULL,parser=NULL,extracted_at=NULL", values)
            return True

    @staticmethod
    def _delete_evidence(db, source_id):
        # FTS UNINDEXED columns are not SQL indexes. Delete through indexed rowids.
        db.execute("DELETE FROM chunk_fts WHERE rowid IN (SELECT m.fts_rowid FROM fts_map m JOIN chunks c ON c.id=m.chunk_id WHERE c.source_id=?)", (source_id,))
        db.execute("DELETE FROM fts_map WHERE chunk_id IN (SELECT id FROM chunks WHERE source_id=?)", (source_id,))
        db.execute("DELETE FROM chunks WHERE source_id=?", (source_id,))

    def deactivate_missing(self, present_ids):
        present = set(present_ids)
        with self.connection() as db:
            removed = [row[0] for row in db.execute("SELECT id FROM sources WHERE active=1") if row[0] not in present]
            db.executemany("UPDATE sources SET active=0,updated_at=? WHERE id=?", [(now(), sid) for sid in removed])
            return len(removed)

    def replace_evidence(self, source_id, result, sha256=None):
        with self.connection() as db:
            source = db.execute("SELECT * FROM sources WHERE id=? AND active=1", (source_id,)).fetchone()
            if not source:
                raise ValueError("Source is not registered and active")
            self._delete_evidence(db, source_id)
            context = f"{source['relative_path']} {source['brand']} {source['category']}"
            for ordinal, chunk in enumerate(result.get("chunks", [])):
                if not chunk.get("text", "").strip():
                    continue
                cur = db.execute("INSERT INTO chunks(source_id,ordinal,locator,text) VALUES(?,?,?,?)",
                                 (source_id, ordinal, chunk["locator"], chunk["text"]))
                fts = db.execute("INSERT INTO chunk_fts(tokens,source_id,chunk_id) VALUES(?,?,?)",
                                 (" ".join(tokens(context + " " + chunk["text"])), source_id, cur.lastrowid))
                db.execute("INSERT INTO fts_map VALUES(?,?)", (cur.lastrowid, fts.lastrowid))
            db.execute("UPDATE sources SET status=?,error=?,sha256=?,parser=?,extracted_at=?,updated_at=? WHERE id=?",
                       (result["status"], result.get("error"), sha256, result.get("parser"), now(), now(), source_id))

    def sources(self, statuses=None):
        with self.connection() as db:
            query, args = "SELECT * FROM sources WHERE active=1", []
            if statuses:
                query += " AND status IN (" + ",".join("?" for _ in statuses) + ")"
                args.extend(statuses)
            return [dict(row) for row in db.execute(query + " ORDER BY relative_path", args)]

    def search(self, query, category=None, brand=None, document_type=None, limit=8, offset=0):
        terms = query_tokens(query)
        if not terms:
            return []
        limit, offset = max(1, min(int(limit), 30)), max(0, min(int(offset), 10000))
        anchors = []
        if required_models(query):
            # Anchor recognized brands, while natural-language words remain ranking terms.
            words = set(re.findall(r"(?<![a-z0-9])[a-z]{3,}(?![a-z0-9])", str(query).lower()))
            with self.connection() as db:
                for row in db.execute("SELECT DISTINCT brand FROM sources WHERE active=1"):
                    first = re.search(r"[a-z][a-z0-9]*", (row[0] or "").lower())
                    if first and first[0] in words:
                        anchors.append(first[0])
        match = fts_query(str(query), terms, set(anchors))
        where, args = ["chunk_fts MATCH ?", "s.active=1"], [match]
        for key, value in (("category", category), ("brand", brand), ("document_type", document_type)):
            if value:
                where.append(f"s.{key}=? COLLATE NOCASE")
                args.append(value)
        sql = """SELECT c.id chunk_id,c.source_id,c.locator,c.text,s.relative_path,s.source_path,
                    s.category,s.brand,s.document_type,s.status,s.extracted_at,
                    bm25(chunk_fts) score FROM chunk_fts
                 JOIN chunks c ON c.id=chunk_fts.chunk_id JOIN sources s ON s.id=c.source_id
                 WHERE """ + " AND ".join(where) + " ORDER BY score LIMIT ? OFFSET ?"
        args += [limit, offset]
        with self.connection() as db:
            rows = [dict(row) for row in db.execute(sql, args)]
        for row in rows:
            row["excerpt"] = excerpt(row.pop("text"), terms)
            row["citation"] = f"{row['source_path']} [{row['locator']}]"
        return rows

    def read_source(self, source_id, locator=None, offset=0, limit=5):
        limit, offset = max(1, min(int(limit), 15)), max(0, int(offset))
        with self.connection() as db:
            source = db.execute("SELECT * FROM sources WHERE id=? AND active=1", (source_id,)).fetchone()
            if not source:
                return {"ok": False, "error": "Unknown or inactive registered source", "source_id": source_id}
            sql, args = "SELECT locator,text,ordinal FROM chunks WHERE source_id=?", [source_id]
            if locator:
                sql += " AND (locator=? OR locator LIKE ? ESCAPE '\\' OR locator LIKE ? ESCAPE '\\')"
                escaped = locator.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                args.extend([locator, escaped + ", part %", escaped + ", OCR (%"])
            count = db.execute("SELECT count(*) FROM (" + sql + ")", args).fetchone()[0]
            rows = [dict(row) for row in db.execute(sql + " ORDER BY ordinal LIMIT ? OFFSET ?", args + [limit, offset])]
            return {"ok": True, "source": dict(source), "chunks": rows, "total_chunks": count,
                    "offset": offset, "next_offset": offset + limit if offset + limit < count else None}

    def coverage(self):
        with self.connection() as db:
            files = db.execute("SELECT count(*),coalesce(sum(candidate),0),coalesce(sum(bytes),0) FROM sources WHERE active=1").fetchone()
            statuses = {row[0]: row[1] for row in db.execute("SELECT status,count(*) FROM sources WHERE active=1 GROUP BY status")}
            categories = [dict(row) for row in db.execute("SELECT category,count(*) files,sum(candidate) document_candidates FROM sources WHERE active=1 GROUP BY category")]
            chunks = db.execute("SELECT count(*) FROM chunks JOIN sources ON sources.id=chunks.source_id WHERE active=1").fetchone()[0]
            updated = db.execute("SELECT max(extracted_at) FROM sources WHERE active=1").fetchone()[0]
            problems = [dict(row) for row in db.execute("SELECT id,relative_path,status,error FROM sources WHERE active=1 AND status IN ('failed','partial','ocr_needed','unsupported') ORDER BY updated_at DESC LIMIT 15")]
            root = db.execute("SELECT value FROM settings WHERE key='source_root'").fetchone()
        return {"ok": True, "source_root": root[0] if root else None, "files": files[0],
                "document_candidates": files[1], "logical_bytes": files[2], "statuses": statuses,
                "indexed_chunks": chunks, "categories": categories, "last_extracted_at": updated,
                "problem_samples": problems, "note": "parsed counts only extracted documents; partial/OCR/failed are separate. Applications and specifications must be grounded in cited evidence."}
