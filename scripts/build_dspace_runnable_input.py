#!/usr/bin/env python3
"""Create a BOM-free DSpace input after review of duplicate shelfmarks.

Rows with a blank ``status`` in the duplicate-shelfmark review are retained.
Every nonblank-status review row is excluded by its exact collection and URI.
The URI is deliberately used instead of the review shelfmark because Excel may
alter significant zeroes in shelfmark text while saving the review file.
"""

import argparse
import csv
from pathlib import Path

import bootstrap

from project_paths import DATA_DIR


DEFAULT_SOURCE = DATA_DIR / "input" / "dspaceupdate.csv"
DEFAULT_REVIEW = DATA_DIR / "output" / "dspace_duplicate_shelfmarks.csv"
DEFAULT_OUTPUT = DATA_DIR / "output" / "dspaceupdate_runnable.csv"


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--review", type=Path, default=DEFAULT_REVIEW)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    return parser.parse_args()


def source_key(row):
    return (
        (row.get("collection") or "").strip(),
        (row.get("dc.identifier.uri") or "").strip(),
    )


def review_key(row):
    return (
        (row.get("collection") or "").strip(),
        (row.get("dspace_uri") or "").strip(),
    )


def main():
    args = parse_args()
    with args.source.open(encoding="utf-8-sig", newline="") as handle:
        source_reader = csv.DictReader(handle)
        source_fields = source_reader.fieldnames
        source_rows = list(source_reader)
    with args.review.open(encoding="utf-8-sig", newline="") as handle:
        review_rows = list(csv.DictReader(handle))

    excluded = {
        review_key(row)
        for row in review_rows
        if (row.get("status") or "").strip()
    }
    output_rows = [row for row in source_rows if source_key(row) not in excluded]
    missing = excluded - {source_key(row) for row in source_rows}
    if missing:
        raise SystemExit(f"{len(missing)} reviewed exclusion(s) did not match a source row.")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=source_fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(output_rows)

    print(
        f"Wrote {len(output_rows)} runnable row(s) to {args.output}; "
        f"excluded {len(source_rows) - len(output_rows)} reviewed row(s)."
    )


if __name__ == "__main__":
    main()
