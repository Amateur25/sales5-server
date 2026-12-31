import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent


def main():
    parser = argparse.ArgumentParser(description="销售五组产品知识 MCP")
    parser.add_argument("command", choices=["scan", "ingest", "coverage", "search", "serve"])
    parser.add_argument("--db", type=Path, default=ROOT / "data" / "sales5.sqlite")
    parser.add_argument("--source", type=Path, default=Path.home() / "SynologyDrive")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--retry", action="store_true")
    parser.add_argument("--retry-failed", action="store_true")
    parser.add_argument("--ocr", action="store_true", help="Locally OCR PDFs; default queue is ocr_needed")
    parser.add_argument("--convert-legacy", action="store_true", help="Persist DOC/PPT conversion copies; default queue is unsupported")
    parser.add_argument("--status", action="append", choices=["pending", "failed", "unsupported", "ocr_needed", "partial", "parsed"], help="Explicit ingestion queue (repeatable)")
    parser.add_argument("--source-list", type=Path, help="JSON list of registered source IDs, or baseline records with id")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--category", action="append")
    parser.add_argument("--query", default="")
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio", help="MCP transport for serve (default: stdio)")
    parser.add_argument("--host", help="HTTP bind address (default: SALES5_HOST or 127.0.0.1)")
    parser.add_argument("--port", type=int, help="HTTP listen port (default: SALES5_PORT or 8000)")
    args = parser.parse_args()
    if args.command == "serve":
        from .server import run
        try:
            run(args.db, transport=args.transport, host=args.host, port=args.port)
        except ValueError as error:
            parser.error(str(error))
        return
    from .store import Store
    store = Store(args.db)
    if args.command == "scan":
        from .ingest import scan
        result = scan(store, args.source)
    elif args.command == "ingest":
        from .ingest import ingest
        def progress(value):
            print(json.dumps(value, ensure_ascii=False), file=sys.stderr, flush=True)
        selected = None
        if args.source_list:
            records = json.loads(args.source_list.read_text(encoding="utf-8-sig"))
            selected = {item["id"] if isinstance(item, dict) else str(item) for item in records}
        result = ingest(store, workers=args.workers, retry=args.retry, categories=args.category,
                        limit=args.limit, progress=progress, retry_failed=args.retry_failed,
                        ocr=args.ocr, convert_legacy=args.convert_legacy, statuses=args.status, source_ids=selected)
    elif args.command == "coverage":
        result = store.coverage()
    else:
        result = store.search(args.query, category=args.category[0] if args.category else None, limit=args.limit or 8)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
