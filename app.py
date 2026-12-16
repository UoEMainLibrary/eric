# ERIC is a Flask resolver for University of Edinburgh Digital Libraries
# identifiers, linking LUNA, Archipelago, IIIF/Cantaloupe, filenames, and ARKs
# for the same digital objects.
# This file is version controlled; prefer small, reviewable changes with clear
# intent so routing and identifier-resolution behaviour can be traced over time.

from flask import (
    Flask,
    jsonify,
    request,
    redirect,
    url_for,
    make_response,
    abort,
    send_from_directory,
)
from flask_sqlalchemy import SQLAlchemy
from flask_uuid import FlaskUUID
from sqlalchemy import func
from sqlalchemy_utils import UUIDType
from sqlalchemy.orm import aliased, joinedload
from markupsafe import escape
from legacy_luna_filenames import canonical_legacy_luna_filename
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from datetime import datetime
import re
import uuid

app = Flask(__name__)
app.url_map.strict_slashes = False

# ------------------------------------------------------------
# DATABASE CONFIGURATION (MySQL)
# ------------------------------------------------------------
# Load config from file
app.config.from_object('config')

db = SQLAlchemy(app)
FlaskUUID(app)

# ------------------------------------------------------------
# DATABASE MODELS
# ------------------------------------------------------------
class Object(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    uuid = db.Column(UUIDType(binary=False), default=uuid.uuid4, unique=True, nullable=False)
    type_id = db.Column(db.Integer, db.ForeignKey('object_type.id'), nullable=False)
    type = db.relationship('ObjectType', lazy=False, backref=db.backref('objects', lazy=True))
    primary_id = db.Column(db.String(64))
    width = db.Column(db.Integer, nullable=True)
    height = db.Column(db.Integer, nullable=True)
    source_created_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

class ObjectType(db.Model):
    __tablename__ = 'object_type'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(128), nullable=False)
    url_construct = db.Column(db.String(256), nullable=True)

class Identifier(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    # Values are unique within their identifier scheme, not globally.  For
    # example a numeric ArchivesSpace ID may legitimately equal a Drupal NID.
    value = db.Column(db.String(128), nullable=False, index=True)
    object_id = db.Column(db.Integer, db.ForeignKey('object.id'), nullable=False)
    object = db.relationship('Object', backref=db.backref('identifiers', lazy=True))
    type_id = db.Column(db.Integer, db.ForeignKey('identifier_type.id'), nullable=False)
    type = db.relationship('IdentifierType', lazy=False, backref=db.backref('identifiers', lazy=True))
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        db.UniqueConstraint("type_id", "value", name="uq_identifier_type_value"),
    )

class IdentifierType(db.Model):
    __tablename__ = 'identifier_type'
    id = db.Column(db.Integer, primary_key=True)
    shortcode = db.Column(db.String(32), nullable=False)
    description = db.Column(db.String(128), nullable=False)
    url_construct = db.Column(db.String(256), nullable=True)

class LunaRoute(db.Model):
    __tablename__ = "luna_route"
    id = db.Column(db.Integer, primary_key=True)
    token = db.Column(db.String(64), unique=True, nullable=False)
    route_type = db.Column(db.String(64), nullable=False)
    target_url = db.Column(db.String(2048), nullable=False)


class CompoundObject(db.Model):
    """A source-system-neutral work with ordered image/Object members."""

    __tablename__ = "compound_object"

    id = db.Column(db.Integer, primary_key=True)
    object_id = db.Column(db.Integer, db.ForeignKey("object.id"), unique=True, nullable=False)
    object = db.relationship(
        "Object",
        lazy=False,
        backref=db.backref("compound_object", uselist=False),
    )
    # Controlled values: archives, rare_books, museums.
    domain = db.Column(db.String(32), nullable=True, index=True)
    shelfmark = db.Column(db.String(255), nullable=True, index=True)
    shelfmark_normalised = db.Column(db.String(255), nullable=True, index=True)
    title = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(
        db.DateTime,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
        nullable=False,
    )


class CompoundObjectSourceRecord(db.Model):
    """The current source-system record for a CompoundObject."""

    __tablename__ = "compound_object_source_record"

    id = db.Column(db.Integer, primary_key=True)
    compound_object_id = db.Column(db.Integer, db.ForeignKey("compound_object.id"), nullable=False)
    compound_object = db.relationship(
        "CompoundObject",
        lazy=False,
        backref=db.backref("source_records", lazy=True),
    )
    source_system = db.Column(db.String(64), nullable=False)
    primary_identifier_id = db.Column(
        db.Integer,
        db.ForeignKey("identifier.id"),
        nullable=False,
    )
    primary_identifier = db.relationship("Identifier", lazy=False)
    source_url = db.Column(db.String(2048), nullable=True)
    source_metadata_hash = db.Column(db.String(64), nullable=True)
    last_seen_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(
        db.DateTime,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
        nullable=False,
    )

    __table_args__ = (
        db.UniqueConstraint(
            "compound_object_id",
            "source_system",
            "primary_identifier_id",
            name="uq_compound_object_source_record",
        ),
    )


class CompoundObjectItem(db.Model):
    """An ordered image/Digital Object member of a CompoundObject."""

    __tablename__ = "compound_object_item"

    id = db.Column(db.Integer, primary_key=True)
    compound_object_id = db.Column(db.Integer, db.ForeignKey("compound_object.id"), nullable=False)
    compound_object = db.relationship(
        "CompoundObject",
        lazy=False,
        backref=db.backref("items", lazy=True),
    )
    object_id = db.Column(db.Integer, db.ForeignKey("object.id"), nullable=False)
    object = db.relationship(
        "Object",
        lazy=False,
        backref=db.backref("compound_object_items", lazy=True),
    )
    sequence = db.Column(db.Integer, nullable=True)
    label = db.Column(db.Text, nullable=True)
    first_seen_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    last_seen_at = db.Column(db.DateTime, nullable=True)

    __table_args__ = (
        db.UniqueConstraint(
            "compound_object_id",
            "object_id",
            name="uq_compound_object_item",
        ),
    )


class SyncState(db.Model):
    """Durable progress state for idempotent harvesting jobs."""

    __tablename__ = "sync_state"

    id = db.Column(db.Integer, primary_key=True)
    job_name = db.Column(db.String(128), unique=True, nullable=False)
    last_successful_source_time = db.Column(db.DateTime, nullable=True)
    last_completed_at = db.Column(db.DateTime, nullable=True)
    status = db.Column(db.String(32), nullable=False, default="pending")
    details_json = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(
        db.DateTime,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
        nullable=False,
    )

# ------------------------------------------------------------
# ARK MINTING
# ------------------------------------------------------------
NAAN = "83794"
LUNA_IDENTIFIER_RE = re.compile(r"\b[A-Za-z0-9]+~\d+~\d+~\d+~\d+\b")
BROWSER_SAFE_LONG_SIDE_PIXELS = 1536
MANIFEST_URL_BASE = "https://manifest.collections.ed.ac.uk/v3"
ARK_SHOULDERS = {
    # These intentionally describe collection provenance, rather than which
    # application minted the ARK.  Keep them short and avoid ``l``, which is
    # readily confused with ``1`` or ``I`` in citations.
    "archives": "a",
    "rare_books": "b",
    "museums": "m",
    "media": "d",
}
ARK_IDENTIFIER_SHORTCODES = ("ark", "ark_legacy")
ARCHIVESSPACE_BASE_URL = "https://archives.collections.ed.ac.uk"
ARCHIVESSPACE_REPOSITORIES = ("2", "4", "5", "7")
ARCHIVESSPACE_RECORD_TYPES = ("archival_objects", "resources")
ARCHIVESSPACE_ROUTE_CACHE = {}
ARCHIVESSPACE_SEARCH_URL = f"{ARCHIVESSPACE_BASE_URL}/search"
DISCOVERY_SEARCH_URL = "https://discovered.ed.ac.uk/discovery/search"

def mint_ark(namespace="media"):
    """Mint an ERIC ARK with the stable shoulder for its namespace.

    ARK names retain hyphens for human-readable canonical citations.  The
    resolver treats them as identity-inert when looking an ARK up.
    """
    try:
        shoulder = ARK_SHOULDERS[namespace]
    except KeyError as exc:
        raise ValueError(f"Unknown ARK namespace {namespace!r}") from exc
    suffix = str(uuid.uuid4())
    return f"ark:/{NAAN}/{shoulder}-{suffix}"

# ------------------------------------------------------------
# HELPERS
# ------------------------------------------------------------
def construct_url(url_format, id):
    if url_format and id:
        return url_format.replace("<id>", id)
    return None


def public_ark_url(ark):
    """Return N2T's modern, dashless public URL for a stored classic ARK."""
    if not ark:
        return None
    modern_ark = ark.replace("ark:/", "ark:", 1).replace("-", "")
    return f"https://n2t.net/{modern_ark}"


def archives_reference_search_url(reference):
    """Build an ArchivesSpace public search for a displayed reference."""
    return f"{ARCHIVESSPACE_SEARCH_URL}?{urlencode({
        'utf8': '✓',
        'op[]': '',
        'q[]': reference,
        'limit': '',
        'field[]': '',
        'from_year[]': '',
        'to_year[]': '',
        'commit': 'Search',
    })}"


def rare_books_shelfmark_search_url(shelfmark):
    """Build a Discovery search for a Rare Books shelfmark."""
    query = f"any,contains,{shelfmark}"
    return f"{DISCOVERY_SEARCH_URL}?{urlencode({
        'query': query,
        'tab': 'Everything',
        'search_scope': 'UoE',
        'vid': '44UOE_INST:44UOE_VU2',
        'offset': '0',
    })}"


def museums_collections_record_url(compound, dspace_handle):
    """Return the legacy Collections record URL for a Museums DSpace work.

    The DSpace export does not carry its old Collections subsite.  For Museums
    records it is, however, determined reliably from the shelfmark convention:
    a numeric shelfmark belongs to MIMEd, ``EU`` plus four digits to Art, and
    all other Museums shelfmarks to Cockburn.
    """
    if not compound or compound.domain != "museums" or not dspace_handle:
        return None
    handle_prefix, separator, record_id = dspace_handle.partition("/")
    if handle_prefix != "10683" or not separator or not record_id.isdigit():
        return None

    shelfmark = (compound.shelfmark or "").strip()
    if shelfmark.isdigit():
        collection = "mimed"
    elif re.fullmatch(r"EU\d{4}", shelfmark, re.IGNORECASE):
        collection = "art"
    else:
        collection = "cockburn"
    return f"https://collections.ed.ac.uk/{collection}/record/{record_id}"


def collections_record_url_for_object(obj):
    """Return the appropriate legacy Collections record URL, if known."""
    compound = obj.compound_object
    handle = get_identifier_by_shortcode(obj, "dspace_handle")
    return museums_collections_record_url(compound, handle.value if handle else None)


def preferred_public_target(obj):
    """Choose a human-facing destination for a resolved record."""
    collections_url = collections_record_url_for_object(obj)
    if collections_url:
        return collections_url
    arch_ident = get_identifier_by_shortcode(obj, "arch")
    return (
        construct_url(arch_ident.type.url_construct, arch_ident.value)
        if arch_ident
        else None
    )

def normalise_identifier_value(identifier):
    return (identifier or "").strip().rstrip("/")

def fetch_object_for_identifier(identifier):
    identifier = normalise_identifier_value(identifier)
    ident = Identifier.query.filter_by(value=identifier).first()
    if not ident:
        abort(404)

    obj = (
        Object.query
        .options(joinedload(Object.identifiers).joinedload(Identifier.type))
        .filter_by(id=ident.object_id)
        .first()
    )
    if not obj:
        abort(404)

    return ident, obj

def fetch_object_for_file_identifier(identifier):
    ident = (
        Identifier.query
        .join(Identifier.type)
        .filter(IdentifierType.shortcode == "file")
        .filter(func.lower(Identifier.value) == identifier.lower())
        .first()
    )
    if not ident:
        return None, None

    obj = (
        Object.query
        .options(joinedload(Object.identifiers).joinedload(Identifier.type))
        .filter_by(id=ident.object_id)
        .first()
    )
    if not obj:
        abort(404)

    return ident, obj

def fetch_object_for_media_filename(filename):
    stem = filename.rsplit(".", 1)[0]
    candidates = [
        filename,
        f"{stem}.tif",
        f"{stem}.jp2",
        f"{stem}.jpg",
        f"{stem}.jpeg",
    ]

    seen = set()
    for candidate in candidates:
        normalised = candidate.lower()
        if normalised in seen:
            continue
        seen.add(normalised)

        ident, obj = fetch_object_for_file_identifier(candidate)
        if ident and obj:
            app.logger.info(
                "MediaManager matched filename %s to file identifier %s (object_id=%s)",
                filename,
                ident.value,
                obj.id,
            )
            return ident, obj

    stem_matches = (
        Identifier.query
        .join(Identifier.type)
        .filter(IdentifierType.shortcode == "file")
        .filter(func.lower(Identifier.value).like(f"{stem.lower()}.%"))
        .limit(2)
        .all()
    )
    if len(stem_matches) == 1:
        app.logger.info(
            "MediaManager matched filename %s via unique stem fallback to %s",
            filename,
            stem_matches[0].value,
        )
        return fetch_object_for_identifier(stem_matches[0].value)

    app.logger.warning(
        "MediaManager could not match filename %s. Candidates tried=%s stem_matches=%s",
        filename,
        candidates,
        [match.value for match in stem_matches],
    )
    abort(404)

def get_identifier_by_shortcode(obj, shortcode):
    return next((i for i in obj.identifiers if i.type.shortcode == shortcode), None)

def get_cantaloupe_base_url(cant_identifier):
    cant_url = construct_url(cant_identifier.type.url_construct, cant_identifier.value)
    if not cant_url:
        abort(404)
    return cant_url.rsplit("/", 4)[0]

def normalise_iiif_size_request(iiif_params, obj):
    parts = iiif_params.split("/", 3)
    if len(parts) < 4:
        return iiif_params

    region, size, rotation, remainder = parts
    if region != "full" or size != "full":
        return iiif_params

    if obj.width and obj.height and max(obj.width, obj.height) <= BROWSER_SAFE_LONG_SIDE_PIXELS:
        return iiif_params

    safe_size = f"!{BROWSER_SAFE_LONG_SIDE_PIXELS},{BROWSER_SAFE_LONG_SIDE_PIXELS}"
    app.logger.info(
        "Rewriting IIIF full/full request for object_id=%s to bounded browser-safe size %s",
        obj.id,
        safe_size,
    )
    return f"{region}/{safe_size}/{rotation}/{remainder}"

def redirect_luna_identifier_to_arch(identifier):
    identifier = normalise_identifier_value(identifier).split(":", 1)[0]
    book_identifier = (
        Identifier.query
        .join(Identifier.type)
        .filter(IdentifierType.shortcode == "luna_book")
        .filter(Identifier.value == identifier)
        .first()
    )
    if book_identifier:
        compound = CompoundObject.query.filter_by(object_id=book_identifier.object_id).first()
        if compound:
            return redirect_compound_to_arch(compound)
        app.logger.warning(
            "LUNA book identifier=%s belongs to object_id=%s, which is not a compound object",
            identifier,
            book_identifier.object_id,
        )
        abort(404)

    _, obj = fetch_object_for_identifier(identifier)

    arch_ident = get_identifier_by_shortcode(obj, "arch")
    if not arch_ident:
        abort(404)

    arch_url = construct_url(arch_ident.type.url_construct, arch_ident.value)
    return redirect(arch_url, code=302)

def redirect_luna_identifier_to_cantaloupe(identifier, iiif_params):
    """Resolve a LUNA image identifier and redirect to its Cantaloupe image."""
    identifier = normalise_identifier_value(identifier).split(":", 1)[0]
    # This is a high-volume compatibility route for legacy LUNA image URLs.
    # Fetching the LUNA object and eager-loading all of its identifiers costs
    # two queries and more ORM work than this redirect needs.  Resolve the
    # matching Cantaloupe identifier directly in one joined query instead.
    luna_ident = aliased(Identifier)
    luna_type = aliased(IdentifierType)
    cant_ident = aliased(Identifier)
    cant_type = aliased(IdentifierType)
    row = (
        db.session.query(cant_ident.value, cant_type.url_construct)
        .join(cant_type, cant_ident.type_id == cant_type.id)
        .join(luna_ident, luna_ident.object_id == cant_ident.object_id)
        .join(luna_type, luna_ident.type_id == luna_type.id)
        .filter(luna_type.shortcode == "luna")
        .filter(luna_ident.value == identifier)
        .filter(cant_type.shortcode == "cantaloupe")
        .first()
    )
    if not row:
        abort(404)

    cantaloupe_value, url_construct = row
    cant_url = construct_url(url_construct, cantaloupe_value)
    if not cant_url:
        abort(404)
    cant_url = cant_url.rsplit("/", 4)[0]
    response = redirect(f"{cant_url}/{iiif_params}", code=302)
    response.headers["Access-Control-Allow-Origin"] = "*"
    return response

def normalise_book_shelfmark(value):
    """Turn the LUNA BOOK path component (for example ``Ms12``) into ``MS 12``."""
    return re.sub(r"(?<=[A-Za-z])(?=\d)", " ", (value or "").strip()).upper()

def find_unique_compound_by_shelfmark(shelfmark):
    """Return the one compound object with this normalised shelfmark, if any."""
    compounds = (
        CompoundObject.query
        .options(joinedload(CompoundObject.object).joinedload(Object.identifiers).joinedload(Identifier.type))
        .filter_by(shelfmark_normalised=shelfmark)
        .all()
    )
    return compounds[0] if len(compounds) == 1 else None

def redirect_compound_to_manifest(compound):
    ark_ident = get_identifier_by_shortcode(compound.object, "ark")
    if not ark_ident:
        abort(404)
    return redirect(f"{MANIFEST_URL_BASE}/{ark_ident.value}/manifest", code=302)

def redirect_compound_to_arch(compound):
    arch_ident = get_identifier_by_shortcode(compound.object, "arch")
    if not arch_ident:
        abort(404)

    arch_url = construct_url(arch_ident.type.url_construct, arch_ident.value)
    if not arch_url:
        abort(404)
    return redirect(arch_url, code=302)


def redirect_book_to_manifest(mediafile):
    parts = mediafile.strip("/").split("/")
    if len(parts) < 5 or parts[0] != "BOOK":
        abort(404)

    shelfmark = normalise_book_shelfmark(parts[-2])
    compound = find_unique_compound_by_shelfmark(shelfmark)
    if not compound:
        app.logger.warning(
            "BOOK reader could not uniquely match shelfmark=%s mediafile=%s matches=%s",
            shelfmark,
            mediafile,
            CompoundObject.query.filter_by(shelfmark_normalised=shelfmark).count(),
        )
        abort(404)

    return redirect_compound_to_manifest(compound)

def extract_luna_search_shelfmark(target_url):
    """Extract a quoted shelfmark from a legacy LUNA search URL.

    ERIC intentionally resolves only explicit exact-shelfmark searches.  LUNA
    expresses these either as a quoted phrase (``q=%22Coll-2080%22``) or as a
    fielded query (``q=work_shelfmark%3D%22Coll-2042%22``).  Other search
    parameters, including ``search=SUBMIT`` and ``QuickSearchA``, are UI
    controls and do not affect the identifier.
    """
    parsed = urlparse(target_url)
    if parsed.path.rstrip("/") != "/luna/servlet/view/search":
        return None

    query_values = parse_qs(parsed.query).get("q", [])
    if len(query_values) != 1:
        return None

    match = re.fullmatch(
        r'(?:work_shelfmark\s*=\s*)?"([^"\r\n]+)"',
        query_values[0].strip(),
        re.IGNORECASE,
    )
    # This is a query value, not a BOOK reader path segment.  In particular,
    # preserve meaningful letter-number combinations such as ``Coll-203/B6``;
    # ``normalise_book_shelfmark`` would turn that into ``COLL-203/B 6``.
    return " ".join(match.group(1).upper().split()) if match else None

def redirect_luna_search_to_arch(target_url):
    shelfmark = extract_luna_search_shelfmark(target_url)
    if not shelfmark:
        abort(404)

    compound = find_unique_compound_by_shelfmark(shelfmark)
    if not compound:
        app.logger.warning(
            "LUNA search could not uniquely match shelfmark=%s target_url=%s",
            shelfmark,
            target_url,
        )
        abort(404)

    return redirect_compound_to_arch(compound)

def extract_luna_identifier_from_target(target_url):
    parsed = urlparse(target_url)
    decoded = unquote(target_url)

    if "/luna/servlet/detail/" in parsed.path:
        return parsed.path.split("/luna/servlet/detail/", 1)[1].split(":", 1)[0]

    if "/luna/servlet/widget/detail/" in parsed.path:
        return parsed.path.split("/luna/servlet/widget/detail/", 1)[1].split(":", 1)[0]

    match = LUNA_IDENTIFIER_RE.search(decoded)
    if match:
        return match.group(0)

    return None

def extract_luna_identifier_from_route(route, seen_tokens=None):
    """Find an image identifier behind a stored TinyURL route.

    A small number of legacy tokens point to another LUNA shortlink. Follow
    those links internally, with loop protection for malformed mappings.
    """
    identifier = extract_luna_identifier_from_target(route.target_url)
    if identifier:
        return identifier

    parsed = urlparse(route.target_url)
    shortlink_match = re.search(r"/luna/servlet/s/([^/?#]+)", parsed.path)
    if not shortlink_match:
        return None

    seen_tokens = seen_tokens or set()
    token = shortlink_match.group(1)
    if token in seen_tokens:
        return None

    nested_route = LunaRoute.query.filter_by(token=token).first()
    if not nested_route:
        return None

    seen_tokens.add(token)
    return extract_luna_identifier_from_route(nested_route, seen_tokens)


def find_archivesspace_targets(record_id):
    """Locate ArchivesSpace records when only a numeric record ID is known.

    Current ERIC source metadata retains the ArchivesSpace record ID but not
    repository or record type. Probe the small, fixed set of in-scope public
    paths and cache every successful choice until the app restarts, rather than
    silently preferring one if a source-system running number collides.
    """
    record_id = (record_id or "").strip()
    if not re.fullmatch(r"\d+", record_id):
        return []
    if record_id in ARCHIVESSPACE_ROUTE_CACHE:
        return ARCHIVESSPACE_ROUTE_CACHE[record_id]

    targets = []
    for repository in ARCHIVESSPACE_REPOSITORIES:
        for record_type in ARCHIVESSPACE_RECORD_TYPES:
            target = (
                f"{ARCHIVESSPACE_BASE_URL}/repositories/{repository}/"
                f"{record_type}/{quote(record_id, safe='')}"
            )
            try:
                # A GET is more portable than HEAD across ArchivesSpace and
                # its fronting infrastructure; the response body is not read.
                with urlopen(
                    Request(target, headers={"User-Agent": "ERIC identifier resolver"}),
                    timeout=3,
                ) as response:
                    if 200 <= response.status < 300:
                        targets.append((repository, record_type, target))
            except (HTTPError, URLError, OSError):
                continue

    ARCHIVESSPACE_ROUTE_CACHE[record_id] = targets
    return targets


def init_identifier_types():
    defaults = [
        # ARK values are stored in full (for example ``ark:/83794/<uuid>``),
        # so the resolver URL must not add an ARK prefix of its own.
        ("ark", "Archival Resource Key", "https://id.collections.ed.ac.uk/<id>"),
        ("ark_legacy", "Legacy Archival Resource Key", None),
        ("luna", "LUNA Image ID", "https://images.is.ed.ac.uk/luna/servlet/detail/<id>"),
        ("arch", "Archipelago UUID", "https://digital.collections.ed.ac.uk/do/<id>"),
        ("arch_nid", "Archipelago Drupal node ID", "https://digital.collections.ed.ac.uk/node/<id>"),
        ("file", "Source Filename", None),
        ("cantaloupe", "IIIF Cantaloupe ID",
         "https://digital.collections.ed.ac.uk/cantaloupe/iiif/2/<id>/full/600,/0/default.jpg"),
        ("archives_space", "ArchivesSpace record ID",
         "https://id.collections.ed.ac.uk/archives-space/<id>"),
        ("alma", "Alma record ID",
         "https://discovered.ed.ac.uk/permalink/44UOE_INST/1lk19of/alma<id>"),
        ("vernon", "Vernon system ID",
         "https://vernonapi.is.ed.ac.uk/vcms-api/oecgi4.exe/datafiles/object/<id>"),
        ("vernon_accession", "Vernon accession number", None),
        ("dspace_handle", "DSpace Handle", None),
    ]
    for shortcode, desc, url in defaults:
        if not IdentifierType.query.filter_by(shortcode=shortcode).first():
            db.session.add(IdentifierType(shortcode=shortcode, description=desc, url_construct=url))
    db.session.commit()

# ------------------------------------------------------------
# ERROR HANDLING
# ------------------------------------------------------------
@app.errorhandler(404)
def not_found(error):
    app.logger.warning(
        "Flask 404 generated: host=%s path=%s query=%s url=%s",
        request.host,
        request.path,
        request.query_string.decode(),
        request.url,
    )
    return make_response(jsonify({'status': 404, 'error': 'Not found'}), 404)

@app.route('/object/<uuid:user_uuid>')
def view_object(user_uuid):
    uuid_hex = user_uuid.hex

    obj = (
        Object.query
        .options(joinedload(Object.identifiers).joinedload(Identifier.type))
        .filter(Object.uuid == uuid_hex)
        .first_or_404()
    )

    return jsonify({
        "id": obj.id,
        "uuid": obj.uuid,
        "type": obj.type.name,
        "primary_id": obj.primary_id,
        "identifiers": [
            {
                "shortcode": ident.type.shortcode,
                "description": ident.type.description,
                "identifier": ident.value
            }
            for ident in obj.identifiers
        ]
    })

@app.route('/identifier/<identifier>')
def view_identifier(identifier):
    identifier = normalise_identifier_value(identifier)
    obj = Identifier.query.filter_by(value=identifier).first_or_404()
    return jsonify({
        "identifier": obj.value,
        "type": obj.type.description,
        "eric_uuid": str(obj.object.uuid),
        "eric_url": url_for('view_object', uuid=obj.object.uuid, _external=True),
        "url": construct_url(obj.type.url_construct, obj.value),
    })

# ------------------------------------------------------------
# LOOKUP (your existing resolver)
# ------------------------------------------------------------
@app.route("/", strict_slashes=False)
@app.route("/index.html", strict_slashes=False)
def resolver_landing_page():
    """Serve the public landing page for the identifier resolver."""
    return send_from_directory(app.root_path, "index.html")


@app.route("/Photos/0014530.jpg", strict_slashes=False)
def resolver_landing_image():
    """Serve the photograph used solely by the public resolver landing page."""
    return send_from_directory(f"{app.root_path}/Photos", "0014530.jpg")


@app.route("/archives-space/<record_id>", strict_slashes=False)
def resolve_archivesspace(record_id):
    """Resolve an ArchivesSpace ID without guessing a colliding route."""
    targets = find_archivesspace_targets(record_id)
    if not targets:
        abort(404)
    if len(targets) == 1:
        return redirect(targets[0][2], code=302)
    return render_archivesspace_choice_html(targets, record_id)


def render_archivesspace_choice_html(targets, record_id):
    """Render a choice when an ArchivesSpace numeric ID has several matches."""
    rows = "".join(
        f"<tr><td>{escape(repository)}</td>"
        f"<td>{escape(record_type.replace('_', ' ').rstrip('s'))}</td>"
        f"<td><a href='{escape(target)}'>{escape(target)}</a></td></tr>"
        for repository, record_type, target in targets
    )
    return f"""
    <html>
    <head>
        <title>ERIC ArchivesSpace choice: {escape(record_id)}</title>
        <style>
            body {{ font-family: sans-serif; margin: 40px; }}
            table {{ border-collapse: collapse; width: min(80%, 70rem); }}
            td, th {{ border: 1px solid #ddd; padding: 8px; text-align: left; }}
            th {{ background-color: #f4f4f4; }}
        </style>
    </head>
    <body>
        <h2>ArchivesSpace record choice</h2>
        <p>Identifier <strong>{escape(record_id)}</strong> matches more than one public ArchivesSpace record. Select the intended record.</p>
        <table>
            <tr><th>Repository</th><th>Record type</th><th>Record</th></tr>
            {rows}
        </table>
    </body>
    </html>
    """


def load_object_with_identifiers(object_id):
    return (
        Object.query
        .options(joinedload(Object.identifiers).joinedload(Identifier.type))
        .filter_by(id=object_id)
        .first()
    )


def find_object_for_public_search(search_term, identifier_shortcode=None):
    """Find an object from an identifier, legacy URL, ARK, or shelfmark.

    Return ``(object, error, ambiguous_identifiers)``.  A bare source-system
    running number can occur in several identifier schemes, so callers receive
    those possible identifiers rather than silently selecting one.
    """
    value = normalise_identifier_value(search_term)
    if not value:
        return None, None, []

    candidates = [value]
    luna_identifier = extract_luna_identifier_from_target(value)
    if luna_identifier and luna_identifier not in candidates:
        candidates.append(luna_identifier)

    handle_match = re.search(r"(?:hdl\.handle\.net/)?(10683/\d+)(?:/|$)", value)
    record_match = re.search(r"/record/?(\d+)(?:/|$)", urlparse(value).path, re.IGNORECASE)
    dspace_handle = (
        handle_match.group(1)
        if handle_match
        else f"10683/{record_match.group(1)}" if record_match else None
    )
    if dspace_handle and dspace_handle not in candidates:
        candidates.append(dspace_handle)

    # A filename is often pasted with a local path.  The stored identifier is
    # the filename itself, so try its final path component as well.
    filename = value.rsplit("/", 1)[-1]
    if filename and filename not in candidates:
        candidates.append(filename)
    canonical_luna_filename = canonical_legacy_luna_filename(filename)
    if canonical_luna_filename and canonical_luna_filename not in candidates:
        candidates.append(canonical_luna_filename)

    for candidate in candidates:
        identifier_query = (
            Identifier.query
            .filter(func.lower(Identifier.value) == candidate.lower())
        )
        if identifier_shortcode:
            identifier_query = (
                identifier_query
                .join(Identifier.type)
                .filter(IdentifierType.shortcode == identifier_shortcode)
            )
        identifier_matches = identifier_query.all()
        if len(identifier_matches) == 1:
            return load_object_with_identifiers(identifier_matches[0].object_id), None, []
        if len(identifier_matches) > 1:
            return None, None, identifier_matches

    # Accept a full ARK URL, or classic and modern ARKs typed directly.  The
    # database retains classic ARKs, while resolution intentionally treats
    # hyphens as identity-inert.
    ark_match = re.search(r"ark:/*(\d+)/([^/?#\s]+)", unquote(value), re.IGNORECASE)
    if ark_match and ark_match.group(1) == NAAN:
        requested_ark = f"ark:/{NAAN}/{ark_match.group(2)}"
        ark_matches = (
            Identifier.query
            .join(Identifier.type)
            .filter(IdentifierType.shortcode.in_(ARK_IDENTIFIER_SHORTCODES))
            .filter(func.replace(Identifier.value, "-", "") == requested_ark.replace("-", ""))
            .all()
        )
        if len(ark_matches) == 1:
            return load_object_with_identifiers(ark_matches[0].object_id), None, []
        if len(ark_matches) > 1:
            return None, "More than one record has that ARK name.", []

    # Shelfmarks are matched in the same forgiving way as DSpace imports:
    # upper/lower case, spaces, and full stops do not affect a match.
    shelfmark_key = re.sub(r"[ .]", "", value.upper())
    if shelfmark_key:
        shelfmark_matches = (
            CompoundObject.query
            .filter(
                func.replace(
                    func.replace(func.upper(CompoundObject.shelfmark_normalised), " ", ""),
                    ".",
                    "",
                ) == shelfmark_key
            )
            .limit(2)
            .all()
        )
        if len(shelfmark_matches) == 1:
            return load_object_with_identifiers(shelfmark_matches[0].object_id), None, []
        if len(shelfmark_matches) > 1:
            return None, "More than one work has that shelfmark; please use its ARK instead.", []

    return None, None, []


def find_compounds_for_title_search(search_term, limit=50):
    """Find compound objects whose title contains the supplied text.

    This is intentionally a separate fallback from identifier resolution: a
    title is not unique enough for the resolver to select a record silently.
    Literal ``%`` and ``_`` characters are escaped so they are searched for,
    rather than treated as SQL wildcards.
    """
    title = normalise_identifier_value(search_term)
    if not title:
        return []
    escaped_title = title.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return (
        CompoundObject.query
        .options(
            joinedload(CompoundObject.object)
            .joinedload(Object.identifiers)
            .joinedload(Identifier.type)
        )
        .filter(CompoundObject.title.ilike(f"%{escaped_title}%", escape="\\"))
        .order_by(CompoundObject.title, CompoundObject.id)
        .limit(limit)
        .all()
    )


def render_title_search_html(compounds, searched_for):
    """Render a choice of works for a non-unique title search."""
    rows = []
    for compound in compounds:
        ark_ident = get_identifier_by_shortcode(compound.object, "ark")
        target_value = ark_ident.value if ark_ident else compound.shelfmark
        target = url_for("public_search", q=target_value) if target_value else None
        title = escape(compound.title or "Untitled")
        linked_title = f"<a href='{escape(target)}'>{title}</a>" if target else title
        rows.append(
            f"<tr><td>{linked_title}</td>"
            f"<td>{escape(compound.shelfmark or '')}</td>"
            f"<td>{escape(compound.domain or '')}</td></tr>"
        )

    return f"""
    <html>
    <head>
        <title>ERIC title search: {escape(searched_for)}</title>
        <style>
            body {{ font-family: sans-serif; margin: 40px; }}
            table {{ border-collapse: collapse; width: min(80%, 70rem); }}
            td, th {{ border: 1px solid #ddd; padding: 8px; text-align: left; }}
            th {{ background-color: #f4f4f4; }}
        </style>
    </head>
    <body>
        <h2>ERIC title search</h2>
        <p><strong>Searched for:</strong> {escape(searched_for)}</p>
        <p>Select a work to see its persistent citation and IIIF links.</p>
        <table>
            <tr><th>Title</th><th>Shelfmark</th><th>Collection area</th></tr>
            {''.join(rows)}
        </table>
        <p><a href='{url_for('resolver_landing_page')}'>Return to the resolver</a></p>
    </body>
    </html>
    """


def render_identifier_choice_html(identifiers, searched_for):
    """Ask the user to choose when a bare value occurs in several schemes."""
    rows = []
    for ident in identifiers:
        obj = load_object_with_identifiers(ident.object_id)
        compound = obj.compound_object
        record_label = compound.title if compound and compound.title else obj.type.name
        target = url_for(
            "public_search",
            q=ident.value,
            identifier_type=ident.type.shortcode,
        )
        rows.append(
            f"<tr><td>{escape(ident.type.description)}</td>"
            f"<td><a href='{escape(target)}'>{escape(ident.value)}</a></td>"
            f"<td>{escape(record_label or '')}</td></tr>"
        )

    return f"""
    <html>
    <head>
        <title>ERIC identifier choice: {escape(searched_for)}</title>
        <style>
            body {{ font-family: sans-serif; margin: 40px; }}
            table {{ border-collapse: collapse; width: min(80%, 70rem); }}
            td, th {{ border: 1px solid #ddd; padding: 8px; text-align: left; }}
            th {{ background-color: #f4f4f4; }}
        </style>
    </head>
    <body>
        <h2>ERIC identifier choice</h2>
        <p><strong>Searched for:</strong> {escape(searched_for)}</p>
        <p>This value occurs in more than one identifier scheme. Select the intended record.</p>
        <table>
            <tr><th>Identifier type</th><th>Identifier</th><th>Record</th></tr>
            {''.join(rows)}
        </table>
        <p><a href='{url_for('resolver_landing_page')}'>Return to the resolver</a></p>
    </body>
    </html>
    """


def render_object_lookup_html(obj, searched_for):
    """Render ERIC's human-readable identifier report for a resolved object."""
    html_rows = []
    arch_ident = get_identifier_by_shortcode(obj, "arch")
    arch_url = (
        construct_url(arch_ident.type.url_construct, arch_ident.value)
        if arch_ident
        else None
    )
    collections_url = collections_record_url_for_object(obj)
    for ident in obj.identifiers:
        # Legacy ARKs remain resolver aliases, but showing an unshouldered
        # historical form invites people to cite it instead of the canonical ARK.
        if ident.type.shortcode == "ark_legacy":
            continue
        # A Vernon accession number identifies the source catalogue record.
        # In ERIC's public report it is most useful as another route to the
        # matching Archipelago object, whose UUID is already stored alongside it.
        if ident.type.shortcode == "vernon_accession" and arch_url:
            url = arch_url
        # Museums DSpace records retain a useful public record page on the
        # appropriate Collections subsite.  Use that for both the Handle and
        # the Museums ARK shown in the source-identifier table; the citation
        # ARK below remains its N2T URL.
        elif ident.type.shortcode in ("dspace_handle", "ark") and collections_url:
            url = collections_url
        elif ident.type.shortcode == "archives_reference":
            url = archives_reference_search_url(ident.value)
        elif ident.type.shortcode == "rare_books_shelfmark":
            url = rare_books_shelfmark_search_url(ident.value)
        else:
            url = construct_url(ident.type.url_construct, ident.value)
        rendered_value = (
            f"<a href='{escape(url)}'>{escape(ident.value)}</a>"
            if url
            else escape(ident.value)
        )
        html_rows.append(
            f"<tr><td>{escape(ident.type.description)}</td>"
            f"<td>{rendered_value}</td></tr>"
        )

    ark_ident = get_identifier_by_shortcode(obj, "ark")
    citation_rows = []
    if ark_ident:
        ark_url = public_ark_url(ark_ident.value)
        citation_rows.append(("Persistent ARK", ark_url))

        # Image ARKs expose the Image API; work/compound ARKs expose the
        # Presentation manifest. Both remain N2T URLs at the point of use.
        if obj.type and obj.type.name == "Image":
            citation_rows.extend([
                ("IIIF image", f"{ark_url}/full/!1536,1536/0/default.jpg"),
                ("IIIF Image API information (info.json)", f"{ark_url}/info.json"),
                ("IIIF manifest", f"{ark_url}/manifest"),
            ])
        elif obj.compound_object:
            citation_rows.append(("IIIF manifest", f"{ark_url}/manifest"))

    citation_section = ""
    if citation_rows:
        citation_section = (
            "<section class='citations'><h3>Use and cite this record</h3>"
            "<p>These persistent links are suitable for citation and reuse. "
            "They resolve through N2T and do not expose a platform-specific URL.</p>"
            "<table><tr><th>Link</th><th>URL</th></tr>"
            + "".join(
                f"<tr><td>{escape(label)}</td>"
                f"<td><a href='{escape(url)}'>{escape(url)}</a></td></tr>"
                for label, url in citation_rows
            )
            + "</table></section>"
        )

    compound = obj.compound_object
    compound_details = ""
    thumbnail_section = ""
    image_ark_ident = get_identifier_by_shortcode(obj, "ark")
    if obj.type and obj.type.name == "Image" and image_ark_ident:
        thumbnail_url = f"{public_ark_url(image_ark_ident.value)}/full/!300,300/0/default.jpg"
        thumbnail_section = (
            "<section class='thumbnail'>"
            f"<a href='{escape(thumbnail_url)}'><img src='{escape(thumbnail_url)}' "
            "alt='Thumbnail of this image'></a></section>"
        )
    if compound:
        child_count = CompoundObjectItem.query.filter_by(compound_object_id=compound.id).count()
        first_child = (
            CompoundObjectItem.query
            .options(
                joinedload(CompoundObjectItem.object)
                .joinedload(Object.identifiers)
                .joinedload(Identifier.type)
            )
            .filter_by(compound_object_id=compound.id)
            .order_by(
                CompoundObjectItem.sequence.is_(None),
                CompoundObjectItem.sequence,
                CompoundObjectItem.id,
            )
            .first()
        )
        if first_child:
            child_ark_ident = get_identifier_by_shortcode(first_child.object, "ark")
            if child_ark_ident:
                thumbnail_url = (
                    f"{public_ark_url(child_ark_ident.value)}/full/!300,300/0/default.jpg"
                )
                thumbnail_section = (
                    "<section class='thumbnail'><h3>First child</h3>"
                    f"<a href='{escape(thumbnail_url)}'><img src='{escape(thumbnail_url)}' "
                    "alt='Thumbnail of the first child image'></a></section>"
                )
        child_link = ""
        if child_count:
            # Keep this under the existing public search route, which is
            # already proxied by the resolver vhost.
            child_query = ark_ident.value if ark_ident else compound.shelfmark
            child_url = url_for("public_search", q=child_query, children="1")
            child_link = (
                f"<p><a href='{escape(child_url)}'>View {child_count} child "
                f"{'image' if child_count == 1 else 'images'} and filenames</a></p>"
            )
        compound_details = (
            f"<p><strong>Title:</strong> {escape(compound.title or '')}</p>"
            f"<p><strong>Shelfmark:</strong> {escape(compound.shelfmark or '')}</p>"
            + child_link
        )

    return f"""
    <html>
    <head>
        <title>ERIC lookup: {escape(searched_for)}</title>
        <style>
            body {{ font-family: sans-serif; margin: 40px; }}
            .lookup-content {{ width: min(80%, 70rem); }}
            table {{ border-collapse: collapse; width: 100%; }}
            td, th {{ border: 1px solid #ddd; padding: 8px; text-align: left; }}
            th {{ background-color: #f4f4f4; }}
            .citations {{ margin: 1rem 0; }}
            .citations table {{ width: 100%; }}
            .thumbnail {{
                box-sizing: border-box;
                float: right;
                width: 220px;
                margin: 0 0 1rem 1.5rem;
                padding: 6px;
                border: 1px solid #ddd;
            }}
            .thumbnail img {{ display: block; max-width: 100%; max-height: 208px; margin-left: auto; }}
        </style>
    </head>
    <body>
        <div class='lookup-content'>
        {thumbnail_section}
        <h2>ERIC lookup</h2>
        <p><strong>Searched for:</strong> {escape(searched_for)}</p>
        {compound_details}
        <p><strong>Internal UUID:</strong> {escape(str(obj.uuid))}</p>
        <p><strong>Primary ID:</strong> {escape(obj.primary_id)}</p>
        {citation_section}
        <h3>Source identifiers</h3>
        <table>
            <tr><th>Identifier type</th><th>Identifier</th></tr>
            {''.join(html_rows)}
        </table>
        </div>
    </body>
    </html>
    """


def load_compound_with_children(compound_id):
    """Load ordered child objects and their identifiers without an N+1 query."""
    return (
        CompoundObject.query
        .options(
            joinedload(CompoundObject.object).joinedload(Object.identifiers).joinedload(Identifier.type),
            joinedload(CompoundObject.items)
            .joinedload(CompoundObjectItem.object)
            .joinedload(Object.identifiers)
            .joinedload(Identifier.type),
        )
        .filter_by(id=compound_id)
        .first()
    )


def render_compound_children_html(compound):
    """Render a compound object's child images with ERIC filename links."""
    compound = load_compound_with_children(compound.id)
    if compound is None:
        abort(404)
    rows = []
    ordered_items = sorted(
        compound.items,
        key=lambda item: (item.sequence is None, item.sequence or 0, item.id),
    )
    for item in ordered_items:
        filenames = sorted(
            ident.value for ident in item.object.identifiers if ident.type.shortcode == "file"
        )
        rendered_filenames = "<br>".join(
            f"<a href='{escape(url_for('public_search', q=filename, identifier_type='file'))}'>"
            f"{escape(filename)}</a>"
            for filename in filenames
        ) or "—"
        rows.append(
            f"<tr><td>{escape(str(item.sequence)) if item.sequence is not None else '—'}</td>"
            f"<td>{rendered_filenames}</td></tr>"
        )

    title = compound.title or compound.shelfmark or "Compound object"
    ark_ident = get_identifier_by_shortcode(compound.object, "ark")
    back_query = ark_ident.value if ark_ident else compound.shelfmark
    back_url = url_for("public_search", q=back_query) if back_query else None
    back_link = (
        f"<p><a href='{escape(back_url)}'>Return to this record</a></p>" if back_url else ""
    )
    return f"""
    <html>
    <head>
        <title>ERIC child images: {escape(title)}</title>
        <style>
            body {{ font-family: sans-serif; margin: 40px; }}
            table {{ border-collapse: collapse; width: min(80%, 70rem); }}
            td, th {{ border: 1px solid #ddd; padding: 8px; text-align: left; }}
            th {{ background-color: #f4f4f4; }}
        </style>
    </head>
    <body>
        <h2>Child images</h2>
        <p><strong>Title:</strong> {escape(compound.title or '')}</p>
        <p><strong>Shelfmark:</strong> {escape(compound.shelfmark or '')}</p>
        <p>{len(ordered_items)} child {'image' if len(ordered_items) == 1 else 'images'}.</p>
        <table>
            <tr><th>Sequence</th><th>Filename</th></tr>
            {''.join(rows)}
        </table>
        {back_link}
    </body>
    </html>
    """


@app.route("/object/<uuid:object_uuid>/children", strict_slashes=False)
def compound_children(object_uuid):
    """Provide a direct child-listing URL where the vhost exposes this route."""
    compound = (
        CompoundObject.query
        .join(CompoundObject.object)
        .filter(Object.uuid == object_uuid)
        .first()
    )
    if compound is None:
        abort(404)
    return render_compound_children_html(compound)


@app.route("/search", strict_slashes=False)
def public_search():
    """Resolve an identifier/shelfmark, then fall back to a title search."""
    search_term = request.args.get("q", "")
    identifier_shortcode = request.args.get("identifier_type")
    obj, error, ambiguous_identifiers = find_object_for_public_search(
        search_term, identifier_shortcode
    )
    if obj:
        if request.args.get("children") == "1":
            if obj.compound_object:
                return render_compound_children_html(obj.compound_object)
            abort(404)
        return render_object_lookup_html(obj, search_term)

    if ambiguous_identifiers:
        return render_identifier_choice_html(ambiguous_identifiers, search_term)

    # An ambiguity in an identifier or shelfmark must not be masked by a title
    # match: report it explicitly instead of choosing a different record.
    if not error and not identifier_shortcode:
        compounds = find_compounds_for_title_search(search_term)
        if compounds:
            return render_title_search_html(compounds, search_term)

    message = error or "No matching record was found."
    return (
        f"<h2>ERIC lookup</h2><p>{escape(message)}</p>"
        f"<p><a href='{url_for('resolver_landing_page')}'>Return to the resolver</a></p>",
        404,
    )


@app.route("/lookup/<path:identifier_value>")
def lookup(identifier_value):
    identifier_value = normalise_identifier_value(identifier_value)
    ident = Identifier.query.filter_by(value=identifier_value).first()
    if not ident:
        return jsonify({"error": "Identifier not found"}), 404

    obj = (
        Object.query
        .options(joinedload(Object.identifiers).joinedload(Identifier.type))
        .filter_by(id=ident.object_id)
        .first()
    )
    if not obj:
        return jsonify({"error": "Object not found"}), 404

    all_ids = {}
    for i in obj.identifiers:
        url = construct_url(i.type.url_construct, i.value) or i.value
        all_ids[i.type.shortcode] = url

    # Default redirect → ARCH record
    if request.args.get("format") is None:
        target = preferred_public_target(obj)
        if target:
            return redirect(target, code=302)

    if request.args.get("format") == "html":
        return render_object_lookup_html(obj, identifier_value)

    return jsonify({
        "uuid": str(obj.uuid),
        "primary_id": obj.primary_id,
        "object_type": obj.type.name if obj.type else None,
        "identifiers": all_ids
    })

# ------------------------------------------------------------
# LEGACY LUNA SEARCH AND DETAIL → ARCH
# ------------------------------------------------------------
@app.route("/luna/servlet/view/search", strict_slashes=False)
def luna_view_search():
    """Resolve a legacy exact-shelfmark LUNA search to its EDC work record."""
    return redirect_luna_search_to_arch(request.url)


@app.route("/luna/servlet/detail/<path:identifier>")
def luna_detail(identifier):
    return redirect_luna_identifier_to_arch(identifier)

@app.route("/luna/servlet/widget/detail/<path:identifier>")
def luna_widget_detail(identifier):
    return redirect_luna_identifier_to_arch(identifier)

# ------------------------------------------------------------
# NEW: LUNA IIIF → CANTALOUPE
# ------------------------------------------------------------
@app.route("/luna/servlet/iiif/m/<identifier>/manifest", strict_slashes=False)
def luna_manifest(identifier):
    """Resolve a legacy LUNA manifest-shaped image URL to its info document."""
    return redirect_luna_identifier_to_cantaloupe(identifier, "info.json")

@app.route("/luna/servlet/iiif/<identifier>", strict_slashes=False)
def luna_iiif_info(identifier):
    """Redirect a bare legacy IIIF Image service URL to its info document."""
    return redirect_luna_identifier_to_cantaloupe(identifier, "info.json")

@app.route("/luna/servlet/iiif/<identifier>/<path:iiif_params>")
def luna_iiif(identifier, iiif_params):
    identifier = normalise_identifier_value(identifier)
    _, obj = fetch_object_for_identifier(identifier)
    rewritten_params = normalise_iiif_size_request(iiif_params, obj)
    return redirect_luna_identifier_to_cantaloupe(identifier, rewritten_params)

# ------------------------------------------------------------
# LEGACY LUNA MEDIA PLAYER → CANTALOUPE
# ------------------------------------------------------------
@app.route("/luna/servlet/workspace/handleMediaPlayer", strict_slashes=False)
@app.route("/luna/servlet/workspace/handleMediaPlayer;<path:session_id>", strict_slashes=False)
def luna_media_player(session_id=None):
    """Resolve a legacy LUNA media-player URL to a browser-safe image."""
    identifier = request.args.get("lunaMediaId")
    if not identifier:
        abort(404)

    safe_size = f"!{BROWSER_SAFE_LONG_SIDE_PIXELS},{BROWSER_SAFE_LONG_SIDE_PIXELS}"
    return redirect_luna_identifier_to_cantaloupe(
        identifier, f"full/{safe_size}/0/default.jpg"
    )

# ------------------------------------------------------------
# NEW: LEGACY LUNA TINYURL → ARCH
# ------------------------------------------------------------
@app.route("/s/<token>")
@app.route("/luna/servlet/s/<token>")
def luna_shortlink(token):
    row = LunaRoute.query.filter_by(token=token).first()
    if not row:
        abort(404)

    if row.route_type == "search":
        return redirect_luna_search_to_arch(row.target_url)

    identifier = extract_luna_identifier_from_route(row, seen_tokens={token})
    if not identifier:
        abort(404)

    return redirect_luna_identifier_to_arch(identifier)

# ------------------------------------------------------------
# NEW: MEDIAMANAGER → CANTALOUPE
# ------------------------------------------------------------
@app.route("/MediaManager/srvr")
def media_manager():
    mediafile = request.args.get("mediafile")
    if not mediafile:
        app.logger.warning(
            "MediaManager request missing mediafile parameter: url=%s",
            request.url,
        )
        abort(404)

    parts = mediafile.strip("/").split("/")
    if len(parts) < 2:
        app.logger.warning(
            "MediaManager request has unexpected mediafile format: mediafile=%s url=%s",
            mediafile,
            request.url,
        )
        abort(404)

    size = parts[0]
    filename = parts[-1]

    if size == "BOOK":
        return redirect_book_to_manifest(mediafile)

    size_map = {
        "Size0": 96,
        "Size1": 192,
        "Size2": 384,
        "Size3": 768,
        "Size4": 1536,
    }

    pixels = size_map.get(size)
    if not pixels:
        app.logger.warning(
            "MediaManager request uses unsupported size %s for mediafile=%s",
            size,
            mediafile,
        )
        abort(404)

    app.logger.info(
        "MediaManager request received: host=%s path=%s mediafile=%s size=%s filename=%s",
        request.host,
        request.path,
        mediafile,
        size,
        filename,
    )

    matched_ident, obj = fetch_object_for_media_filename(filename)

    cant_ident = get_identifier_by_shortcode(obj, "cantaloupe")
    if not cant_ident:
        app.logger.warning(
            "MediaManager found object_id=%s for filename=%s but no cantaloupe identifier is present",
            obj.id,
            matched_ident.value if matched_ident else filename,
        )
        abort(404)

    size_param = f"!{pixels},{pixels}"
    app.logger.info(
        "MediaManager using bounded IIIF size for object_id=%s cantaloupe=%s size_param=%s",
        obj.id,
        cant_ident.value,
        size_param,
    )

    final_url = (
        f"{get_cantaloupe_base_url(cant_ident)}/full/{size_param}/0/default.jpg"
    )
    app.logger.info(
        "MediaManager redirecting filename=%s matched_file=%s object_id=%s cantaloupe=%s final_url=%s",
        filename,
        matched_ident.value if matched_ident else None,
        obj.id,
        cant_ident.value,
        final_url,
    )

    return redirect(final_url, code=302)

# ------------------------------------------------------------
# NEW: Test images.is.ed.ac.uk paths without DNS changes
# ------------------------------------------------------------
@app.route("/images.is.ed.ac.uk/<path:subpath>")
def simulate_images_host(subpath):
    qs = request.query_string.decode()
    target = f"/{subpath}"
    if qs:
        target = f"{target}?{qs}"
    return redirect(target, code=302)


# ------------------------------------------------------------
# ARK RESOLUTION WITH MULTIPLE FORMATS
# ------------------------------------------------------------
def fetch_object_for_ark(naan, suffix):
    if naan != NAAN:
        abort(404)

    requested_ark = f"ark:/{naan}/{suffix}"
    ident = (
        Identifier.query
        .join(Identifier.type)
        .filter(IdentifierType.shortcode.in_(ARK_IDENTIFIER_SHORTCODES))
        .filter(Identifier.value == requested_ark)
        .first()
    )
    if not ident:
        # Hyphens in ARK names are identity-inert.  N2T deliberately removes
        # them when redirecting, so retry with a hyphen-insensitive lookup.
        dashless_ark = requested_ark.replace("-", "")
        matches = (
            Identifier.query
            .join(Identifier.type)
            .filter(IdentifierType.shortcode.in_(ARK_IDENTIFIER_SHORTCODES))
            .filter(func.replace(Identifier.value, "-", "") == dashless_ark)
            .all()
        )
        if len(matches) == 1:
            ident = matches[0]
        elif len(matches) > 1:
            app.logger.error(
                "Ambiguous hyphen-insensitive ARK lookup requested_ark=%s matches=%s",
                requested_ark,
                [match.value for match in matches],
            )
            abort(404)
    if not ident:
        abort(404)

    obj = (
        Object.query
        .options(joinedload(Object.identifiers).joinedload(Identifier.type))
        .filter_by(id=ident.object_id)
        .first()
    )
    if not obj:
        abort(404)

    # A legacy ARK is accepted for persistence, but responses always point to
    # the object's current canonical ARK.
    canonical_ident = get_identifier_by_shortcode(obj, "ark")
    if not canonical_ident:
        abort(404)
    return canonical_ident.value, obj


def redirect_to_canonical_ark(naan, requested_suffix, canonical_ark, suffix=""):
    """Redirect a recognised dashless or legacy ARK to its canonical spelling."""
    requested_ark = f"ark:/{naan}/{requested_suffix}"
    if requested_ark == canonical_ark:
        return None

    canonical_suffix = canonical_ark.removeprefix(f"ark:/{naan}/")
    target = f"/ark:/{naan}/{canonical_suffix}{suffix}"
    if request.query_string:
        target = f"{target}?{request.query_string.decode()}"
    return redirect(target, code=301)


def redirect_ark_to_cantaloupe(naan, suffix, iiif_params, obj=None):
    if obj is None:
        _, obj = fetch_object_for_ark(naan, suffix)
    cant_ident = get_identifier_by_shortcode(obj, "cantaloupe")
    if not cant_ident:
        abort(404)
    iiif_params = normalise_iiif_size_request(iiif_params, obj)
    return redirect(f"{get_cantaloupe_base_url(cant_ident)}/{iiif_params}", code=302)


def canonical_ark_qualified_path(naan, canonical_ark, qualifier):
    """Return ERIC's canonical local path for an ARK qualifier."""
    canonical_suffix = canonical_ark.removeprefix(f"ark:/{naan}/")
    path = f"/ark:/{naan}/{canonical_suffix}/{qualifier.lstrip('/')}"
    if request.query_string:
        path = f"{path}?{request.query_string.decode()}"
    return path


@app.route("/ark:<naan>/<ark_suffix>/manifest", strict_slashes=False)
@app.route("/ark:/<naan>/<ark_suffix>/manifest", strict_slashes=False)
def ark_manifest(naan, ark_suffix):
    """Resolve an ARK manifest qualifier to Archipelago's Presentation API.

    The ARK remains the stable public entry point, while the stored Archipelago
    UUID supplies the richer, live IIIF Presentation 3 manifest behind it.
    """
    _, obj = fetch_object_for_ark(naan, ark_suffix)
    arch_ident = get_identifier_by_shortcode(obj, "arch")
    if not arch_ident:
        abort(404)

    arch_url = construct_url(arch_ident.type.url_construct, arch_ident.value)
    if not arch_url:
        abort(404)
    response = redirect(
        f"{arch_url.rstrip('/')}/metadata/iiifmanifest3cws/default.jsonld",
        code=302,
    )
    # Browser-based IIIF viewers must be permitted to follow this cross-origin
    # redirect before they reach Archipelago's CORS-enabled manifest response.
    response.headers["Access-Control-Allow-Origin"] = "*"
    return response


@app.route("/ark:<naan>/<ark_suffix>/info.json", strict_slashes=False)
@app.route("/ark:/<naan>/<ark_suffix>/info.json", strict_slashes=False)
def ark_info_json(naan, ark_suffix):
    """Resolve an image ARK's canonical IIIF Image API information document."""
    canonical_ark, obj = fetch_object_for_ark(naan, ark_suffix)
    canonical_redirect = redirect_to_canonical_ark(
        naan, ark_suffix, canonical_ark, "/info.json"
    )
    if canonical_redirect:
        return canonical_redirect
    return redirect_ark_to_cantaloupe(naan, ark_suffix, "info.json", obj)


@app.route("/ark:<naan>/<ark_suffix>/<region>/<size>/<rotation>/<quality_format>")
@app.route("/ark:/<naan>/<ark_suffix>/<region>/<size>/<rotation>/<quality_format>")
def ark_iiif_image(naan, ark_suffix, region, size, rotation, quality_format):
    """Resolve a canonical IIIF Image API request for an image ARK."""
    iiif_params = f"{region}/{size}/{rotation}/{quality_format}"
    canonical_ark, obj = fetch_object_for_ark(naan, ark_suffix)
    canonical_redirect = redirect_to_canonical_ark(
        naan, ark_suffix, canonical_ark, f"/{iiif_params}"
    )
    if canonical_redirect:
        return canonical_redirect
    return redirect_ark_to_cantaloupe(naan, ark_suffix, iiif_params, obj)


@app.route("/ark:<naan>/<ark_suffix>/iiif", strict_slashes=False)
@app.route("/ark:/<naan>/<ark_suffix>/iiif", strict_slashes=False)
def ark_iiif_info(naan, ark_suffix):
    """Redirect the former bare Image API alias to canonical ``info.json``."""
    canonical_ark, _ = fetch_object_for_ark(naan, ark_suffix)
    return redirect(
        canonical_ark_qualified_path(naan, canonical_ark, "info.json"), code=301
    )


@app.route("/ark:<naan>/<ark_suffix>/iiif/manifest", strict_slashes=False)
@app.route("/ark:/<naan>/<ark_suffix>/iiif/manifest", strict_slashes=False)
def ark_iiif_manifest_alias(naan, ark_suffix):
    """Accept the intuitive historic-style path, while canonicalising it."""
    canonical_ark, _ = fetch_object_for_ark(naan, ark_suffix)
    return redirect(
        canonical_ark_qualified_path(naan, canonical_ark, "manifest"), code=301
    )


@app.route("/ark:<naan>/<ark_suffix>/iiif/<path:iiif_params>")
@app.route("/ark:/<naan>/<ark_suffix>/iiif/<path:iiif_params>")
def ark_iiif(naan, ark_suffix, iiif_params):
    """Redirect the former Image API namespace to the canonical ARK path."""
    canonical_ark, _ = fetch_object_for_ark(naan, ark_suffix)
    return redirect(
        canonical_ark_qualified_path(naan, canonical_ark, iiif_params), code=301
    )


@app.route("/ark:<naan>/<path:suffix>")
@app.route("/ark:/<naan>/<path:suffix>")
def resolve_ark(naan, suffix):
    full_ark, obj = fetch_object_for_ark(naan, suffix)
    canonical_redirect = redirect_to_canonical_ark(naan, suffix, full_ark)
    if canonical_redirect:
        return canonical_redirect

    # Determine requested format
    fmt = request.args.get("format")

    # --- HTML Metadata ---
    if fmt == "html":
        html_rows = []
        for i in obj.identifiers:
            url = (
                collections_record_url_for_object(obj)
                if i.type.shortcode in ("dspace_handle", "ark")
                and collections_record_url_for_object(obj)
                else construct_url(i.type.url_construct, i.value) or i.value
            )
            html_rows.append(
                f"<tr><td>{escape(i.type.shortcode)}</td>"
                f"<td><a href='{escape(url)}'>{escape(i.value)}</a></td></tr>"
            )

        html = f"""
        <html>
        <head>
            <title>ARK Lookup: {escape(full_ark)}</title>
            <style>
                body {{ font-family: sans-serif; margin: 40px; }}
                table {{ border-collapse: collapse; width: 80%; }}
                td, th {{ border: 1px solid #ddd; padding: 8px; }}
                th {{ background-color: #f4f4f4; }}
            </style>
        </head>
        <body>
            <h2>ARK Lookup</h2>
            <p><strong>ARK:</strong> {escape(full_ark)}</p>
            <p><strong>Internal UUID:</strong> {escape(str(obj.uuid))}</p>
            <p><strong>Primary ID:</strong> {escape(obj.primary_id)}</p>
            <table>
                <tr><th>Identifier Type</th><th>Value</th></tr>
                {''.join(html_rows)}
            </table>
        </body>
        </html>
        """
        return html

    # --- JSON Metadata ---
    elif fmt == "json":
        all_ids = {}
        for i in obj.identifiers:
            url = (
                collections_record_url_for_object(obj)
                if i.type.shortcode in ("dspace_handle", "ark")
                and collections_record_url_for_object(obj)
                else construct_url(i.type.url_construct, i.value) or i.value
            )
            all_ids[i.type.shortcode] = url

        return jsonify({
            "ark": full_ark,
            "uuid": str(obj.uuid),
            "primary_id": obj.primary_id,
            "object_type": obj.type.name if obj.type else None,
            "identifiers": all_ids
        })

    # --- Future ARK Info endpoint ---
    elif fmt == "info":
        # Minimal info page per ARK specification
        info = {
            "ark": full_ark,
            "naan": naan,
            "policy": "This ARK is maintained by University of Edinburgh Digital Collections.",
            "target": preferred_public_target(obj)
        }
        return jsonify(info)

    # --- Default: redirect to canonical detail page ---
    target = preferred_public_target(obj)
    if not target:
        abort(404)
    return redirect(target, code=302)

# ------------------------------------------------------------
# MAIN
# ------------------------------------------------------------
if __name__ == '__main__':
    with app.app_context():
        db.create_all()
        init_identifier_types()
    app.run(debug=True)
