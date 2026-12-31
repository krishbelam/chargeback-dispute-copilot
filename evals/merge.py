"""Combine evaluation runs done in parts, such as a held-out split spread over several days.

    python -m evals.merge part1.json part2.json --output held-out.json

Each case keeps its latest finished result, so a later re-run of a case that hit a rate limit
replaces the error. The parts must come from the same model and split.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from evals.run import build_report, print_report


def merge(parts: list[dict[str, Any]]) -> dict[str, Any]:
    models = {p["model"] for p in parts}
    splits = {p["split"] for p in parts}
    if len(models) > 1 or len(splits) > 1:
        raise ValueError(f"parts differ: models {sorted(models)}, splits {sorted(splits)}")
    rows: dict[str, dict[str, Any]] = {}
    for part in parts:
        for row in part["rows"]:
            if "error" not in row or row["id"] not in rows:
                rows[row["id"]] = row
    merged = sorted(rows.values(), key=lambda r: r["id"])
    first = parts[0]
    judged = any("faithfulness" in r["scores"] for r in merged)
    is_model = not first["model"].startswith("checklist")
    report = build_report(
        merged, first["model"], first["embeddings"], first["split"], is_model, judged
    )
    return {**report, "parts": len(parts), "rows": merged}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("parts", nargs="+", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    combined = merge([json.loads(p.read_text()) for p in args.parts])
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(combined, indent=2))
    print_report({k: v for k, v in combined.items() if k != "rows"}, combined["rows"])
    return 1 if combined["failed_thresholds"] else 0


if __name__ == "__main__":
    sys.exit(main())
