"""The rules of one policy family in force together, whatever they come from, and their consolidation into one catalogue
version. `conflicts` reads them before an edit; rule.propose takes the same sources (`consolidation`), and approval,
retirement and Undo are those of any version that groups others (`merged_ids`)."""
from sqlalchemy import select

from packages.contracts import schemas as s
from packages.contracts.rule_catalogue import catalogue_entry, workload_fields
from packages.domain import rule_family as family
from packages.domain.rule_catalogue_migration import Kept
from packages.domain.rule_lines import weakens_safety_rules
from packages.domain.rule_numbers import lacks_number
from apps.api import models as m
from apps.api.auth import can_read_rules, require_catalogue_read
from apps.api.errors import Problem, require
from apps.api.serialization import record
from . import independence
from .catalogue_version import catalogue_state, older_form_refusal
from .workspace_access import shared_clause

NOTES = {
    'covered': '“{name}” adds nothing here: the catalogue line is already at least as strict on its dates',
    'strictest': 'The catalogue line takes the stricter number of “{name}” on all its dates: a safety line is never split',
    'split': 'The catalogue line takes the stricter number of “{name}” only on the dates both apply',
    'same_line': '“{name}” and a catalogue line are the same line with settings that do not join; change one of them first',
}


def _offer_limits(db, actor, rows):
    """The limits an overtime offer in force names by id: consolidating one would leave the offer without it."""
    offers = [row['definition'] for row in rows if row['status'] == 'active' and isinstance(row.get('definition'), dict)]
    settings = [d['rule'] for d in offers if isinstance(d.get('rule'), dict) and d['rule'].get('kind') == 'allocation_overtime']
    settings += [line.get('settings') for d in offers
                 if isinstance(d.get('rule'), dict) and d['rule'].get('kind') == 'allocation_overtime'
                 for line in (d.get('per_person') if isinstance(d.get('per_person'), list) else ())
                 if isinstance(line, dict) and isinstance(line.get('settings'), dict)]
    lines = [line for d in offers
             if isinstance(d.get('rule'), dict) and d['rule'].get('kind') == 'catalogue'
             for line in (d['rule'].get('lines') if isinstance(d['rule'].get('lines'), list) else ())
             if isinstance(line, dict)]
    lines += [data.get('line') for data in db.scalars(select(m.SchedulingFact.data).where(
        m.SchedulingFact.department_id == actor.department_id, m.SchedulingFact.status == 'active',
        m.SchedulingFact.kind == 'overtime_offer')) if isinstance(data, dict) and isinstance(data.get('line'), dict)]
    settings += [line['settings'].get('allocation_overtime') for line in lines
                 if isinstance(line.get('settings'), dict)
                 and isinstance(line['settings'].get('allocation_overtime'), dict)]
    return {ident for value in settings
            if isinstance(value.get('required_policy_ids'), list)
            for ident in value['required_policy_ids']}


def _conversion_reason(db, actor, older, *, native=False):
    """The step rule.propose names; its preview is for rule managers and needs every rule of the department to read."""
    try:
        return older_form_refusal(db, actor, older, allow_move=not native)
    except (Problem, AttributeError, KeyError, TypeError, ValueError):
        return s.RULE_MIGRATION_REASONS['catalogue_conversion']


class Family:
    """The sources of one entry in force on or after `day`, each as it applies, with why one cannot be taken over.
    `proposal` and `activating`: see migration_inputs."""

    def __init__(self, db, actor, catalogue_id, version, day, *, proposal=None, activating=()):
        from .rule_catalogue import NATIVE_LINE_ENTRIES, migration_inputs
        damaged = []
        rows, held, self.week_start = migration_inputs(db, actor, rota_only=False, proposal=proposal,
                                                        activating=activating, unreadable=damaged)
        self.entry_id, self.day = catalogue_id, day
        self.current = next((row for row in rows if row['status'] == 'active' and row['kind'] == 'catalogue'
                             and row['definition']['rule']['id'] == catalogue_id), None)
        self.waiting = next((row for row in rows if row['status'] == 'proposed' and row['kind'] == 'catalogue'
                             and row['definition']['rule']['id'] == catalogue_id), None)
        self.version = self.current['definition']['rule'].get('catalogue_version', 1) if self.current else version
        members = [row for row in rows if row['status'] == 'active' and row.get('active', True)
                   and row is not self.current and family.family_of(row, self.version) == catalogue_id]
        # One that does not read is named beside them and stays: nobody can say what taking it over would change.
        damaged = [family.unread(row) for row in damaged if row['status'] == 'active' and row.get('active', True)
                   and family.may_hold(catalogue_id, self.version, row['kind'])]
        members += damaged
        held = {**held, **{row['id']: 'unreadable_rule' for row in damaged}}
        # The reader's own access decides which rotas (and so which rota-only rules) are here at all.
        named = {row['definition']['workspace_id'] for row in members if row['definition'].get('workspace_id')}
        self.rotas = {rota.id: record(rota, exclude=('return_note',)) for rota in db.scalars(select(m.Workspace).where(
            m.Workspace.department_id == actor.department_id, m.Workspace.id.in_(named),
            m.Workspace.archived_at.is_(None)))} if named else {}
        # A department proposal names what it replaces, so a private rota's rule stays until its rota is shared.
        self.shared = set(db.scalars(select(m.Workspace.id).where(shared_clause(), m.Workspace.id.in_(self.rotas)))) if self.rotas else set()
        limits = _offer_limits(db, actor, rows) if members else set()
        self.sources, self.blocked, self.stored = {}, {}, {}
        for row in members:
            rota_id = row['definition'].get('workspace_id')
            if rota_id and rota_id not in self.rotas:
                continue
            applied = family.as_applied(row, self.rotas.get(rota_id))
            if applied['ends_on'] is not None and str(applied['ends_on']) <= max(str(day), str(applied['starts_on'])):
                continue
            self.sources[row['id']], self.stored[row['id']] = applied, row
            code = ('catalogue_conversion' if row['kind'] == 'catalogue' else held.get(row['id'])
                    or ('overtime_limit_needed' if row['id'] in limits else None)
                    or ('private_rota' if rota_id and rota_id not in self.shared else None)
                    or ('outside_catalogue_dates' if self.current and not self._within_current(applied) else None))
            if code:
                self.blocked[row['id']] = code
        # A first version of the current catalogue needs a department that authors in it already (rule.propose).
        self.needs_conversion = None
        if self.version == 2 and self.current is None and self.sources:
            state = catalogue_state(db, actor.department_id, [row for row in [*rows, *damaged] if row['status'] == 'active'])
            if state.version == 1 and not (state.native and catalogue_id in NATIVE_LINE_ENTRIES):
                self.needs_conversion = _conversion_reason(db, actor, state.older, native=bool(state.native))

    def _within_current(self, applied):
        """A new version keeps its rule's dates: a source it would not cover from today on would stop applying."""
        ends = self.current['ends_on']
        return (str(self.current['starts_on']) <= max(str(applied['starts_on']), str(self.day))
                and (ends is None or applied['ends_on'] is not None and str(applied['ends_on']) <= str(ends)))

    @property
    def live(self):
        """The catalogue version when it is in force: one switched off holds nobody, so it conflicts with nothing."""
        row = self.current
        on = row and row.get('active', True) and row['definition']['rule'].get('on', True) and row['definition']['rule'].get('lines')
        return row if on and (row['ends_on'] is None or str(row['ends_on']) > str(self.day)) else None

    def overlapping(self):
        """The sources that apply on a date another version of the family applies too."""
        rows = [*([self.live] if self.live else []), *self.sources.values()]
        def dates(row):
            return row['starts_on'], row['ends_on']
        return {ident: row for ident, row in self.sources.items()
                if any(other is not row and family.periods_overlap(dates(row), dates(other)) for other in rows)}

    def ordered(self, idents):
        """One order for the preview and the proposal, so both join the same lines."""
        return sorted(idents, key=lambda ident: (str(self.sources[ident]['starts_on']), self.sources[ident]['name'], ident))

    def lines_of(self, ident):
        """This source's catalogue lines; one that cannot be taken over is marked with its reason."""
        if ident in self.blocked:
            return None
        try:
            return family.source_lines(self.sources[ident], self.entry_id, self.version, self.week_start)
        except Kept as error:
            self.blocked[ident] = error.code
        except (ValueError, KeyError):
            self.blocked[ident] = 'invalid_rule_settings'
        return None

    def combined(self, idents):
        """(lines, notes) of the one version that takes the place of these sources."""
        rule = {**(self.live['definition']['rule'] if self.live else {}), 'kind': 'catalogue', 'id': self.entry_id,
                'catalogue_version': self.version}
        # Lines that have no number from today on limit nothing: they never stand in the way of the rules that come in.
        lines, notes = [] if lacks_number(rule, self.day) else rule.get('lines') or [], []
        for ident in idents:
            added = self.lines_of(ident)
            if added is None:
                continue
            lines, found = family.combine({**rule, 'lines': lines}, added)
            notes += [{**note, 'policy_id': ident, 'message': NOTES[note['kind']].format(name=self.sources[ident]['name'])}
                      for note in found]
        return lines, notes

    def view(self, row, status='active'):
        code = self.blocked.get(row['id'])
        rota = self.rotas.get(self.stored.get(row['id'], row)['definition'].get('workspace_id'))
        source = 'rota_only' if rota else 'legacy' if row['id'] in self.sources else 'catalogue'
        rule = row['definition']['rule']
        lines = (len(rule.get('lines') or []) if rule['kind'] == 'catalogue' else
                 len(row['definition'].get('per_person') or []) + int(not row['definition'].get('listed_only')))
        return {'policy_id': row['id'], 'revision': row['revision'], 'name': row['name'], 'kind': row['kind'],
                'source': source, 'workspace_id': rota and rota['id'], 'workspace_name': rota and rota['name'],
                'status': status, 'effective_from': row['starts_on'], 'effective_to': row['ends_on'], 'lines': lines,
                'safety': s.safety_rule(row['definition']), 'reason_code': code,
                'reason': s.RULE_MIGRATION_REASONS[code] if code else None}


def _shown(rule, line):
    return {**line, **workload_fields({**rule, 'settings': {}}, line)}


def replacements(found, idents, rule):
    """Each rule that goes, with what it says on the dates it applies and what `rule` says there instead."""
    return [{'policy': found.view(found.sources[ident]), 'lines': [
        {'was': _shown(rule, line), 'now': [_shown(rule, new) for new in family.in_its_place(rule, line)]}
        for line in found.lines_of(ident) or []]} for ident in found.ordered(idents)]


def as_department_rules(db, actor, rows):
    """Rules about to be replaced by a department version, a rota-only one as what it is there: a rule on its rota's
    dates. One whose rota cannot be read stays as it is, so nothing counts as keeping it."""
    named = {row['definition']['workspace_id'] for row in rows if row['definition'].get('workspace_id')}
    rotas = {rota.id: record(rota, exclude=('return_note',)) for rota in db.scalars(select(m.Workspace).where(
        m.Workspace.department_id == actor.department_id, m.Workspace.id.in_(named)))} if named else {}
    return [family.as_applied(row, rotas[rota]) if (rota := row['definition'].get('workspace_id')) in rotas else row for row in rows]


def proposed_family(db, actor, proposal, activating=()):
    """The family a catalogue proposal joins, read as if the proposal were not waiting."""
    rule = proposal.definition['rule']
    return Family(db, actor, rule['id'], rule.get('catalogue_version', 1), independence.today(db, actor.department_id),
                  proposal=proposal, activating=activating)


def remaining(found, proposal):
    """The versions that would still apply beside this proposal once it is approved."""
    dates, merged = (proposal.starts_on, proposal.ends_on), set(proposal.definition.get('merged_ids') or ())
    return [found.sources[ident] for ident in found.ordered(found.sources) if ident not in merged
            and family.periods_overlap(dates, (found.sources[ident]['starts_on'], found.sources[ident]['ends_on']))]


def captured(found, proposal):
    """What a consolidation is approved against, kept with the proposal's first history version: every version it
    replaces and every other one that would stay beside it, each at its revision and on the dates it really applies. A
    replaced version that can no longer be taken over is left out. The rules of private rotas are too: whoever proposes
    or approves reads the same."""
    def state(row):
        return {'id': row['id'], 'revision': row['revision'], 'starts_on': str(row['starts_on']),
                'ends_on': row['ends_on'] and str(row['ends_on']), 'week_start': found.week_start}
    versions = {ident: row for ident, row in found.sources.items() if ident not in found.blocked}
    if found.current:
        versions[found.current['id']] = found.current
    return {'sources': [state(versions[ident]) for ident in proposal.definition['merged_ids'] if ident in versions],
            'beside': [state(row) for row in remaining(found, proposal)
                       if found.stored[row['id']]['definition'].get('workspace_id') in {None, *found.shared}]}


def consolidation_of(db, actor, policy):
    """What this version was proposed to replace (`captured`), or None: it consolidates nothing."""
    from .common import history_version
    first = history_version(db, actor, 'policy', policy.id, 1)
    return first.snapshot.get('consolidation') if first else None


def require_as_proposed(db, actor, proposal, activating=()):
    """Approve a consolidation only against the versions it was proposed for: one that changed (or whose rota did) may
    need other lines, and one that came since would apply beside it. `activating`: the rules approved with it. False:
    the proposal consolidates nothing (a reviewed grouping of the first catalogue does not either)."""
    before = consolidation_of(db, actor, proposal)
    if before is None:
        return False
    found = proposed_family(db, actor, proposal, activating)
    now = captured(found, proposal)
    stale = [ident for ident in proposal.definition['merged_ids']
             if not any(state['id'] == ident and state in now['sources'] for state in before['sources'])]
    names = dict(db.execute(select(m.Policy.id, m.Policy.name).where(
        m.Policy.department_id == actor.department_id, m.Policy.id.in_(stale))).all()) if stale else {}
    require(not stale, 'STALE_REVISION', 'Changed since this version was proposed: ' + '; '.join(
        f'“{names.get(ident, "a rule")}”' + (f' ({s.RULE_MIGRATION_REASONS[found.blocked[ident]]})' if ident in found.blocked else '')
        for ident in stale) + '. Decline this proposal and combine the rules again', 409, {'policy_ids': stale})
    added = [found.sources[state['id']] for state in now['beside'] if state not in before['beside']]
    require(not added, 'CONSOLIDATION_CONFLICT', 'Now also applies on the same dates: ' + ', '.join(f'“{row["name"]}”' for row in added)
            + '. Decline this proposal and combine the rules again', 409, {'versions': [found.view(row) for row in added]})
    return True


def require_all_back(db, actor, policy, missing, members):
    """Retiring a consolidation (its Undo too) brings back every rule it replaced, or changes nothing: some of them
    alone would leave dates nobody rules. `missing`: those that cannot come back as they were retired."""
    if not missing or consolidation_of(db, actor, policy) is None:
        return
    names = sorted(f'“{members[ident].name}”' for ident in missing if ident in members)
    hidden = len(missing) - len(names)
    names += ['a rule that is no longer shared' if hidden == 1 else f'{hidden} rules that are no longer shared'] if hidden else []
    require(False, 'STALE_REVISION', f'Changed since “{policy.name}” replaced it: ' + ', '.join(names) + '. Nothing was changed, '
            'because the rules it replaced come back together or not at all. Propose the rules you need, or retire it as ended '
            '(bringing nothing back)', 409, {'policy_ids': sorted(missing)})


def conflicts(db, actor, catalogue_id, version=1, day=None):
    """The versions of this family that apply on the same dates, and the catalogue version that would replace them all.
    Read as the actor: another planner's private rota, and its rules, are never named."""
    require_catalogue_read(actor, 'policies')
    require(catalogue_entry(catalogue_id, version) is not None, 'NOT_FOUND', 'Not a rule in the catalogue', 404)
    day = day or independence.today(db, actor.department_id)
    found = Family(db, actor, catalogue_id, version, day)
    overlapping = found.overlapping()
    waiting = db.get(m.Policy, found.waiting['id']) if found.waiting and can_read_rules(actor) else None
    replaces = []
    if waiting:
        taken = proposed_family(db, actor, waiting)
        replaces = replacements(taken, [ident for ident in waiting.definition.get('merged_ids') or () if ident in taken.sources],
                                waiting.definition['rule'])
    result = {'catalogue_id': catalogue_id, 'catalogue_version': found.version, 'day': day, 'versions': [], 'resolution': None,
              'replaces': replaces}
    if not overlapping:
        return result
    order = found.ordered(overlapping)
    lines, notes = found.combined(order)
    before = {line['id']: line for line in found.current['definition']['rule'].get('lines') or []} if found.current else {}
    rule = {**(found.live['definition']['rule'] if found.live else {}), 'kind': 'catalogue', 'id': catalogue_id,
            'catalogue_version': found.version, 'lines': lines}
    ready = [ident for ident in order if ident not in found.blocked]
    reason = (s.RULE_MIGRATION_REASONS['pending_catalogue_proposal'] if found.waiting else
              found.needs_conversion if found.needs_conversion else
              'none of these rules can be taken over as they are' if not ready else
              next((note['message'] for note in notes if note['kind'] == 'same_line'), None))
    kept = {line['id'] for line in lines}
    result['versions'] = [*([found.view(found.live)] if found.live else []),
                          *([found.view(found.waiting, 'proposed')] if waiting else []),
                          *(found.view(overlapping[ident]) for ident in order)]
    result['resolution'] = {
        'action': 'consolidate', 'supported': reason is None, 'reason': reason, 'catalogue_version': found.version,
        'expected_policy_id': found.current and found.current['id'], 'expected_revision': found.current and found.current['revision'],
        'consolidates': [{'id': ident, 'revision': overlapping[ident]['revision']} for ident in ready],
        'changed_lines': [_shown(rule, line) for line in lines if before.get(line['id']) != line],
        'removed_line_ids': [ident for ident in before if ident not in kept], 'notes': notes}
    if not waiting:
        result['replaces'] = replacements(found, ready, rule)
    return result


def consolidation(db, actor, value, *, suggest):
    """(sources, lines) of a proposal's `consolidates`: each one of this family, in force and as the caller read it.
    `suggest`: also the lines that take their place, as `conflicts` shows them."""
    from .common import expected, scoped
    require(value.on, 'CONSOLIDATION_OFF', 'Turn the rule on to take over other rules, or they would stop applying', 422)
    require(len({ref.id for ref in value.consolidates}) == len(value.consolidates), 'DUPLICATE_POLICY', 'Select each rule once', 422)
    for ref in value.consolidates:
        expected(scoped(db, m.Policy, ref.id, actor), ref.revision)
    found = Family(db, actor, value.catalogue_id, value.catalogue_version, independence.today(db, actor.department_id))
    chosen = [ref.id for ref in value.consolidates]
    refused = [ident for ident in chosen if ident not in found.sources]
    require(not refused, 'CONSOLIDATION_UNSUPPORTED', 'Only rules of the same family that are still in force can be taken over; '
            'reload and try again', 409, {'policy_ids': refused})
    chosen = found.ordered(chosen)
    lines, notes = found.combined(chosen) if suggest else ([], [])
    refused = [ident for ident in chosen if ident in found.blocked]
    require(not refused, 'CONSOLIDATION_UNSUPPORTED', 'These rules cannot be taken over as they are: ' + '; '.join(
            f'“{found.sources[ident]["name"]}”: {s.RULE_MIGRATION_REASONS[found.blocked[ident]]}' for ident in refused), 409,
            {'versions': [found.view(found.sources[ident]) for ident in refused]})
    clash = [note for note in notes if note['kind'] == 'same_line']
    require(not clash, 'DUPLICATE_LINES', clash[0]['message'] if clash else '', 422, {'notes': clash})
    return [found.sources[ident] for ident in chosen], lines


def require_safety_kept(db, actor, current, superseded, proposal):
    """A consolidation carries every mandatory safety number at least as strictly, on every date from today. Weakening
    one is a change of its own, never a side effect of joining rules."""
    from .scoring_defaults import seeded_rows
    before = [*seeded_rows(db, [record(current)] if current else []), *superseded]
    after = [{**record(proposal), 'id': family.ROW_ID, 'status': 'active', 'active': True}]
    day = independence.today(db, actor.department_id).isoformat()
    weaker = [row for row in before if weakens_safety_rules([{**row, 'status': 'active', 'active': True}], after, from_day=day)]
    require(not weaker, 'CONSOLIDATION_WEAKENS_SAFETY', 'These lines would weaken a mandatory safety rule: '
            + ', '.join(f'“{row["name"]}”' for row in weaker) + '. Keep its numbers at least as strict on all its dates', 422,
            {'policy_ids': [row['id'] for row in weaker]})
