#!/usr/bin/env python3
"""Identify which duplicate LUNA URL is represented on a Vernon record.

The input CSV contains more than one LUNA record for some repro_record_id
values.  Vernon is the authority for the currently used audiovisual group, so
this script queries its ``av_group`` field and produces a review CSV.  It never
alters ERIC's database or the input CSV.
"""

import argparse
import csv
import json
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlencode
from urllib.error import HTTPError
from urllib.request import Request, urlopen


DEFAULT_INPUT = Path("data/input/luna_urls_not_on_EDC.csv")
DEFAULT_OUTPUT = Path("data/output/luna_urls_not_on_EDC_duplicate_vernon_review.csv")
DEFAULT_RECONCILED_OUTPUT = Path("data/output/luna_urls_not_on_EDC_reconciled.csv")
DEFAULT_REJECTED_OUTPUT = Path("data/output/luna_urls_not_on_EDC_rejected_duplicates.csv")
VERNON_API_URL = "https://vernonapi.is.ed.ac.uk/vcms-api/oecgi4.exe/datafiles/object/"
DEFAULT_ERIC_SEARCH_URL = "https://id.collections.ed.ac.uk/search"
LUNA_IDENTIFIER_RE = re.compile(r"\b[A-Za-z0-9]+~\d+~\d+~\d+~\d+\b")


def parse_args():
    parser = argparse.ArgumentParser(
        description="Compare duplicate LUNA URLs with Vernon av_group values."
    )
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--reconciled-output", type=Path, default=DEFAULT_RECONCILED_OUTPUT,
        help="Proposed one-row-per-filename import CSV (written only for a full run).",
    )
    parser.add_argument(
        "--rejected-output", type=Path, default=DEFAULT_REJECTED_OUTPUT,
        help="Audit CSV for duplicate source rows rejected during reconciliation.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Only query this many distinct Vernon repro roots (for a small test).",
    )
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument(
        "--check-eric",
        action="store_true",
        help=(
            "Enrich the review with exact existing ERIC file/LUNA matches and "
            "their Archipelago/Cantaloupe identifiers. Run this on the ERIC host."
        ),
    )
    parser.add_argument(
        "--check-eric-url",
        action="store_true",
        help=(
            "Check each duplicate filename against ERIC's public /search endpoint. "
            "This can be run from any machine and does not connect to the database."
        ),
    )
    parser.add_argument(
        "--eric-search-url",
        default=DEFAULT_ERIC_SEARCH_URL,
        help=f"Public ERIC search endpoint (default: {DEFAULT_ERIC_SEARCH_URL}).",
    )
    parser.add_argument(
        "--eric-workers",
        type=int,
        default=4,
        help="Concurrent public ERIC requests when using --check-eric-url (default: 4).",
    )
    parser.add_argument(
        "--vernon-workers",
        type=int,
        default=4,
        help="Concurrent Vernon requests (default: 4).",
    )
    return parser.parse_args()


def luna_identifier(value):
    match = LUNA_IDENTIFIER_RE.search(value or "")
    return match.group(0) if match else ""


def luna_identifiers(value):
    """Return distinct LUNA identifiers mentioned in one Vernon AV entry."""
    return sorted(set(LUNA_IDENTIFIER_RE.findall(value or "")))


def duplicate_repro_record_rows(rows):
    """Keep only rows whose repro_record_id occurs more than once."""
    counts = defaultdict(int)
    for row in rows:
        counts[(row.get("repro_record_id") or "").strip()] += 1
    return [
        row
        for row in rows
        if counts[(row.get("repro_record_id") or "").strip()] > 1
    ]


def vernon_query_for_repro_record(repro_record_id):
    """Match the spreadsheet's established Vernon lookup rule."""
    return (repro_record_id or "").strip()[:7]


def fetch_vernon_av_group(vernon_query):
    params = urlencode({"query": vernon_query, "fields": "av_group"})
    request = Request(
        f"{VERNON_API_URL}?{params}",
        headers={"User-Agent": "ERIC LUNA duplicate reconciliation"},
    )
    with urlopen(request, timeout=30) as response:
        payload = json.load(response)

    records = (payload.get("_embedded") or {}).get("records") or []
    av_values = []
    for record in records:
        for entry in record.get("av_group") or []:
            value = entry.get("av")
            if isinstance(value, str) and value.strip():
                av_values.append(value.strip())
    return records, av_values


def identifiers_for_object(obj, shortcode):
    """Return all values of one identifier type for a loaded ERIC object."""
    return sorted(
        ident.value
        for ident in obj.identifiers
        if ident.type.shortcode == shortcode and ident.value
    )


def load_eric_matches(input_rows):
    """Return exact ERIC identifier matches, keyed by input CSV row.

    A matching LUNA ID is particularly useful: it proves that the legacy
    record has already arrived in ERIC even where a filename has changed.
    """
    import bootstrap  # Ensures the project root is importable when run as a script.
    from sqlalchemy import and_, or_
    from sqlalchemy.orm import joinedload
    from app import app, Identifier, IdentifierType, Object

    file_values = {row.get("repro_record_id", "").strip() for row in input_rows}
    luna_values = {luna_identifier(row.get("URL", "")) for row in input_rows}
    file_values.discard("")
    luna_values.discard("")

    with app.app_context():
        types = {
            row.shortcode: row
            for row in IdentifierType.query.filter(
                IdentifierType.shortcode.in_(("file", "luna"))
            ).all()
        }
        if set(types) != {"file", "luna"}:
            raise RuntimeError("ERIC is missing its file or luna identifier type.")

        matches = (
            Identifier.query
            .options(
                joinedload(Identifier.type),
                joinedload(Identifier.object)
                .joinedload(Object.identifiers)
                .joinedload(Identifier.type),
            )
            .filter(
                or_(
                    and_(Identifier.type_id == types["file"].id, Identifier.value.in_(file_values)),
                    and_(Identifier.type_id == types["luna"].id, Identifier.value.in_(luna_values)),
                )
            )
            .all()
        )

    objects_by_file = defaultdict(set)
    objects_by_luna = defaultdict(set)
    objects_by_id = {}
    for ident in matches:
        objects_by_id[ident.object.id] = ident.object
        if ident.type.shortcode == "file":
            objects_by_file[ident.value].add(ident.object.id)
        elif ident.type.shortcode == "luna":
            objects_by_luna[ident.value].add(ident.object.id)

    result = {}
    for row in input_rows:
        filename = row.get("repro_record_id", "").strip()
        row_luna = luna_identifier(row.get("URL", ""))
        file_object_ids = objects_by_file[filename]
        luna_object_ids = objects_by_luna[row_luna]
        object_ids = sorted(file_object_ids | luna_object_ids)

        if not object_ids:
            status = "absent from ERIC"
        elif file_object_ids and luna_object_ids and file_object_ids == luna_object_ids:
            status = "matched by file and LUNA"
        elif file_object_ids and luna_object_ids:
            status = "conflicting file and LUNA matches"
        elif file_object_ids:
            status = "matched by file"
        else:
            status = "matched by LUNA"

        objects = [objects_by_id[object_id] for object_id in object_ids]
        result[(filename, row.get("URL", ""))] = {
            "status": status,
            "object_ids": " | ".join(str(obj.id) for obj in objects),
            "arch": " | ".join(
                value for obj in objects for value in identifiers_for_object(obj, "arch")
            ),
            "cantaloupe": " | ".join(
                value for obj in objects for value in identifiers_for_object(obj, "cantaloupe")
            ),
            "eric_luna": " | ".join(
                value for obj in objects for value in identifiers_for_object(obj, "luna")
            ),
        }
    return result


def fetch_public_eric_search(search_url, filename):
    """Ask ERIC's public resolver whether a filename already has a record.

    ERIC returns JSON 404 for an unknown identifier and HTML for a resolved
    record or a choice page.  We retain a small, human-readable excerpt rather
    than attempting to parse ERIC's presentation HTML as an API.
    """
    target = f"{search_url}?{urlencode({'q': filename})}"
    request = Request(target, headers={"User-Agent": "ERIC CSV reconciliation"})
    try:
        with urlopen(request, timeout=30) as response:
            body = response.read().decode("utf-8", errors="replace")
            status = response.status
    except HTTPError as exc:
        if exc.code == 404:
            return {
                "status": "absent from public ERIC search",
                "http_status": "404",
                "detail": "",
            }
        return {
            "status": "public ERIC search error",
            "http_status": str(exc.code),
            "detail": str(exc),
        }
    except Exception as exc:
        return {
            "status": "public ERIC search error",
            "http_status": "",
            "detail": str(exc),
        }

    title_match = re.search(r"<strong>Title:</strong>\s*(.*?)</p>", body, re.DOTALL)
    uuid_match = re.search(r"<strong>Internal UUID:</strong>\s*([^<\s]+)", body)
    if "ERIC identifier choice" in body:
        status_text = "public ERIC search ambiguous"
    elif "ERIC lookup" in body:
        status_text = "found by public ERIC search"
    else:
        status_text = "public ERIC search returned unexpected response"
    title = re.sub(r"\s+", " ", title_match.group(1)).strip() if title_match else ""
    detail = " | ".join(part for part in (title, uuid_match.group(1) if uuid_match else "") if part)
    return {"status": status_text, "http_status": str(status), "detail": detail}


def load_public_eric_matches(input_rows, search_url, workers):
    """Look up every distinct duplicate filename through the public resolver."""
    filenames = sorted({row.get("repro_record_id", "").strip() for row in input_rows})
    filenames = [filename for filename in filenames if filename]
    results = {}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        futures = {
            executor.submit(fetch_public_eric_search, search_url, filename): filename
            for filename in filenames
        }
        for number, future in enumerate(as_completed(futures), start=1):
            filename = futures[future]
            try:
                results[filename] = future.result()
            except Exception as exc:  # Defensive: leave a reviewable result.
                results[filename] = {
                    "status": "public ERIC search error",
                    "http_status": "",
                    "detail": str(exc),
                }
            print(f"[{number}/{len(filenames)}] Checked public ERIC: {filename}", flush=True)
    return results


def load_vernon_results(queries, workers, quiet):
    """Fetch the small set of distinct Vernon records without serial delay."""
    results = {}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        futures = {executor.submit(fetch_vernon_av_group, query): query for query in queries}
        for number, future in enumerate(as_completed(futures), start=1):
            query = futures[future]
            try:
                records, av_values = future.result()
                results[query] = (records, av_values, None)
            except Exception as exc:  # Preserve a reviewable failure per record.
                results[query] = ([], [], str(exc))
            if not quiet:
                print(f"[{number}/{len(queries)}] Checked Vernon: {query}", flush=True)
    return results


def av_entry_matches_filename(av_value, filename):
    """Return whether an AV entry explicitly names this reproduction filename.

    Vernon AV values start with the filename, normally as ``name.jpg``.  Match
    it as a complete token so ``-0001`` cannot accidentally match ``-00010``.
    """
    if not filename:
        return False
    pattern = re.compile(
        rf"(?:^|[\s;]){re.escape(filename)}(?:\.(?:jpe?g|tiff?|png))?(?=[\s(,;]|$)",
        re.IGNORECASE,
    )
    return bool(pattern.search(av_value or ""))


def classify_row(row, av_values):
    row_luna = luna_identifier(row.get("URL", ""))
    filename = row.get("repro_record_id", "").strip()
    matching_av = [value for value in av_values if av_entry_matches_filename(value, filename)]
    matching_luna = sorted(
        {identifier for value in matching_av for identifier in luna_identifiers(value)}
    )
    all_vernon_luna = sorted({identifier for value in av_values for identifier in luna_identifiers(value)})
    if len(matching_luna) == 1 and row_luna == matching_luna[0]:
        return (
            row_luna,
            "keep",
            "CSV LUNA identifier matches the filename-specific Vernon av_group entry",
            " | ".join(all_vernon_luna),
            " | ".join(matching_luna),
            " | ".join(matching_av),
        )
    if len(matching_luna) == 1:
        return (
            row_luna,
            "replace",
            "Vernon names a different LUNA identifier for this specific filename",
            " | ".join(all_vernon_luna),
            " | ".join(matching_luna),
            " | ".join(av_values),
        )
    if len(matching_luna) > 1:
        return (
            row_luna,
            "needs review",
            "More than one LUNA identifier occurs in the filename-specific Vernon entry",
            " | ".join(all_vernon_luna),
            " | ".join(matching_luna),
            " | ".join(av_values),
        )
    return (
        row_luna,
        "needs review",
        (
            "Vernon has a filename-specific entry but it has no LUNA identifier"
            if matching_av
            else "No filename-specific Vernon av_group entry was found"
        ),
        " | ".join(all_vernon_luna),
        "",
        " | ".join(matching_av),
    )


def canonical_luna_detail_url(identifier):
    return f"https://images.is.ed.ac.uk/luna/servlet/detail/{identifier}"


def split_pipe_values(value):
    return {item.strip() for item in (value or "").split("|") if item.strip()}


def resolve_lhsa_duplicate(reviews):
    """Resolve the known LHSA duplicated LUNA metadata records.

    These are safe only where precisely two IDs have the same LUNA collection
    components and final media component, but differ in the preceding numeric
    metadata component.  The higher metadata component is the retained record.
    """
    if len(reviews) != 2 or any(review.get("collection") != "LHSA" for review in reviews):
        return None
    identifiers = [review.get("luna_identifier", "") for review in reviews]
    parts = [identifier.split("~") for identifier in identifiers]
    if any(len(item) != 5 for item in parts):
        return None
    if parts[0][:3] != parts[1][:3] or parts[0][4] != parts[1][4]:
        return None
    try:
        return max(reviews, key=lambda review: int(review["luna_identifier"].split("~")[3]))
    except ValueError:
        return None


def write_reconciled_csvs(all_rows, review_rows, reconciled_output, rejected_output):
    """Write a proposed import CSV plus an audit of rows it replaces.

    A duplicate filename is eligible only if Vernon provides exactly one LUNA
    identifier in its filename-specific AV entry.  The source input remains
    untouched, and ambiguous filenames are deliberately omitted from the
    proposed import rather than guessed.
    """
    source_fields = ["collection", "repro_record_id", "URL"]
    source_counts = defaultdict(int)
    for row in all_rows:
        source_counts[row.get("repro_record_id", "").strip()] += 1

    review_by_filename = defaultdict(list)
    for review in review_rows:
        review_by_filename[review["repro_record_id"].strip()].append(review)

    reconciled = [
        {field: row.get(field, "") for field in source_fields}
        for row in all_rows
        if source_counts[row.get("repro_record_id", "").strip()] == 1
    ]
    rejected = []
    unresolved = []
    lhsa_resolved = 0
    for filename, reviews in sorted(review_by_filename.items()):
        mapped_identifiers = set()
        for review in reviews:
            mapped_identifiers.update(split_pipe_values(review["vernon_matched_luna_identifiers"]))

        lhsa_selected = None
        if len(mapped_identifiers) != 1:
            lhsa_selected = resolve_lhsa_duplicate(reviews)
        if len(mapped_identifiers) != 1 and lhsa_selected is None:
            unresolved.append(filename)
            for review in reviews:
                rejected.append(
                    {
                        **{field: review.get(field, "") for field in source_fields},
                        "luna_identifier": review["luna_identifier"],
                        "resolution": "unresolved; no proposed master row",
                        "replacement_luna_identifier": " | ".join(sorted(mapped_identifiers)),
                        "replacement_URL": "",
                        "reason": review["reason"],
                    }
                )
            continue

        if lhsa_selected is not None:
            selected_review = lhsa_selected
            replacement_identifier = selected_review["luna_identifier"]
            lhsa_resolved += 1
        else:
            replacement_identifier = next(iter(mapped_identifiers))
            matching_reviews = [
                review for review in reviews
                if review["luna_identifier"] == replacement_identifier
            ]
            selected_review = matching_reviews[0] if matching_reviews else None
        selected_row = (
            {field: selected_review.get(field, "") for field in source_fields}
            if selected_review
            else {
                "collection": reviews[0].get("collection", ""),
                "repro_record_id": filename,
                "URL": canonical_luna_detail_url(replacement_identifier),
            }
        )
        reconciled.append(selected_row)

        for review in reviews:
            if selected_review is review:
                continue
            rejected.append(
                {
                    **{field: review.get(field, "") for field in source_fields},
                    "luna_identifier": review["luna_identifier"],
                    "resolution": (
                        "LHSA duplicate: retained higher LUNA metadata component"
                        if lhsa_selected is not None
                        else "replaced by filename-specific Vernon mapping"
                    ),
                    "replacement_luna_identifier": replacement_identifier,
                    "replacement_URL": selected_row["URL"],
                    "reason": review["reason"],
                }
            )

    reconciled.sort(key=lambda row: (row["repro_record_id"], row["URL"]))
    reconciled_counts = defaultdict(int)
    for row in reconciled:
        reconciled_counts[row["repro_record_id"].strip()] += 1
    expected_filenames = set(source_counts)
    missing = sorted(filename for filename in expected_filenames if not reconciled_counts[filename])
    repeated = sorted(filename for filename, count in reconciled_counts.items() if count > 1)

    reconciled_output.parent.mkdir(parents=True, exist_ok=True)
    with reconciled_output.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=source_fields)
        writer.writeheader()
        writer.writerows(reconciled)

    rejected_fields = source_fields + [
        "luna_identifier",
        "resolution",
        "replacement_luna_identifier",
        "replacement_URL",
        "reason",
    ]
    with rejected_output.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=rejected_fields)
        writer.writeheader()
        writer.writerows(rejected)

    return {
        "reconciled_rows": len(reconciled),
        "rejected_rows": len(rejected),
        "lhsa_resolved": lhsa_resolved,
        "unresolved": unresolved,
        "missing": missing,
        "repeated": repeated,
    }


def main():
    args = parse_args()
    if args.check_eric and args.check_eric_url:
        raise SystemExit("Choose either --check-eric or --check-eric-url, not both.")
    with args.input.open(encoding="utf-8-sig", newline="") as handle:
        all_input_rows = list(csv.DictReader(handle))
    input_rows = duplicate_repro_record_rows(all_input_rows)

    rows_by_query = defaultdict(list)
    for row in input_rows:
        query = vernon_query_for_repro_record(row.get("repro_record_id", ""))
        if not query:
            raise SystemExit(f"Blank repro_record_id in {args.input}")
        rows_by_query[query].append(row)

    queries = sorted(rows_by_query)
    if args.limit is not None:
        queries = queries[:args.limit]
    selected_rows = [row for query in queries for row in rows_by_query[query]]

    eric_matches = load_eric_matches(selected_rows) if args.check_eric else {}
    public_eric_matches = (
        load_public_eric_matches(selected_rows, args.eric_search_url, args.eric_workers)
        if args.check_eric_url
        else {}
    )
    vernon_results = load_vernon_results(queries, args.vernon_workers, args.quiet)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "collection",
        "repro_record_id",
        "URL",
        "luna_identifier",
        "vernon_query",
        "vernon_record_count",
        "decision",
        "reason",
        "vernon_luna_identifiers",
        "vernon_matched_luna_identifiers",
        "matching_vernon_av_group",
        "eric_match_status",
        "eric_object_ids",
        "eric_archipelago_uuids",
        "eric_cantaloupe_identifiers",
        "eric_luna_identifiers",
        "public_eric_search_status",
        "public_eric_search_http_status",
        "public_eric_search_record",
    ]
    counts = defaultdict(int)

    review_rows = []
    for number, query in enumerate(queries, start=1):
        records, av_values, error = vernon_results[query]

        for row in rows_by_query[query]:
            if error:
                row_luna, decision, reason, vernon_luna, matched_vernon_luna, evidence = (
                    luna_identifier(row.get("URL", "")),
                    "error",
                    error,
                    "",
                    "",
                    "",
                )
            else:
                row_luna, decision, reason, vernon_luna, matched_vernon_luna, evidence = classify_row(
                    row, av_values
                )
            counts[decision] += 1
            eric = eric_matches.get(
                (row.get("repro_record_id", "").strip(), row.get("URL", "")),
                {},
            )
            public_eric = public_eric_matches.get(
                row.get("repro_record_id", "").strip(), {}
            )
            review_rows.append(
                {
                    "collection": row.get("collection", ""),
                    "repro_record_id": row.get("repro_record_id", ""),
                    "URL": row.get("URL", ""),
                    "luna_identifier": row_luna,
                    "vernon_query": query,
                    "vernon_record_count": len(records),
                    "decision": decision,
                    "reason": reason,
                    "vernon_luna_identifiers": vernon_luna,
                    "vernon_matched_luna_identifiers": matched_vernon_luna,
                    "matching_vernon_av_group": evidence,
                    "eric_match_status": eric.get("status", "not checked"),
                    "eric_object_ids": eric.get("object_ids", ""),
                    "eric_archipelago_uuids": eric.get("arch", ""),
                    "eric_cantaloupe_identifiers": eric.get("cantaloupe", ""),
                    "eric_luna_identifiers": eric.get("eric_luna", ""),
                    "public_eric_search_status": public_eric.get("status", "not checked"),
                    "public_eric_search_http_status": public_eric.get("http_status", ""),
                    "public_eric_search_record": public_eric.get("detail", ""),
                }
            )

    with args.output.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(review_rows)

    reconciliation = None
    if args.limit is None:
        reconciliation = write_reconciled_csvs(
            all_input_rows, review_rows, args.reconciled_output, args.rejected_output
        )

    print(
        f"Wrote {sum(counts.values())} row(s) to {args.output}. "
        + " ".join(f"{key}={counts[key]}" for key in sorted(counts)),
        flush=True,
    )
    if reconciliation:
        print(
            f"Proposed master: rows={reconciliation['reconciled_rows']} "
            f"rejected={reconciliation['rejected_rows']} "
            f"lhsa_resolved={reconciliation['lhsa_resolved']} "
            f"unresolved={len(reconciliation['unresolved'])} "
            f"missing={len(reconciliation['missing'])} "
            f"repeated={len(reconciliation['repeated'])}",
            flush=True,
        )


if __name__ == "__main__":
    main()
