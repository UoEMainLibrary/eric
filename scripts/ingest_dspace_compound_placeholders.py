#!/usr/bin/env python3
"""Create or enrich museum CompoundObjects from a reviewed DSpace export.

The DSpace handle is the stable identity.  An existing matching handle is
always reused; otherwise a uniquely matching exact shelfmark is reused.  If
neither exists, a museum CompoundObject placeholder with an ``m-`` ARK is
created.  The script is dry-run by default.
"""

import argparse
import csv
import uuid
from collections import Counter, defaultdict
from pathlib import Path

import bootstrap
from sqlalchemy.orm import joinedload

from app import CompoundObject, Identifier, IdentifierType, Object, ObjectType, app, db, mint_ark
from dspace_helpers import dspace_handle_from_uri
from project_paths import DATA_DIR
from scripts.sync_archipelago_collections import normalise_shelfmark


DEFAULT_SOURCE = DATA_DIR / "output" / "dspaceupdate_runnable.csv"
REQUIRED_COLUMNS = {"dc.identifier", "dc.identifier.uri"}


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", nargs="?", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--apply", action="store_true", help="Commit changes (default: dry run).")
    parser.add_argument("--report-limit", type=int, default=25)
    return parser.parse_args()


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
        rows = list(csv.DictReader(handle))
    if not rows or not REQUIRED_COLUMNS.issubset(rows[0]):
        raise SystemExit(f"{args.source} must contain: {', '.join(sorted(REQUIRED_COLUMNS))}")

    parsed_rows = []
    for number, row in enumerate(rows, start=2):
        shelfmark = (row.get("dc.identifier") or "").strip()
        handle = dspace_handle_from_uri(row.get("dc.identifier.uri"))
        if not shelfmark or not handle:
            raise SystemExit(f"Invalid shelfmark or DSpace handle at {args.source}:{number}")
        parsed_rows.append((number, shelfmark, normalise_shelfmark(shelfmark), handle))
    if len({handle for _, _, _, handle in parsed_rows}) != len(parsed_rows):
        raise SystemExit("Source has repeated DSpace handles; reconcile it before importing.")

    with app.app_context():
        types = {item.shortcode: item for item in IdentifierType.query.all()}
        needed = ("dspace_handle", "ark")
        if any(shortcode not in types for shortcode in needed):
            raise SystemExit(
                "Missing identifier type(s): " + ", ".join(x for x in needed if x not in types)
            )
        compound_type = ObjectType.query.filter_by(name="Compound Object").first()
        if compound_type is None:
            raise SystemExit("Missing ObjectType 'Compound Object'.")

        handle_index = {}
        for _, _, _, handle_value in parsed_rows:
            ident = (
                Identifier.query.options(
                    joinedload(Identifier.type),
                    joinedload(Identifier.object).joinedload(Object.identifiers).joinedload(Identifier.type),
                    joinedload(Identifier.object).joinedload(Object.compound_object),
                )
                .filter_by(type_id=types["dspace_handle"].id, value=handle_value)
                .first()
            )
            if ident:
                handle_index[handle_value] = ident.object

        shelfmark_index = defaultdict(list)
        for compound in CompoundObject.query.options(
            joinedload(CompoundObject.object).joinedload(Object.identifiers).joinedload(Identifier.type)
        ).filter(CompoundObject.shelfmark_normalised.isnot(None)).all():
            shelfmark_index[compound.shelfmark_normalised].append(compound)

        counters = Counter()
        reported = 0
        for line_number, shelfmark, normalised, handle_value in parsed_rows:
            savepoint = db.session.begin_nested()
            try:
                obj = handle_index.get(handle_value)
                compound = obj.compound_object if obj else None
                if obj:
                    if obj.type_id != compound_type.id or compound is None:
                        raise RuntimeError(f"DSpace handle matches non-compound object_id={obj.id}")
                    counters["matched_handle"] += 1
                else:
                    candidates = shelfmark_index.get(normalised, [])
                    if len(candidates) > 1:
                        raise RuntimeError(
                            f"shelfmark {shelfmark!r} matches {len(candidates)} existing compound objects"
                        )
                    if candidates:
                        compound = candidates[0]
                        obj = compound.object
                        counters["matched_shelfmark"] += 1
                    else:
                        obj = Object(uuid=uuid.uuid4(), type_id=compound_type.id)
                        db.session.add(obj)
                        db.session.flush()
                        compound = CompoundObject(
                            object_id=obj.id,
                            domain="museums",
                            shelfmark=shelfmark,
                            shelfmark_normalised=normalised,
                        )
                        db.session.add(compound)
                        db.session.flush()
                        shelfmark_index[normalised].append(compound)
                        counters["created_compounds"] += 1

                ensure_identifier(obj, types["dspace_handle"], handle_value, counters)
                if not identifier_for(obj, "ark"):
                    ark = mint_ark("museums")
                    ensure_identifier(obj, types["ark"], ark, counters)
                    obj.primary_id = ark
                    counters["minted_arks"] += 1
                savepoint.commit()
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
        f"matched_handle={counters['matched_handle']} matched_shelfmark={counters['matched_shelfmark']} "
        f"created_compounds={counters['created_compounds']} created_identifiers={counters['created_identifiers']} "
        f"minted_arks={counters['minted_arks']} errors={counters['errors']}"
    )


if __name__ == "__main__":
    main()
