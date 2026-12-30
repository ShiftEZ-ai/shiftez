"""One application-wide presentation owner, independent of sign-in and clinical inputs."""
import hashlib
import io
import warnings
from types import SimpleNamespace
from PIL import Image
from sqlalchemy import false, select, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import defer
from packages.contracts import schemas as s
from packages.web_assets import asset_url
from apps.api import models as m
from apps.api.auth import require_role
from apps.api.errors import Problem, require
from apps.api.serialization import record
from apps.api.schema import require_current_schema
from .access import can_edit_organisation_settings, may_change_shared_settings, shared_settings_role
from .common import expected, history
MAX_FILE_BYTES = s.BRANDING_IMAGE_LIMITS['file_bytes']
MAX_IMAGE_PIXELS = s.BRANDING_IMAGE_LIMITS['image_pixels']

SINGLETON = 'application'
IMAGE_FORMATS = s.BRANDING_IMAGE_FORMATS


def can_edit(db, actor):
    return (actor.permits(*s.PERMISSIONS['branding.configure']) and
            (may_change_shared_settings(db, actor) or can_edit_organisation_settings(db, actor)))


def require_editor(db, actor):
    require(can_edit(db, actor), 'FORBIDDEN',
            f"Ask {s.ROLE_WITH_ARTICLE[shared_settings_role(db)]} to change the name and logo", 403)


def settings(db, organisation_id=None):
    row = (db.scalar(select(m.OrganisationBranding).where(
        m.OrganisationBranding.organisation_id == organisation_id)) if organisation_id else None)
    return _settings(row) if row else _settings(db.get(m.ApplicationBranding, SINGLETON))


def _single_organisation(db):
    return len(list(db.scalars(select(m.Organisation.id).limit(2)))) == 1


def _settings(row):
    return s.BrandingSettings.model_validate(row.data if row else {}).model_dump(mode='json')


def image_url(ident):
    return '/api/branding/images/' + ident


def public(db, organisation_id=None):
    row = (db.scalar(select(m.OrganisationBranding).where(
        m.OrganisationBranding.organisation_id == organisation_id)) if organisation_id else None)
    value = _settings(row) if row else _settings(db.get(m.ApplicationBranding, SINGLETON))
    urls = {}
    for kind in ('emblem', 'wordmark'):
        key = kind + '_url'
        default = s.BRANDING_DEFAULTS[key]
        image_id = value[kind + '_image_id']
        urls[key] = image_url(image_id) if image_id else default and asset_url(default)
    return s.BrandingPublic(**{key: value[key] for key in (
        'short_name', 'app_name', 'institution_name', 'emblem_alt', 'wordmark_alt')},
        **urls, revision=row.revision if row else (db.get(m.ApplicationBranding, SINGLETON).revision if db.get(m.ApplicationBranding, SINGLETON) else 1)).model_dump(mode='json')


def status(db, actor):
    permitted = can_edit(db, actor)
    require_role(actor, 'admin', *s.PERMISSIONS['branding.configure'])
    row = db.scalar(select(m.OrganisationBranding).where(m.OrganisationBranding.organisation_id == actor.organisation_id))
    if row is None and _single_organisation(db):
        row = db.get(m.ApplicationBranding, SINGLETON)
    return {'branding': public(db, actor.organisation_id), 'settings': settings(db, actor.organisation_id), 'can_edit': permitted, 'editor_role': shared_settings_role(db),
            'can_undo': permitted and bool(row and row.previous is not None)}


def change(db, actor, command):
    require_editor(db, actor)
    require(command.target_id in (None, actor.organisation_id), 'BRANDING_TARGET', 'Branding belongs to this organisation')
    # History is install-wide but stamped with each writer's department, so no history key spans departments.
    # The locked singleton revision is the guard: a waiting writer re-reads it and fails the expected revision.
    row = db.scalar(select(m.OrganisationBranding).where(
        m.OrganisationBranding.organisation_id == actor.organisation_id).with_for_update())
    if row is None and _single_organisation(db):
        row = db.get(m.ApplicationBranding, SINGLETON, with_for_update=True, populate_existing=True)
    expected(row or SimpleNamespace(revision=1), command.expected_revision)
    previous = _settings(row) if row else settings(db, actor.organisation_id)  # from the locked read or system fallback
    if command.kind == 'branding.undo':
        value = s.Decision.model_validate(command.payload)
        require(row is not None and row.previous is not None, 'NOTHING_TO_UNDO', 'No branding change to undo', 409)
        updated = s.BrandingSettings.model_validate(row.previous).model_dump(mode='json')
    else:
        value = s.BrandingInput.model_validate(command.payload)
        updated = {**previous, **value.model_dump(mode='json', exclude={'reason'}, exclude_unset=True)}
        ids = {updated[key] for key in ('emblem_image_id', 'wordmark_image_id') if updated[key]}
        found = set(db.scalars(select(m.BrandingImage.id).where(m.BrandingImage.id.in_(ids)))) if ids else set()
        require(ids == found, 'BRANDING_IMAGE_NOT_FOUND', 'Upload the selected branding images first', 404)
    if updated != previous:
        if row is None:
            row = (m.ApplicationBranding(id=SINGLETON, data=previous, revision=1)
                   if _single_organisation(db) else m.OrganisationBranding(organisation_id=actor.organisation_id,
                                                                            data=previous, revision=1))
            db.flush()  # earlier pending work fails on its own, outside the savepoint that guards only this row
            try:
                # A concurrent first write waits on the singleton key, then fails here as a stale revision.
                with db.begin_nested():
                    db.add(row)
                    db.flush()
            except IntegrityError:
                existing = db.get(m.ApplicationBranding, SINGLETON, populate_existing=True)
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
    query = select(h).where(h.kind == 'application_branding', h.object_id == SINGLETON)
    if before is not None:
        anchor = db.get(h, before)
        require(anchor is not None and anchor.kind == 'application_branding' and anchor.object_id == SINGLETON,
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


def store_image(db, actor, content, correlation_id):
    require_current_schema(db)
    require_editor(db, actor)
    sha = hashlib.sha256(content).hexdigest()
    row = db.scalar(select(m.BrandingImage).where(m.BrandingImage.sha256 == sha))
    if row is None:
        row = m.BrandingImage(content=content, sha256=sha)
        db.add(row)
        db.flush()
        db.add(m.AuditEvent(department_id=actor.department_id, actor_id=actor.identity_id,
            action='branding.image_upload', target_id=row.id, reason='Upload a branding image',
            detail={'sha256': sha}, correlation_id=correlation_id))
    return {'image_id': row.id, 'url': image_url(row.id), 'sha256': row.sha256}


def published_image(db, image_id, *, include_content=True, organisation_id=None):
    # Staged uploads stay private until a branding change publishes their local reference.
    system_reference = select(m.ApplicationBranding.id).where(
        (m.ApplicationBranding.data['emblem_image_id'].as_string() == image_id)
        | (m.ApplicationBranding.data['wordmark_image_id'].as_string() == image_id)).exists()
    org_reference = select(m.OrganisationBranding.id).where(
        m.OrganisationBranding.organisation_id == organisation_id,
        (m.OrganisationBranding.data['emblem_image_id'].as_string() == image_id)
        | (m.OrganisationBranding.data['wordmark_image_id'].as_string() == image_id)).exists() if organisation_id else false()
    referenced = system_reference | org_reference
    query = select(m.BrandingImage).where(m.BrandingImage.id == image_id, referenced)
    row = db.scalar(query if include_content else query.options(defer(m.BrandingImage.content)))
    require(row is not None, 'NOT_FOUND', 'Branding image not found', 404)
    return row
