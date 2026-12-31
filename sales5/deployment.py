"""Build and verify a frozen read-only server distribution; never open originals."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import zipfile

from .catalog import Catalog
from .store import Store


def sha256(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _publication(cards):
    audit = _json(cards / "publication-audit.json")
    if (audit.get("published") is not True or audit.get("rejected")
            or audit.get("catalog_sha256") != sha256(cards / "products.json")):
        raise ValueError("publication audit does not match the published catalog")
    return audit


def _runtime_files(root):
    files = list((root / "sales5").glob("*.py"))
    files += [root / "config" / "products.json"]
    files += [root / "deploy" / name for name in (
        "Dockerfile", "Dockerfile.dockerignore", "compose.yaml", ".env.example",
        "requirements.txt", "nginx.conf.example") if (root / "deploy" / name).is_file()]
    files += [root / name for name in ("docs/deployment.md", "scripts/package_deployment.py")
              if (root / name).is_file()]
    for path in files:
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"runtime file missing or symlink: {path.name}")
    return files


def _coverage(root):
    store = Store(root / "data" / "sales5.sqlite", read_only=True)
    audit = _publication(root / "data" / "product-cards")
    with store.connection() as db:
        if [row[0] for row in db.execute("PRAGMA integrity_check")] != ["ok"]:
            raise ValueError("snapshot SQLite integrity check failed")
    catalog = Catalog(store, root / "config" / "products.json",
                      generated_path=root / "data" / "product-cards" / "products.json")
    counts = catalog.coverage()
    records = _json(root / "data" / "product-cards" / "products.json")
    if (len(records) != audit.get("published_records")
            or counts["verified_product_records"] != len(records)):
        raise ValueError("publication records do not match the snapshot evidence")
    summary = store.coverage()
    return {key: summary[key] for key in ("files", "document_candidates", "statuses", "indexed_chunks", "last_extracted_at")} | counts


def _files(root):
    # .env and Python bytecode are operator/runtime files, never distribution content.
    return {p.relative_to(root).as_posix(): p for p in root.rglob("*")
            if p.is_file() and p.name != "manifest.json" and p.relative_to(root).as_posix() != ".env"
            and "__pycache__" not in p.relative_to(root).parts}


def verify_bundle(path):
    """Check the unpacked allowlisted files and the catalog/index relationship."""
    root = Path(path).resolve()
    manifest = _json(root / "manifest.json")
    if manifest.get("schema_version") != 1 or not isinstance(manifest.get("files"), dict):
        raise ValueError("unsupported bundle manifest")
    files = _files(root)
    if set(files) != set(manifest["files"]):
        raise ValueError("missing or unlisted distribution file")
    for name, path in files.items():
        if path.is_symlink() or root not in path.resolve().parents:
            raise ValueError("unsafe bundle path")
        expected = manifest["files"][name]
        if path.stat().st_size != expected["bytes"] or sha256(path) != expected["sha256"]:
            raise ValueError(f"bundle hash mismatch: {name}")
    coverage = _coverage(root)
    if coverage != manifest["coverage"]:
        raise ValueError("snapshot coverage does not match manifest")
    return {"ok": True, "coverage": coverage, "files_checked": len(files)}


def build_bundle(root, db_path, output):
    """Produce a NEW versioned directory, ZIP and SHA256 sidecar.

    An existing writer is rejected. A reserved SQLite lock excludes writers
    during backup; an observer detects commits later in the build. Interrupted
    historical runs preceding a completed run are not treated as active.
    """
    root, db_path, output = Path(root).resolve(), Path(db_path).resolve(), Path(output).resolve()
    archive = output.with_name(output.name + ".zip")
    checksum = archive.with_name(archive.name + ".sha256")
    if any(p.exists() for p in (output, archive, checksum)):
        raise FileExistsError("Use a new versioned output name; previous bundles are never overwritten")
    output.parent.mkdir(parents=True, exist_ok=True)
    cards = db_path.parent / "product-cards"
    audit = _publication(cards)
    source_files = _runtime_files(root) + [cards / "products.json", cards / "publication-audit.json"]
    optional = cards / "待补证说明.md"
    if optional.is_file():
        source_files.append(optional)
    fingerprints = {p: sha256(p) for p in source_files}
    observer = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=0)
    version = observer.execute("PRAGMA data_version").fetchone()[0]
    stage = Path(tempfile.mkdtemp(prefix=".sales5-build-", dir=output.parent))
    temporary_zip = stage.with_name(stage.name + ".zip")
    try:
        # The writer handle only reserves a lock. No source-index changes are committed.
        lock = sqlite3.connect(db_path.as_uri() + "?mode=rw", uri=True, timeout=0)
        try:
            try:
                lock.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                raise ValueError("database is busy; stop updates before packaging") from exc
            latest = lock.execute("SELECT finished_at FROM runs WHERE kind='ingest' ORDER BY id DESC LIMIT 1").fetchone()
            if latest and latest[0] is None:
                raise ValueError("latest ingestion is unfinished; finish it before packaging")
            for path in source_files:
                if path.parent == cards:
                    target = stage / "data" / "product-cards" / path.name
                else:
                    target = stage / path.relative_to(root)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
            snapshot = stage / "data" / "sales5.sqlite"
            snapshot.parent.mkdir(parents=True, exist_ok=True)
            destination = sqlite3.connect(snapshot)
            try:
                observer.backup(destination)
                destination.execute("PRAGMA journal_mode=DELETE")
            finally:
                destination.close()
        finally:
            lock.rollback()
            lock.close()
        coverage = _coverage(stage)
        if coverage["verified_product_records"] != audit["published_records"]:
            raise ValueError("publication coverage changed")
        file_map = {name: {"bytes": path.stat().st_size, "sha256": sha256(path)}
                    for name, path in sorted(_files(stage).items())}
        manifest = {"schema_version": 1, "created_at": datetime.now(timezone.utc).isoformat(),
                    "coverage": coverage, "catalog_sha256": audit["catalog_sha256"],
                    "data_scope": "Full indexed text and source metadata, including customer/quotation evidence. No original files.",
                    "files": file_map}
        (stage / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        with zipfile.ZipFile(temporary_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as zipped:
            for path in sorted(stage.rglob("*")):
                if path.is_file():
                    zipped.write(path, output.name + "/" + path.relative_to(stage).as_posix())
        if (observer.execute("PRAGMA data_version").fetchone()[0] != version
                or any(sha256(p) != digest for p, digest in fingerprints.items())):
            raise ValueError("source index or publication changed during packaging; retry after updates finish")
        digest = sha256(temporary_zip)
        # Directory and archive are only made visible after all checks succeed.
        os.rename(stage, output)
        os.rename(temporary_zip, archive)
        checksum.write_text(f"{digest}  {archive.name}\n", encoding="ascii")
        return {"ok": True, "directory": str(output), "archive": str(archive),
                "archive_bytes": archive.stat().st_size, "sha256": digest, "coverage": coverage}
    finally:
        observer.close()
        if temporary_zip.exists():
            temporary_zip.unlink()
        if stage.exists():
            # stage is a freshly allocated directory under the explicitly named output parent.
            if stage.parent != output.parent or not stage.name.startswith(".sales5-build-"):
                raise ValueError("unsafe staging cleanup")
            shutil.rmtree(stage)
