#!/usr/bin/env python3
"""Separate new LUNA upload mappings from rows already in the reconciled CSV.

Exact filename-and-LUNA matches are omitted from the runnable output. A row
which shares either value but not both is written to a review CSV rather than
being imported with an uncertain association.
"""

import csv
import re
from pathlib import Path

import bootstrap

from project_paths import DATA_DIR


BASELINE = DATA_DIR / "output" / "luna_urls_not_on_EDC_reconciled.csv"
SOURCE = DATA_DIR / "output" / "luna_urls_uploads_since_1_Dec.csv"
RUNNABLE = DATA_DIR / "output" / "luna_urls_uploads_since_1_Dec_new_only.csv"
REVIEW = DATA_DIR / "output" / "luna_urls_uploads_since_1_Dec_review.csv"
LUNA_PATTERN = re.compile(r"\b[A-Za-z0-9]+~\d+~\d+~\d+~\d+\b")


def luna_identifier(value):
    match = LUNA_PATTERN.search(value or "")
    return match.group(0) if match else ""


def read_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def main():
    baseline_rows = read_rows(BASELINE)
    source_rows = read_rows(SOURCE)

    baseline_by_file = {
        (row.get("repro_record_id") or "").strip(): row for row in baseline_rows
    }
    baseline_by_luna = {
        luna_identifier(row.get("URL")): row for row in baseline_rows
    }

    runnable_rows = []
    review_rows = []
    exact_matches = 0
    for source_row in source_rows:
        filename = (source_row.get("Repro ID Number#1") or "").strip()
        luna = luna_identifier(source_row.get("lnexp_PAGEURL"))
        file_match = baseline_by_file.get(filename)
        luna_match = baseline_by_luna.get(luna)

        if file_match and luna_match and file_match is luna_match:
            exact_matches += 1
            continue

        if file_match or luna_match:
            review_rows.append({
                "repro_record_id": filename,
                "since_1_dec_luna_id": luna,
                "reconciled_filename": (file_match or luna_match).get("repro_record_id", ""),
                "reconciled_luna_id": luna_identifier((file_match or luna_match).get("URL")),
                "since_1_dec_url": source_row.get("lnexp_PAGEURL", ""),
                "reconciled_url": (file_match or luna_match).get("URL", ""),
                "issue": "same filename with different LUNA ID" if file_match else "same LUNA ID with different filename",
            })
            continue

        runnable_rows.append(source_row)

    with RUNNABLE.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["Collection Name", "Repro ID Number#1", "lnexp_PAGEURL"],
            lineterminator="\n",
        )
        writer.writeheader()
        writer.writerows(runnable_rows)

    review_fields = [
        "repro_record_id", "since_1_dec_luna_id", "reconciled_filename",
        "reconciled_luna_id", "since_1_dec_url", "reconciled_url", "issue",
    ]
    with REVIEW.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=review_fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(review_rows)

    print(
        f"Source rows={len(source_rows)} exact_matches={exact_matches} "
        f"review={len(review_rows)} runnable={len(runnable_rows)}"
    )


if __name__ == "__main__":
    main()
