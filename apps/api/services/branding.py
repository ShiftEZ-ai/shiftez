"""Organisation presentation, independent of sign-in and clinical inputs."""
import hashlib
import io
import warnings
from types import SimpleNamespace
from PIL import Image
from sqlalchemy import select, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import defer
from packages.contracts import schemas as s
from packages.web_assets import asset_url
from apps.api import models as m
from apps.api.auth import require_role
from apps.api.errors import Problem, require
from apps.api.serialization import record
from apps.api.schema import require_current_schema
from .access import may_change_shared_settings, settings_owner, shared_settings_role
from .common import expected, history
MAX_FILE_BYTES = s.BRANDING_IMAGE_LIMITS['file_bytes']
MAX_IMAGE_PIXELS = s.BRANDING_IMAGE_LIMITS['image_pixels']

SINGLETON = 'application'
IMAGE_FORMATS = s.BRANDING_IMAGE_FORMATS


def can_edit(db, actor):
    return actor.permits(*s.PERMISSIONS['branding.configure']) and may_change_shared_settings(db, actor)


def require_editor(db, actor):
    require(can_edit(db, actor), 'FORBIDDEN',
            f"Ask {s.ROLE_WITH_ARTICLE[shared_settings_role(db)]} to change the name and logo", 403)


def branding_key(db):
    owner = settings_owner(db)
    return SINGLETON if owner == 'legacy' else owner


def configuration(db, *, lock=False):
    key = branding_key(db)
    if key == SINGLETON:
        return db.get(m.ApplicationBranding, SINGLETON, with_for_update=lock, populate_existing=lock)
    if key:
        query = select(m.OrganisationBranding).where(m.OrganisationBranding.organisation_id == key)
        return db.scalar(query.with_for_update().execution_options(populate_existing=True) if lock else query)
    return None


def settings(db):
    return _settings(configuration(db))


def _settings(row):
    return s.BrandingSettings.model_validate(row.data if row else {}).model_dump(mode='json')


def image_url(ident):
    return '/api/branding/images/' + ident


def public(db):
    row = configuration(db)
    value = _settings(row)
    urls = {}
    for kind in ('emblem', 'wordmark'):
        key = kind + '_url'
        default = s.BRANDING_DEFAULTS[key]
        image_id = value[kind + '_image_id']
        urls[key] = image_url(image_id) if image_id else default and asset_url(default)
    return s.BrandingPublic(**{key: value[key] for key in (
        'short_name', 'app_name', 'institution_name', 'emblem_alt', 'wordmark_alt')},
        **urls, revision=row.revision if row else 1).model_dump(mode='json')


def status(db, actor):
    permitted = can_edit(db, actor)
    require_role(actor, 'admin', *s.PERMISSIONS['branding.configure'])
    row = configuration(db)
    return {'branding': public(db), 'settings': settings(db), 'can_edit': permitted, 'editor_role': shared_settings_role(db),
            'can_undo': permitted and bool(row and row.previous is not None)}


def change(db, actor, command):
    require_editor(db, actor)
    require(command.target_id in (None, actor.organisation_id), 'BRANDING_TARGET', 'Choose your own organisation')
    row = configuration(db, lock=True)
    expected(row or SimpleNamespace(revision=1), command.expected_revision)
    previous = _settings(row)  # from the locked read; a second unlocked read could see a concurrent first write
    if command.kind == 'branding.undo':
        value = s.Decision.model_validate(command.payload)
        require(row is not None and row.previous is not None, 'NOTHING_TO_UNDO', 'No branding change to undo', 409)
        updated = s.BrandingSettings.model_validate(row.previous).model_dump(mode='json')
    else:
        value = s.BrandingInput.model_validate(command.payload)
        updated = {**previous, **value.model_dump(mode='json', exclude={'reason'}, exclude_unset=True)}
        ids = {updated[key] for key in ('emblem_image_id', 'wordmark_image_id') if updated[key]}
        found = set(db.scalars(select(m.BrandingImage.id).where(
            m.BrandingImage.id.in_(ids), _uploaded(actor.organisation_id, m.BrandingImage.id)))) if ids else set()
        require(ids == found, 'BRANDING_IMAGE_NOT_FOUND', 'Upload the selected branding images first', 404)
    if updated != previous:
        if row is None:
            key = branding_key(db)
            require(key in (SINGLETON, actor.organisation_id), 'FORBIDDEN', 'Organisation required', 403)
            row = (m.ApplicationBranding(id=key, data=previous, revision=1) if key == SINGLETON else
                   m.OrganisationBranding(id=key, organisation_id=key, data=previous, revision=1))
            db.flush()  # earlier pending work fails on its own, outside the savepoint that guards only this row
            try:
                # A concurrent first write waits on the singleton key, then fails here as a stale revision.
                with db.begin_nested():
                    db.add(row)
                    db.flush()
            except IntegrityError:
                existing = configuration(db, lock=True)
                if existing is None:
                    raise
                expected(existing, command.expected_revision)
                raise Problem(409, 'STALE_REVISION', 'Another session changed this record; reload and reconcile',
                              {'current_revision': existing.revision}) from None
            history(db, actor, 'application_branding', row, value.reason)
        row.data, row.previous = updated, previous
        row.revision += 1
        history(db, actor, 'application_branding', row, value.reason)
    from .pwa import current_icons
    current_icons(db, render_missing=True)
    return status(db, actor)


def versions(db, actor, limit, offset, before=None):
    """Versions newest first in one stable order (saved time, then revision, then id), paged on the server.
    `before` continues after a listed version's id (next_cursor), so a change saved meanwhile neither repeats
    nor skips a version, however many there are."""
    require_editor(db, actor)
    h = m.DefinitionHistory
    key = tuple_(h.created_at, h.object_revision, h.id)
    owner = branding_key(db)
    query = select(h).where(h.kind == 'application_branding', h.object_id == owner)
    if before is not None:
        anchor = db.get(h, before)
        require(anchor is not None and anchor.kind == 'application_branding' and anchor.object_id == owner,
                'INVALID_CURSOR', 'Open the history again')
        query = query.where(key < tuple_(anchor.created_at, anchor.object_revision, anchor.id))
    rows = list(db.scalars(query.order_by(*(column.desc() for column in key.clauses)).offset(offset).limit(limit + 1)))
    page = rows[:limit]
    return {'versions': [record(row) for row in page], 'has_more': len(rows) > limit,
            'next_cursor': page[-1].id if len(rows) > limit else None}


def prepare_image(content, media_type):
    require(media_type in IMAGE_FORMATS, 'BRANDING_IMAGE_TYPE', 'Use a PNG, JPEG or WebP image', 415)
    require(content and len(content) <= MAX_FILE_BYTES, 'BRANDING_IMAGE_LIMIT', 'Image exceeds the supported size', 413)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(content), formats=list(IMAGE_FORMATS.values())) as source:
                require(source.format == IMAGE_FORMATS[media_type] and getattr(source, 'n_frames', 1) == 1,
                        'BRANDING_IMAGE_INVALID', 'Use one raster image matching its content type')
                require(source.width * source.height <= MAX_IMAGE_PIXELS,
                        'BRANDING_IMAGE_LIMIT', 'Image exceeds the supported pixel size', 413)
                source.load()
                # A fresh pixel-only image strips EXIF, comments and profiles while keeping logo transparency.
                with source.convert('RGBA') as pixels, Image.new('RGBA', source.size) as clean:
                    clean.paste(pixels)
                    output = io.BytesIO()
                    clean.save(output, format='PNG')
        result = output.getvalue()
        require(len(result) <= MAX_FILE_BYTES, 'BRANDING_IMAGE_LIMIT', 'Image exceeds the supported size', 413)
        return result
    except Problem:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning, MemoryError):
        raise Problem(413, 'BRANDING_IMAGE_LIMIT', 'Image exceeds the supported pixel size') from None
    except (OSError, ValueError, SyntaxError):
        raise Problem(422, 'BRANDING_IMAGE_INVALID', 'Image could not be decoded') from None


def _uploaded(organisation_id, image_id):
    # The bytes are deduplicated globally. A matching upload receipt grants use only in its own organisation.
    return select(m.AuditEvent.id).join(m.Department, m.Department.id == m.AuditEvent.department_id).where(
        m.AuditEvent.action == 'branding.image_upload', m.AuditEvent.target_id == image_id,
        m.Department.organisation_id == organisation_id).exists()


def store_image(db, actor, content, correlation_id):
    require_current_schema(db)
    require_editor(db, actor)
    sha = hashlib.sha256(content).hexdigest()
    row = db.scalar(select(m.BrandingImage).where(m.BrandingImage.sha256 == sha))
    if row is None:
        row = m.BrandingImage(content=content, sha256=sha)
        db.add(row)
        db.flush()
    if not db.scalar(select(_uploaded(actor.organisation_id, row.id))):
        db.add(m.AuditEvent(department_id=actor.department_id, actor_id=actor.identity_id,
            action='branding.image_upload', target_id=row.id, reason='Upload a branding image',
            detail={'sha256': sha}, correlation_id=correlation_id))
    return {'image_id': row.id, 'url': image_url(row.id), 'sha256': row.sha256}


def published_image(db, image_id, *, include_content=True):
    # Staged uploads stay private until a branding change publishes their local reference.
    referenced = select(m.DefinitionHistory.id).where(m.DefinitionHistory.kind == 'application_branding',
        m.DefinitionHistory.object_id == branding_key(db),
        (m.DefinitionHistory.snapshot['data']['emblem_image_id'].as_string() == image_id)
        | (m.DefinitionHistory.snapshot['data']['wordmark_image_id'].as_string() == image_id)).exists()
    query = select(m.BrandingImage).where(m.BrandingImage.id == image_id, referenced)
    row = db.scalar(query if include_content else query.options(defer(m.BrandingImage.content)))
    require(row is not None, 'NOT_FOUND', 'Branding image not found', 404)
    return row
