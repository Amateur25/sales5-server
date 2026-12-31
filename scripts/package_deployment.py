"""Build a server bundle, or verify its frozen contents. Uses standard library only."""
import argparse
from datetime import datetime
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sales5.deployment import build_bundle, verify_bundle


def main():
    parser = argparse.ArgumentParser(description="Package/verify the read-only Sales Five MCP server")
    parser.add_argument("--db", type=Path, default=ROOT / "data" / "sales5.sqlite")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--verify", type=Path, metavar="UNPACKED_DIRECTORY")
    args = parser.parse_args()
    if args.verify:
        result = verify_bundle(args.verify)
    else:
        output = args.output or ROOT / "data" / "deployment" / ("sales5-server-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
        result = build_bundle(ROOT, args.db, output)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
