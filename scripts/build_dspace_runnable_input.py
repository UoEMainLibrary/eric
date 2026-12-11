#!/usr/bin/env python3
"""Create a BOM-free DSpace input after review of duplicate shelfmarks.

Rows with a blank ``status`` in the duplicate-shelfmark review are retained.
Every nonblank-status review row is excluded by its exact collection and URI.
For retained reviewed rows, the edited review ``shelfmark`` replaces the source
``dc.identifier`` value.  The URI remains the stable matching key because
Excel may alter significant zeroes in shelfmark text while saving the review
file.
"""

import argparse
import csv
import unicodedata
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
        normalise_key(row.get("collection")),
        normalise_key(row.get("dc.identifier.uri")),
    )


def review_key(row):
    return (
        normalise_key(row.get("collection")),
        normalise_key(row.get("dspace_uri")),
    )


def normalise_key(value):
    """Make copied spreadsheet keys comparable without changing their output."""
    return unicodedata.normalize("NFKC", (value or "").strip())


def main():
    args = parse_args()
    with args.source.open(encoding="utf-8-sig", newline="") as handle:
        source_reader = csv.DictReader(handle)
        source_fields = source_reader.fieldnames
        source_rows = list(source_reader)
    with args.review.open(encoding="utf-8-sig", newline="") as handle:
        review_rows = list(csv.DictReader(handle))

    review_by_key = {}
    for row in review_rows:
        key = review_key(row)
        if not key[0] or not key[1]:
            raise SystemExit("Review CSV contains a row without collection or DSpace URI.")
        if key in review_by_key:
            raise SystemExit(f"Review CSV contains duplicate collection/URI key: {key!r}")
        review_by_key[key] = row

    excluded = {
        key for key, row in review_by_key.items() if (row.get("status") or "").strip()
    }
    output_rows = []
    skipped_blank_shelfmarks = 0
    for source_row in source_rows:
        key = source_key(source_row)
        if key in excluded:
            continue
        if not (source_row.get("dc.identifier") or "").strip():
            # A Handle alone is not enough to match or create the intended
            # shelfmark-based Compound Object. Keep this out of the runnable
            # file for later catalogue review.
            skipped_blank_shelfmarks += 1
            continue
        output_row = dict(source_row)
        review_row = review_by_key.get(key)
        if review_row:
            reviewed_shelfmark = (review_row.get("shelfmark") or "").strip()
            if not reviewed_shelfmark:
                raise SystemExit(f"Retained review row has no shelfmark: {key!r}")
            output_row["dc.identifier"] = reviewed_shelfmark
        output_rows.append(output_row)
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
        f"excluded {len(excluded)} reviewed row(s); "
        f"skipped {skipped_blank_shelfmarks} blank-shelfmark row(s)."
    )


if __name__ == "__main__":
    main()
