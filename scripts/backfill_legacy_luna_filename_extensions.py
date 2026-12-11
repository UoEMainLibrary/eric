#!/usr/bin/env python3
"""Canonicalise legacy bare LUNA filenames and merge accidental placeholders.

Extensionless LUNA reproduction IDs ending in ``c`` are TIFFs in EDC; those
ending in ``d`` are JPEGs. The script updates bare Image ``file`` identifiers
to that canonical filename. If it already belongs to another Image, the bare
placeholder is merged into the canonical Image and its LUNA IDs are retained.
Dry-run is the default; pass ``--apply`` to commit.
"""

import argparse
from collections import Counter

import bootstrap
from sqlalchemy.orm import joinedload

from app import CompoundObjectItem, Identifier, IdentifierType, Object, ObjectType, app, db
from legacy_luna_filenames import canonical_legacy_luna_filename


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Commit changes (default: dry run).")
    parser.add_argument("--report-limit", type=int, default=25)
    return parser.parse_args()


def identifiers_for_images(file_type, image_type):
    return (
        Identifier.query
        .join(Identifier.object)
        .options(
            joinedload(Identifier.type),
            joinedload(Identifier.object).joinedload(Object.identifiers).joinedload(Identifier.type),
        )
        .filter(Identifier.type_id == file_type.id, Object.type_id == image_type.id)
        .filter(~Identifier.value.like("%.%"))
        .all()
    )


def move_compound_items(source, target, counters):
    target_parent_ids = {
        item.compound_object_id
        for item in CompoundObjectItem.query.filter_by(object_id=target.id).all()
    }
    for item in CompoundObjectItem.query.filter_by(object_id=source.id).all():
        if item.compound_object_id in target_parent_ids:
            db.session.delete(item)
            counters["deleted_duplicate_memberships"] += 1
        else:
            item.object = target
            counters["moved_memberships"] += 1


def merge_placeholder_into_canonical(source, target, bare_identifier, ark_legacy_type, counters):
    """Keep useful aliases from a bare placeholder while deleting the duplicate."""
    move_compound_items(source, target, counters)
    target_keys = {(ident.type_id, ident.value) for ident in target.identifiers}
    target_has_ark = any(ident.type.shortcode == "ark" for ident in target.identifiers)

    for ident in list(source.identifiers):
        if ident.id == bare_identifier.id:
            db.session.delete(ident)
            counters["deleted_bare_identifiers"] += 1
        elif (ident.type_id, ident.value) in target_keys:
            db.session.delete(ident)
            counters["deleted_duplicate_identifiers"] += 1
        elif ident.type.shortcode == "ark" and target_has_ark:
            # The placeholder ARK may already have been copied into a note or
            # test, so retain it as a resolver alias without making it the
            # canonical ARK displayed for the live Image.
            ident.type_id = ark_legacy_type.id
            target_keys.add((ident.type_id, ident.value))
            ident.object = target
            counters["retained_ark_aliases"] += 1
        else:
            ident.object = target
            target_keys.add((ident.type_id, ident.value))
            counters[f"moved_{ident.type.shortcode}_identifiers"] += 1

    db.session.flush()
    db.session.delete(source)
    counters["merged_placeholders"] += 1


def main():
    args = parse_args()
    with app.app_context():
        types = {row.shortcode: row for row in IdentifierType.query.all()}
        file_type, ark_legacy_type = types.get("file"), types.get("ark_legacy")
        image_type = ObjectType.query.filter_by(name="Image").first()
        if not file_type or not ark_legacy_type or not image_type:
            raise SystemExit("Missing 'file'/'ark_legacy' identifier type or Image object type.")

        bare_identifiers = identifiers_for_images(file_type, image_type)
        desired_by_identifier_id = {
            ident.id: canonical_legacy_luna_filename(ident.value)
            for ident in bare_identifiers
        }
        desired_values = {value for value in desired_by_identifier_id.values() if value}
        canonical_identifiers = (
            Identifier.query.options(
                joinedload(Identifier.type),
                joinedload(Identifier.object).joinedload(Object.identifiers).joinedload(Identifier.type),
            )
            .filter(Identifier.type_id == file_type.id, Identifier.value.in_(desired_values))
            .all()
        )
        canonical_by_value = {ident.value: ident for ident in canonical_identifiers}

        counters = Counter()
        reported = 0
        for bare_identifier in bare_identifiers:
            desired = desired_by_identifier_id[bare_identifier.id]
            if desired == bare_identifier.value:
                counters["unrecognised_bare_filenames"] += 1
                continue

            savepoint = db.session.begin_nested()
            try:
                canonical_identifier = canonical_by_value.get(desired)
                if canonical_identifier is None:
                    bare_identifier.value = desired
                    canonical_by_value[desired] = bare_identifier
                    counters["renamed_identifiers"] += 1
                elif canonical_identifier.object_id == bare_identifier.object_id:
                    db.session.delete(bare_identifier)
                    counters["deleted_duplicate_identifiers"] += 1
                else:
                    merge_placeholder_into_canonical(
                        bare_identifier.object,
                        canonical_identifier.object,
                        bare_identifier,
                        ark_legacy_type,
                        counters,
                    )
                savepoint.commit()
            except Exception as exc:
                savepoint.rollback()
                counters["errors"] += 1
                if reported < args.report_limit:
                    print(f"Skipping file identifier id={bare_identifier.id}: {exc}")
                    reported += 1

        if args.apply:
            db.session.commit()
        else:
            db.session.rollback()

    print(
        f"{'Applied' if args.apply else 'Dry run'}: candidates={len(bare_identifiers)} "
        f"renamed_identifiers={counters['renamed_identifiers']} "
        f"merged_placeholders={counters['merged_placeholders']} "
        f"retained_ark_aliases={counters['retained_ark_aliases']} "
        f"unrecognised_bare_filenames={counters['unrecognised_bare_filenames']} "
        f"errors={counters['errors']}"
    )


if __name__ == "__main__":
    main()
