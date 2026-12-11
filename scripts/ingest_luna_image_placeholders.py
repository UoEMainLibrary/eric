#!/usr/bin/env python3
"""Create or enrich ERIC Image placeholders from reconciled legacy LUNA URLs.

The source CSV supplies a filename and a legacy LUNA detail URL.  The script
is idempotent: it matches either identifier, adds missing identifiers and a
media ARK to an existing Image, or creates an Image placeholder when neither
exists.  It never contacts LUNA.
"""

import argparse
import csv
import uuid
from collections import Counter
from pathlib import Path

import bootstrap
from sqlalchemy.orm import joinedload

from app import Identifier, IdentifierType, LUNA_IDENTIFIER_RE, Object, ObjectType, app, db, mint_ark
from legacy_luna_filenames import canonical_legacy_luna_filename
from project_paths import DATA_DIR


DEFAULT_SOURCE = DATA_DIR / "output" / "luna_urls_not_on_EDC_reconciled.csv"
# The first pair is the reconciled CSV's schema. The second is the headings
# used by the post-1-December LUNA export.
SOURCE_COLUMN_PAIRS = (
    ("repro_record_id", "URL"),
    ("Repro ID Number#1", "lnexp_PAGEURL"),
)


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", nargs="?", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--apply", action="store_true", help="Commit changes (default: dry run).")
    parser.add_argument("--report-limit", type=int, default=25)
    return parser.parse_args()


def luna_identifier(value):
    match = LUNA_IDENTIFIER_RE.search(value or "")
    return match.group(0) if match else ""


def source_columns(fieldnames):
    available = set(fieldnames or [])
    for filename_column, url_column in SOURCE_COLUMN_PAIRS:
        if {filename_column, url_column}.issubset(available):
            return filename_column, url_column
    accepted = " or ".join(
        "+".join(pair) for pair in SOURCE_COLUMN_PAIRS
    )
    raise SystemExit(f"Source must contain either: {accepted}")


def identifier_for(obj, shortcode):
    return next((item for item in obj.identifiers if item.type.shortcode == shortcode), None)


def ensure_identifier(obj, identifier_type, value, counters):
    existing = Identifier.query.filter_by(type_id=identifier_type.id, value=value).first()
    if existing:
        if existing.object_id != obj.id:
            raise RuntimeError(
                f"{identifier_type.shortcode} {value!r} belongs to object_id={existing.object_id}"
            )
        return False
    db.session.add(Identifier(object_id=obj.id, type_id=identifier_type.id, value=value))
    counters["created_identifiers"] += 1
    return True


def main():
    args = parse_args()
    with args.source.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        filename_column, url_column = source_columns(reader.fieldnames)
        rows = list(reader)
    if not rows:
        raise SystemExit(f"{args.source} contains no data rows.")

    parsed_rows = []
    for number, row in enumerate(rows, start=2):
        filename = canonical_legacy_luna_filename(row.get(filename_column))
        luna = luna_identifier(row.get(url_column, ""))
        if not filename or not luna:
            raise SystemExit(f"Invalid filename or LUNA URL at {args.source}:{number}")
        parsed_rows.append((number, filename, luna))
    if len({filename for _, filename, _ in parsed_rows}) != len(parsed_rows):
        raise SystemExit("Source has repeated filenames; reconcile it before importing.")
    # A legacy LUNA record can legitimately have more than one source filename
    # (for example an alternate ingest filename).  They should enrich one ERIC
    # Image rather than create competing Images, so do not reject repeated
    # LUNA IDs here. Conflicting pre-existing objects are still rejected below.

    with app.app_context():
        types = {item.shortcode: item for item in IdentifierType.query.all()}
        needed = ("file", "luna", "ark")
        if any(shortcode not in types for shortcode in needed):
            raise SystemExit(f"Missing identifier type(s): {', '.join(x for x in needed if x not in types)}")
        image_type = ObjectType.query.filter_by(name="Image").first()
        if image_type is None:
            raise SystemExit("Missing ObjectType 'Image'.")

        values_by_type = {
            "file": {filename for _, filename, _ in parsed_rows},
            "luna": {luna for _, _, luna in parsed_rows},
        }
        index = {}
        for shortcode, values in values_by_type.items():
            for value in values:
                ident = (
                    Identifier.query.options(
                        joinedload(Identifier.type),
                        joinedload(Identifier.object).joinedload(Object.identifiers).joinedload(Identifier.type),
                    )
                    .filter_by(type_id=types[shortcode].id, value=value)
                    .first()
                )
                if ident:
                    index[(shortcode, value)] = ident.object

        counters = Counter()
        reported = 0
        for line_number, filename, luna in parsed_rows:
            savepoint = db.session.begin_nested()
            try:
                file_obj, luna_obj = index.get(("file", filename)), index.get(("luna", luna))
                if file_obj and luna_obj and file_obj.id != luna_obj.id:
                    raise RuntimeError(
                        f"file belongs to object_id={file_obj.id}; LUNA ID belongs to object_id={luna_obj.id}"
                    )
                obj = file_obj or luna_obj
                if obj:
                    if obj.type_id != image_type.id:
                        raise RuntimeError(f"matched object_id={obj.id} is not an Image")
                    counters["matched_existing"] += 1
                else:
                    obj = Object(uuid=uuid.uuid4(), type_id=image_type.id, primary_id=luna)
                    db.session.add(obj)
                    db.session.flush()
                    counters["created_images"] += 1
                ensure_identifier(obj, types["file"], filename, counters)
                ensure_identifier(obj, types["luna"], luna, counters)
                if not identifier_for(obj, "ark"):
                    ensure_identifier(obj, types["ark"], mint_ark("media"), counters)
                    counters["minted_arks"] += 1
                savepoint.commit()
                # Make records created or enriched earlier in this input
                # immediately available to later rows. This is needed where
                # multiple filenames share one legacy LUNA identifier.
                index[("file", filename)] = obj
                index[("luna", luna)] = obj
            except Exception as exc:
                savepoint.rollback()
                counters["errors"] += 1
                if reported < args.report_limit:
                    print(f"Skipping {args.source}:{line_number}: {exc}")
                    reported += 1

        if args.apply:
            db.session.commit()
        else:
            db.session.rollback()

    print(
        f"{'Applied' if args.apply else 'Dry run'}: rows={len(parsed_rows)} "
        f"matched_existing={counters['matched_existing']} created_images={counters['created_images']} "
        f"created_identifiers={counters['created_identifiers']} minted_arks={counters['minted_arks']} "
        f"errors={counters['errors']}"
    )


if __name__ == "__main__":
    main()
