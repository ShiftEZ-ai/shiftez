"""Every command kind, with a request that is valid: refused for everyone who may not make it, then accepted (Refs #109).

One case per kind and database, each on its own copy, so CI can spread them. A case sends the same request (kind,
target, revision and payload) as
1. nobody, a sign-in without the CSRF token, a former member and every role outside the reviewed table;
2. the same role in another organisation and in a sibling department;
3. a colleague with the same role, when the request belongs to one member of staff;
4. its rightful actor, against another and then the current revision. That reply says whether the save raised the input
   revisions, which the sender's page relies on.
Everything up to the last request leaves every stored record unchanged; the last one succeeds, which proves that
the refusals were about who asked, and changes nothing in the other organisation or the sibling department.
"""
from sqlalchemy import select

from apps.api import models as m
from apps.api.services import settings_history

from .api_command_cases import CASES
from .api_refusal_sweep import Expected, headers, older, refuse_then_accept
from .test_api_write_and_command_sweep import COMMAND_ROLE_EXPECTATIONS

# Kinds without a valid request here, each with its reason. A kind in neither list fails test_api_declaration_guards.py.
UNEXERCISED_COMMAND_KINDS = {
    'import.reference_preview': 'Reads a column mapping that only a deployment holds; without it no source row is found',
    **dict.fromkeys(('score_import.upload', 'score_import.add_files', 'score_check.upload'),
                    'Files come as multipart forms: proven at /api/score-imports in test_api_valid_write_route_sweep.py'),
}

ELSEWHERE = {'own_scope': {}}  # names no stored record; the same request works in the neighbour's own department
INSTALLATION = {'installation': True}
FORBIDDEN, OPERATOR = (403, 'FORBIDDEN'), (403, 'OPERATOR_REQUIRED')
OWN_ONLY = {'colleague': FORBIDDEN}
FEED_CHANGED = (409, 'STALE_CALENDAR_FEED')
NO_PERSON = dict.fromkeys(('organisation:admin', 'sibling:admin'), (409, 'PERSON_REQUIRED'))
# One organisation shares its sign-ins, so a sibling department is told who may change one instead of NOT_FOUND.
SHARED_SIGN_IN = {'neighbours': {'sibling': OPERATOR}}


def neighbours(answer, **more):
    return {'neighbours': {'organisation': answer, 'sibling': answer}, **more}


# What a case answers where that is not the usual refusal (see Expected).
EXPECTED = {
    **dict.fromkeys(('absence_report.settings', 'catalogue.create', 'catalogue.create:people', 'event_types.import_defaults',
                     'email.microsoft.connect', 'email.microsoft.disconnect',
                     'policy.create', 'rule.propose', 'rule.unacknowledge', 'review_route.create',
                     'staff_import.preview', 'table_view.create', 'table_view.set_tabs', 'workspace.create', 'workspace.archive_due'), ELSEWHERE),
    # They carry a stamp of this department's rules, which no other department's rules match.
    **dict.fromkeys(('rule.catalogue.check',), {'own_scope': dict.fromkeys(('organisation', 'sibling'), (409, 'STALE_INPUTS'))}),
    'rule.migrate_to_catalogue': {'own_scope': {'organisation': (409, 'STALE_INPUTS'), 'sibling': (409, 'NOTHING_TO_MOVE')}},
    'rule.acknowledge': {'own_scope': dict.fromkeys(('organisation', 'sibling'), (409, 'ISSUE_CHANGED'))},
    'ai_provider.enabled': {'own_scope': {}},
    # A browser subscription belongs to the one account that registered it.
    'push.subscribe': {'own_scope': dict.fromkeys(('organisation', 'sibling'), (409, 'PUSH_ENDPOINT_OWNED'))},
    'integration.github.connect': {**ELSEWHERE, 'stale': (409, 'REVISION_CONFLICT')},
    **dict.fromkeys(('integration.github.test', 'integration.github.disconnect'),
                    {'own_scope': dict.fromkeys(('organisation', 'sibling'), (409, 'INTEGRATION_NOT_CONNECTED'))}),
    # Each person's own sessions, feed, inbox and reports.
    **dict.fromkeys(('account.end_other_sessions', 'feedback.create',
                     'notification.ack_all'), ELSEWHERE),
    **dict.fromkeys(('branding.update', 'branding.undo', 'pwa.system.update', 'pwa.provider.resume'), INSTALLATION),
    # A plan is every organisation's to choose, and a subscription is the whole organisation's, its other departments
    # included. test_billing_plans.py proves that no other organisation reaches it.
    **dict.fromkeys(('billing.plan.save', 'billing.plan.choose', 'billing.subscription.end', 'billing.subscription.resume',
                     'billing.settings.save', 'billing.provider.save', 'billing.details.save'), INSTALLATION),
    **dict.fromkeys(('account.end_sessions', 'account.resend', 'account.reset_link', 'account.revoke_invite',
                     'account.test_classification', 'identity.disable', 'identity.enable', 'identity.link_person'), SHARED_SIGN_IN),
    **dict.fromkeys(('agent_grant.revoke', 'availability_pattern.end', 'availability_pattern.propose',
                     'availability_pattern.restore', 'request.create', 'request.edit', 'request.undo_edit',
                     'request.decide:withdraw', 'wish.create', 'wish.restore', 'wish.update', 'wish.withdraw', 'rotation.request_change'), OWN_ONLY),
    'notification.preferences.update': {'colleague': (409, 'STALE_REVISION')},  # it only ever writes the caller's own
    'policy.group': neighbours((409, 'GROUP_CHANGED'), single={'policies': (409, 'GROUP_CHANGED')}),
    **dict.fromkeys(('planning_group.create', 'planning.settings'), neighbours((422, 'PLANNING_EDITOR_ACCESS'), single={
        'identities': (422, 'PLANNING_EDITOR_ACCESS')})),
    # The request says whose feed the page showed: anybody else, signed in as themselves, is told that it changed.
    **{kind: {'neighbours': {'organisation': FEED_CHANGED, 'sibling': FEED_CHANGED, **NO_PERSON}, 'colleague': FEED_CHANGED,
              'single': {'people': FEED_CHANGED, 'calendar_feeds': FEED_CHANGED}, **more} for kind, more in (
                  ('calendar_feed.create', {'stale': FEED_CHANGED}), ('calendar_feed.revoke', {}))},
    # A feed belongs to a person: the administrators here have no person record.
    'calendar_feed.settings': {'neighbours': NO_PERSON},
    'department.leave_balance_settings': neighbours((404, 'LEAVE_TYPE_NOT_FOUND'), single={
        'leave_types': (404, 'LEAVE_TYPE_NOT_FOUND'), 'people': (404, 'PERSON_NOT_IN_DEPARTMENT')}),
    # The other department's operator serves the same organisation: only the review stamp is not theirs.
    # The neighbours' admins hold no organisation-wide grant; one who does is refused by test_organisation_settings.py.
    'organisation.settings': neighbours((403, 'ORGANISATION_ADMIN_REQUIRED')),
    'custom_role.create': {'own_scope': dict.fromkeys(('organisation', 'sibling'), (403, 'ORGANISATION_ADMIN_REQUIRED'))},
    'custom_role.grant': neighbours((403, 'ORGANISATION_ADMIN_REQUIRED'),
                                    single={'custom_roles': (403, 'ORGANISATION_ADMIN_REQUIRED')}),
    'custom_role.revoke': neighbours((403, 'ORGANISATION_ADMIN_REQUIRED')),
    'department.create': {'neighbours': {'sibling': (409, 'STALE_PREVIEW')}},
    'bulk.apply': neighbours((409, 'NOT_FOUND'), single={'people': (409, 'NOT_FOUND')}),
    # Staging only keeps the caller's own unapplied draft; bulk.apply refuses the foreign person when it is used.
    'bulk.stage': {**ELSEWHERE, 'keeps_text': True},
    # Unknown notices are skipped without a word; a colleague is part of the same audience.
    'department_content.seen': neighbours((200, None), colleague=None),
    'event.rsvp': {'colleague': None},
    # Undo of a creation and removal keep a record that has changed since, and say so in a successful answer.
    **dict.fromkeys(('eligibility.undo_create', 'grant.undo_create', 'rotation.undo_plan',
                     'rotation.remove'), {'stale': (200, None)}),
    # Only a person on the rota can offer a duty, so an administrator is turned away for that first.
    'swap.offer': {'colleague': (404, 'SWAP_ASSIGNMENT_NOT_FOUND'), 'neighbours': {
        'organisation:admin': (403, 'STAFF_BINDING_REQUIRED'), 'sibling:admin': (403, 'STAFF_BINDING_REQUIRED')}},
    **dict.fromkeys(('workspace.baseline.refresh.preview', 'workspace.input.preview'), {'reads': True, 'stale': None}),
    'publication.changes.prepare:again': {'reads': True},  # it opens the change list that is there
    'feedback.export_github': {'reads': True},  # the text to paste; creating the issue is a separate choice
}


def wire(name):
    return name.partition(':')[0]


def request_body(name, change):
    return {'kind': wire(name), 'payload': change.payload, 'target_id': change.target, 'expected_revision': change.revision,
            **({'expected_fingerprint': change.fingerprint} if change.fingerprint else {})}


# The sweep's test files, so that CI can spread them, and the kinds each one covers by the first word of their name.
FILES = {
    'people': {'account', 'agent_grant', 'catalogue', 'eligibility', 'grant', 'identity', 'membership', 'person', 'programme_membership',
               'role', 'self_approval', 'session', 'staff_import', 'trainee_note'},
    'requests': {'availability', 'availability_pattern', 'calendar', 'calendar_feed', 'closure', 'department_content', 'event',
                 'event_types', 'exception', 'feedback', 'notification', 'outbox', 'push', 'pwa', 'request', 'rotation', 'swap',
                 'timeline', 'wish'},
    'rotas': {'draft', 'generation', 'import', 'issues', 'job', 'planner_view', 'publication', 'series', 'shift', 'workspace'},
}


def cases(file):
    """The names of one file's cases; 'settings' takes every kind that no other file names."""
    named = FILES.get(file)
    others = set().union(*FILES.values())
    return [name for name in sorted(CASES) if (name.partition('.')[0] in named if named else name.partition('.')[0] not in others)]


SAVES_NOTHING = ('workspace.baseline.refresh.preview', 'workspace.input.preview')  # a preview's reply has no save to speak of


def input_revisions(world):
    with world.owner.connect() as db:
        return db.execute(select(m.Organisation.id, m.Organisation.input_revision, m.Organisation.availability_revision)
                          .order_by(m.Organisation.id)).all()


DISPLAY, SCORING = m.DisplaySettingsVersion, m.ScoreSettingsVersion
# Every command that writes a settings version. The settings history finds a save's version by the settings both hold,
# so each writes one version and, in the save's own record, the same settings (settings_versions).
VERSIONED = {**dict.fromkeys(('department.display', 'department.display.restore'), {DISPLAY}),
             **dict.fromkeys(('score.settings', 'score.settings.rollback'), {SCORING}),
             'department.settings:versions': {DISPLAY, SCORING}}
READ = {DISPLAY: lambda settings: settings or {}, SCORING: settings_history._scoring}


def settings_versions(world):
    """Per department and table: the revisions there are, what the newest holds, what the department has in force, and
    what the latest record of a department save holds."""
    record, found = m.DefinitionHistory, {}
    with world.owner.connect() as db:
        for department in db.execute(select(m.Department.id, m.Department.display_settings, m.Department.generation_defaults)).all():
            saved = db.scalar(select(record.snapshot).where(record.object_id == department.id, record.kind.in_(
                settings_history.DEPARTMENT_KINDS)).order_by(record.object_revision.desc()).limit(1)) or {}
            for table, read in READ.items():
                key = settings_history.SNAPSHOT_KEY[table]
                versions = db.execute(select(table.revision, table.definition).where(
                    table.department_id == department.id).order_by(table.revision)).all()
                found[department.id, table] = (len(versions), read(versions[-1].definition) if versions else None,
                                               read(getattr(department, key)), read(saved.get(key)))
    return found


def check_settings_versions(name, before, after):
    wrote = {place for place, now in after.items() if place in before and now[0] != before[place][0]}
    changed = {place for place, now in after.items() if place in before and now[2] != before[place][2]}
    assert changed <= wrote, f'{name} changed settings without a version of them'
    assert {table for _, table in wrote} == VERSIONED.get(name, set()), f'{name}: say in VERSIONED which settings versions it writes'
    for place in wrote:
        count, version, in_force, saved = after[place]
        assert count == before[place][0] + 1, f'{name} wrote more than one version'
        assert version == in_force == saved, f'{name}: its save does not hold the settings of its version'


def check_command(prepared, name):
    world, change = prepared(CASES[name], name)
    body = request_body(name, change)

    def send(client, value, csrf):
        before, versions = input_revisions(world), settings_versions(world)
        reply = client.post('/api/commands', headers=headers(world, client, csrf), json=value)
        if reply.status_code < 300:
            moved, said = input_revisions(world) != before, reply.json()
            if name in SAVES_NOTHING:
                assert 'inputs_moved' not in said and not moved, name
            else:
                assert said['inputs_moved'] is moved, name
            check_settings_versions(name, versions, settings_versions(world))
        return reply

    stale = {**body, **change.stale} if change.stale else older(body)
    refuse_then_accept(world, change.role, body, stale if stale != body else None, send,
                       Expected(change.allowed or COMMAND_ROLE_EXPECTATIONS[wire(name)], stand_ins=change.stand_ins, **EXPECTED.get(name, {})))
