#!/usr/bin/env python3
"""Write a review CSV for DSpace rows sharing a normalised shelfmark.

The report is read-only: it neither changes the DSpace input nor touches ERIC.
It deliberately excludes DSpace's transient internal UUID and retains the
stable handle, collection, and source URI needed to decide each group.
"""

import argparse
import csv
from collections import Counter
from pathlib import Path

import bootstrap

from dspace_helpers import dspace_handle_from_uri, shelfmark_key
from project_paths import DATA_DIR


DEFAULT_SOURCE = DATA_DIR / "input" / "dspaceupdate.csv"
DEFAULT_OUTPUT = DATA_DIR / "output" / "dspace_duplicate_shelfmarks.csv"


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", nargs="?", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    return parser.parse_args()


def main():
    args = parse_args()
    with args.source.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))

    counts = Counter(shelfmark_key(row.get("dc.identifier")) for row in rows)
    report_rows = []
    for row in rows:
        shelfmark = (row.get("dc.identifier") or "").strip()
        key = shelfmark_key(shelfmark)
        if not key or counts[key] < 2:
            continue
        report_rows.append(
            {
                "normalised_shelfmark": key,
                "duplicate_count": counts[key],
                "collection": row.get("collection", ""),
                "shelfmark": shelfmark,
                "dspace_handle": dspace_handle_from_uri(row.get("dc.identifier.uri")) or "",
                "dspace_uri": row.get("dc.identifier.uri", ""),
            }
        )

    report_rows.sort(
        key=lambda row: (
            row["normalised_shelfmark"],
            row["collection"],
            row["dspace_handle"],
        )
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "normalised_shelfmark",
        "duplicate_count",
        "collection",
        "shelfmark",
        "dspace_handle",
        "dspace_uri",
    ]
    with args.output.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(report_rows)

    print(
        f"Wrote {len(report_rows)} row(s), covering "
        f"{len({row['normalised_shelfmark'] for row in report_rows})} duplicate shelfmarks, "
        f"to {args.output}."
    )


if __name__ == "__main__":
    main()
