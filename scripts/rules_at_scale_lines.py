"""Every kind of rule line for the synthetic department of `scripts/seed_rules_at_scale.py`.

`variants` walks the rule catalogue: each number at each strength it allows, and each setting away from its default.
Each variant takes the next who, where and when shape in turn, so all shapes meet all rules. `special` adds the awkward
cases by hand: exceptions inside exceptions, contradictions, duplicates, ended and future lines.
"""
from itertools import count
import uuid

from packages.contracts.rule_catalogue import V2_CATALOGUE_BY_ID
from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS

LONG_NOTE = 'A long note. ' * 38


def where_is(field, *values, op='any', **more):
    return {'field': field, 'op': op, 'values': list(values), **more}


def typed(field, op, value=None):
    return {'field': field, 'op': op, **({} if value is None else {'value': value})}


def tree(*conditions, match='all', **more):
    return {'match': match, 'conditions': list(conditions), **more}


def relative(token, n=None):
    return {'kind': 'relative', 'token': token, **({'n': n} if n else {})}


class Lines:
    def __init__(self, seeder):
        ids = seeder.ids
        self.seeder, self.size = seeder, seeder.size
        self.rank, self.skill, self.type = ids['ranks'], ids['skills'], {}
        self.people = ids['people']
        self.services = list(ids['services'].values())
        for row in seeder.types:
            self.type.setdefault(row['base'], []).append(row['id'])
        self.sites, self.floors, self.rooms = (list(ids[k].values()) for k in ('sites', 'floors', 'rooms'))
        self.programmes, self.cohorts = list(ids['programmes'].values()), list(ids['cohorts'].values())
        self.rotations, self.holidays = list(ids['rotation_types'].values()), ids['date_sets']['Public holidays']
        self.out, self.keys, self.turn = {entry: [] for entry in V2_CATALOGUE_BY_ID}, count(), count()

    def add(self, entry, about, numbers, *, kind=None, settings=None, **scope):
        key = str(uuid.uuid5(uuid.NAMESPACE_URL, f'rules-at-scale:{self.size}:line:{next(self.keys)}'))
        line = {'id': key, 'note': about, 'numbers': {
            name: {'value': value, 'level': level} for name, (value, level) in numbers.items()},
            **{name: value for name, value in scope.items() if value is not None}}
        if kind:
            line['settings'] = {kind: settings or {}}
        self.out[entry].append({'about': about, 'line': line})
        return line

    # -- shapes ----------------------------------------------------------------------------------------------------
    def who_shapes(self):
        rank, person = self.rank, self.people
        return [
            ('everyone', None),
            ('two ranks', tree(where_is('category_ids', rank['Consultant'], rank['Specialist']))),
            ('one named person', tree(where_is('person_ids', person[2]))),
            ('any of two tags', tree(where_is('tags', 'locum', 'part-time'))),
            ('both skills', tree(where_is('capability_ids', self.skill['Supervisor'], self.skill['Team leader'], op='all'))),
            ('everyone except two ranks', tree(where_is('category_ids', rank['Fellow'], rank['X'], op='none'))),
            ('a programme', tree(where_is('programme_ids', self.programmes[0]))),
            ('a rotation type', tree(where_is('rotation_type_ids', self.rotations[0]))),
            ('a cohort', tree(where_is('cohort_ids', self.cohorts[1]))),
            ('can work at two clinics', tree(where_is('eligible_service_ids', *self.services[:2]))),
            ('one group or another', tree(where_is('category_ids', rank['Resident']), where_is('tags', 'mentor'), match='any')),
            ('a group inside a group, minus people', tree(
                tree(where_is('category_ids', rank['Consultant']), where_is('tags', 'é'), match='any'),
                where_is('person_ids', *person[3:6], op='none'))),
            ('people without a tag', tree(typed('tags', 'empty'))),
            ('is not one rank', tree(typed('category_ids', 'is_not', rank['Technician']))),
            ('ten named people', tree(where_is('person_ids', *person[6:16]))),
            ('one tag with markup', tree(where_is('tags', '<i>vip</i>'))),
        ]

    def where_shapes(self):
        types = self.type
        return [
            ('everywhere', None),
            ('one clinic', tree(where_is('service_ids', self.services[0]))),
            ('a site and all inside it', tree(where_is('location_ids', self.sites[0]))),
            ('three duty types', tree(where_is('assignment_type_ids', *types['Morning clinic'][:1], *types['Early round'][:1],
                                               *types['Evening list'][:1]))),
            ('every clinic but two', tree(where_is('service_ids', *self.services[1:3], op='none'))),
            ('a floor or a clinic', tree(where_is('location_ids', self.floors[1]), where_is('service_ids', self.services[2]), match='any')),
            ('a week of dates', tree(typed('date', 'between', ['2027-01-04', '2027-01-10']))),
            ('one named holiday', tree(where_is('date_set_ids', self.holidays, entry_names=['New year']))),
            ('not on holidays', tree(where_is('date_set_ids', self.holidays, op='none'))),
            ('the duty week', tree(typed('date', 'within', relative('duty_week')))),
            ('within 3 days after the duty', tree(typed('date', 'within', relative('days_after_duty', 3)))),
            ('one room with a very long name', tree(where_is('location_ids', self.rooms[1]))),
            ('usual assignees', tree(where_is('usual_assignee_ids', self.people[0], self.people[1]))),
            ('from a date on', tree(typed('date', 'on_or_after', '2027-01-18'))),
        ]

    WHEN = [('', {}), ('', {}), ('at weekends', {'weekdays': [5, 6]}), ('on Mondays', {'weekdays': [0]}),
            ('mornings', {'start_time': '08:00', 'end_time': '12:00'}), ('overnight', {'start_time': '20:00', 'end_time': '08:00'}),
            ('weekday afternoons', {'weekdays': [0, 1, 2, 3, 4], 'start_time': '13:00', 'end_time': '18:00'}),
            ('until February', {'ends_on': '2027-02-01'}), ('', {}), ('Friday nights', {'weekdays': [4], 'start_time': '22:00', 'end_time': '06:00'})]

    def vary(self, entry, about, numbers, **options):
        """One variant with the next who, where and when. The turns have different lengths, so combinations keep changing."""
        turn = next(self.turn)
        if self.size == 'small' and turn % 4 and self.out[entry]:
            return  # every kind of rule, but only some of its variants
        who, where = self.who_shapes(), self.where_shapes()
        (who_name, person), (where_name, place), (when_name, when) = (
            who[turn % len(who)], where[turn % len(where)], self.WHEN[(turn * 3) % len(self.WHEN)])
        scope = {**({} if options.pop('plain_who', False) else {'who': person}),
                 **({} if options.pop('plain_where', False) else {'where': place}),
                 **({} if options.pop('plain_when', False) else when), **options}
        self.add(entry, ' · '.join(filter(None, [about, who_name, where_name, when_name])), numbers, **scope)

    # -- the catalogue ---------------------------------------------------------------------------------------------
    def strengths(self, entry, key, *, skip_mandatory=False):
        """The strengths this number may take; safety numbers are always mandatory."""
        slots = V2_CATALOGUE_BY_ID[entry]['numbers'][key]
        for level in V2_CATALOGUE_BY_ID[entry]['levels']:
            advisory_only = all(slot['advisory'] for slot in slots)
            safety = slots[0]['kind'] in ALWAYS_MANDATORY_KINDS and not slots[0]['advisory']
            if level == 'mandatory' and (advisory_only or skip_mandatory) or level != 'mandatory' and safety:
                continue
            yield level

    def each_strength(self, entry, key, value, about, **options):
        for level in self.strengths(entry, key):
            self.vary(entry, f'{about} ({level})', {key: (value, level)}, **options)

    def variants(self, step):
        types, rank, person = self.type, self.rank, self.people
        nights, teaching = types['Night on-call'], types['Teaching clinic']
        seniors = tree(where_is('category_ids', rank['Senior consultant'], rank['Consultant'], rank['Specialist']))
        trainees = tree(where_is('category_ids', rank['Fellow'], rank['Resident']))
        at_teaching = tree(where_is('assignment_type_ids', *teaching))
        must = 'mandatory'

        # Staffing on a session
        lead = 'team_lead_requirement'
        self.add('team_leads', 'one lead at teaching', {'min': (1, must), 'max': (1, must)}, who=seniors, where=at_teaching,
                 kind=lead, settings={'continuity': 'whole_duty'})
        self.add('team_leads', 'continuous lead, first eligible group', {'min': (1, must)}, who=seniors, where=tree(
            where_is('assignment_type_ids', *teaching[-1:])), kind=lead, settings={'continuity': 'continuous', 'selection_order': [
                tree(where_is('category_ids', rank['Consultant'])), tree(where_is('category_ids', rank['Specialist']))]})
        self.add('team_leads', 'leads across concurrent duties', {'max': (4 + step, must)}, where=tree(
            where_is('service_ids', self.services[step])), kind=lead, settings={'count_scope': 'concurrent_duties'}, weekdays=[step])
        for n, days in enumerate((0, 1)):
            outgoing, incoming = (('Night on-call', '20:00'), ('Early round', '06:30')) if days else (
                ('Early round', '06:30'), ('Day on-call', '08:00'))
            self.add('handover_overlap', f'handover {outgoing[0]} to {incoming[0]}', {'min': (15 + 5 * step, must)},
                     kind='handover_overlap', settings={'service_id': self.services[(n + step) % len(self.services)],
                        'from_type_id': types[outgoing[0]][0], 'from_start': outgoing[1], 'from_days_before': days,
                        'to_type_id': types[incoming[0]][0], 'to_start': incoming[1]}, who=None if n else seniors)
        cover, most = 'minimum_cover', 'maximum_participants'
        self.vary('people_per_session', 'at least one', {'min': (1, must)}, plain_who=True)
        self.vary('people_per_session', 'at most six', {'max': (6, must)}, plain_who=True)
        self.each_strength('people_per_session', 'target', 2, 'aim for two')
        self.vary('people_per_session', 'exactly two', {'min': (2, must), 'max': (2, must)}, plain_who=True, plain_where=True,
                  where=tree(where_is('assignment_type_ids', *types['Weekend round'][:1])))
        self.vary('people_per_session', 'between one and four, aim for two', {'min': (1, must), 'target': (2, 'low'), 'max': (4, must)},
                  plain_who=True)
        self.add('people_per_session', 'nobody of this rank (zero)', {'max': (0, must)}, who=tree(where_is('category_ids', rank['X'])),
                 where=tree(where_is('assignment_type_ids', *nights)))
        self.add('people_per_session', 'pooled over a clinic', {'min': (1, must)}, kind=cover, settings={'aggregation': 'service_group'},
                 where=tree(where_is('service_ids', self.services[step])), weekdays=[step])
        self.vary('people_per_session', 'most for a whole clinic', {'max': (40, must)}, kind=most, settings={'aggregation': 'service'},
                  plain_who=True)
        self.vary('people_per_session', 'extra places for trainees', {'max': (3, must)}, kind=most, plain_who=True, settings={
            'overflow_maximum': 2, 'overflow_category_ids': [rank['Resident']]})
        self.vary('people_per_session', 'credit when others are there', {'min': (1, must)}, kind=cover, plain_who=True, settings={
            'credit_conditions': trainees, 'credit_minimum_others': 1})
        self.vary('people_per_session', 'first group available each week', {'min': (1, must)}, kind=cover, plain_who=True, settings={
            'selection_order': [seniors, trainees], 'selection_period': 'week'})
        self.add('people_per_session', 'preferred mixes of people', {'apply': (None, 'medium')}, where=at_teaching,
                 kind='staffing_combinations', settings={'groups': [seniors, trainees], 'combinations': [[1, 2], [1, 1], [2, 0]]})
        limit = 'supervision_limit'
        self.vary('supervision', 'at most two trainees', {'max': (2, must)}, plain_where=True)
        self.vary('supervision', 'extra place for one rank', {'max': (1, must)}, kind=limit, plain_where=True, settings={
            'trainee_category_ids': [rank['Resident'], rank['Fellow']], 'overflow_maximum': 1, 'overflow_category_ids': [rank['Fellow']]})
        self.add('supervision', 'may not supervise (zero)', {'max': (0, must)}, who=tree(where_is('person_ids', person[7])))
        self.add('supervision', 'only these trainee ranks', {'apply': (None, must)}, kind=limit, where=at_teaching, settings={
            'trainee_category_ids': [rank['Resident'], rank['Fellow']]})
        spread = 'spread_evenly'
        self.each_strength('spread_evenly', 'max', 1, 'level')
        self.vary('spread_evenly', 'gap of two over the week', {'max': (2, 'high')}, kind=spread, settings={
            'mode': 'maximum_gap', 'within': 'calendar_week'})
        self.vary('spread_evenly', 'no gap at all (zero)', {'max': (0, 'low')})
        same = 'supervision_continuity'
        self.each_strength('supervision_continuity', 'min', 2, 'same supervisor')
        self.vary('supervision_continuity', 'any senior, unchained', {'min': (1, 'medium')}, kind=same, settings={
            'period_days': 14, 'same_supervisor': False, 'chain_rotations': False, 'supervisor_conditions': seniors})
        closing = 'absence_closure'
        for about, values in (('may close', {'allow_closure': True}), ('never close', {'allow_closure': False}),
                              ('close by itself', {'allow_closure': True, 'auto_close': True}),
                              ('still counted', {'exclude_from_workload_targets': False}),
                              ('close despite cover', {'block_when_mandatory_cover_affected': False})):
            self.vary('absence_closure', about, {'apply': (None, must)}, kind=closing, settings=values, plain_who=True)

        # Workload over time
        def load(about, numbers, measure, kind_of_period, **more):
            settings = more.pop('block', None)
            period = {'kind': kind_of_period, **more.pop('period', {})}
            self.vary('workload_limit', about, numbers, measure=measure, period=period, **more,
                      **({'kind': 'block_quota', 'settings': settings} if settings else {}))
        for level in ('mandatory', 'critical', 'high', 'medium', 'low'):
            load(f'duties each week ({level})', {'max': (5 + step, level)}, 'duties', 'calendar_week')
        load('duties each day', {'max': (2, must)}, 'duties', 'day')
        load('duties in 10 rolling days', {'max': (8, 'high')}, 'duties', 'rolling', period={'days': 10})
        load('hours each week', {'max': (48, must)}, 'scheduled_hours', 'calendar_week')
        load('hours each day', {'max': (13, must)}, 'scheduled_hours', 'day')
        load('hours in 14 rolling days', {'max': (90, 'critical')}, 'scheduled_hours', 'rolling', period={'days': 14})
        for level in ('mandatory', 'medium'):
            load(f'duties each month at least ({level})', {'min': (2, level)}, 'duties', 'calendar_month')
        load('duties each month, a range with a target', {'min': (1, 'low'), 'target': (12, 'medium'), 'max': (20, 'high')},
             'duties', 'calendar_month')
        load('exactly the same number', {'min': (4, 'low'), 'max': (4, 'low')}, 'duties', 'calendar_week')
        load('no lead turns (zero)', {'max': (0, 'medium')}, 'lead_turns', 'calendar_month')
        for metric, value in (('session_units', 9), ('reserved_hours', 50), ('workload_credit', 60), ('training_credit', 20),
                              ('lead_turns', 6), ('weekends', 3)):
            load(f'{metric} each month', {'max': (value, 'medium')}, metric, 'calendar_month')
        load('28-day blocks from a date', {'target': (14, 'high')}, 'duties', 'fixed', period={
            'days': 28, 'anchor_on': '2026-12-28', 'prorate_partial_windows': True, 'starts_on': '2026-12-01', 'ends_on': '2027-03-01'})
        load('one block with dates', {'min': (1, 'medium'), 'max': (60, 'medium')}, 'duties', 'block', period={
            'starts_on': '2027-01-01', 'ends_on': '2027-04-01'})
        load('repeats every month without end', {'max': (18, 'low')}, 'duties', 'calendar_month', period={
            'starts_on': '2026-12-01', 'repeat': True})
        load('without overtime, trainees only', {'max': (22, 'medium')}, 'duties', 'calendar_month', block={
            'overtime': 'exclude', 'participation': ['trainee'], 'rounding': 'up'})
        load('overtime only', {'max': (3, 'medium')}, 'duties', 'calendar_month', block={'overtime': 'only'})
        load('exact regular workload', {'min': (3, must), 'max': (3, must)}, 'duties', 'calendar_week', plain_who=True,
             who=tree(where_is('person_ids', person[-1])), block={'workload_mode': 'exact', 'overtime': 'exclude', 'proration_bounds': 'none'})
        self.vary('workload_limit', 'per supervisor each week', {'max': (4, 'medium')}, kind='max_duties', settings={
            'window': 'week', 'group_by': 'supervisor', 'include_overtime': False})
        self.vary('workload_limit', 'per weekday each week', {'max': (2, 'medium')}, kind='max_duties', settings={
            'window': 'week', 'group_by': 'weekday'})
        self.add('workload_limit', 'no nights for these people', {'apply': (None, must)}, mode='no_duties',
                 who=tree(where_is('tags', 'night-averse'), where_is('category_ids', rank['Senior consultant']), match='all'),
                 where=tree(where_is('assignment_type_ids', *nights)))
        self.add('workload_limit', 'protected teaching, Wednesday afternoon', {'apply': (None, must)}, mode='no_duties',
                 who=tree(where_is('programme_ids', self.programmes[step % 4])), weekdays=[2], start_time='13:00', end_time='17:00',
                 starts_on='2027-01-01')
        self.add('workload_limit', 'nothing overnight', {'apply': (None, must)}, mode='no_duties',
                 who=tree(where_is('person_ids', person[9 + step])), start_time='22:00', end_time='06:00', starts_on='2027-01-01')
        self.add('workload_limit', 'nothing the days before leave', {'apply': (None, must)}, kind='restriction', settings={
            'leave_buffer_days': 1}, who=tree(where_is('person_ids', person[12 + step])), starts_on='2027-01-01')

        # Work pattern
        self.each_strength('days_in_a_row', 'max', 6, 'days in a row')
        self.vary('days_in_a_row', 'at least two together', {'min': (2, 'low')})
        self.vary('days_in_a_row', 'two extra for overtime', {'max': (5, 'high')}, kind='max_consecutive_days', settings={
            'overtime_extension_days': 2})
        self.vary('days_in_a_row', 'without overtime', {'max': (5, 'medium')}, kind='max_consecutive_days', settings={'include_overtime': False})
        self.each_strength('days_off_together', 'min', 2, 'days off together')
        self.each_strength('weekends_in_a_row', 'max', 2, 'weekends in a row')
        weekend = {'weekend_start': 5, 'weekend_days': 2}
        self.vary('weekends_in_a_row', 'Saturday and Sunday, overtime only', {'max': (1, 'medium')}, kind='max_consecutive_weekends',
                  settings={**weekend, 'overtime_only': True})
        self.each_strength('weekend_shape', 'apply', None, 'whole weekends')
        self.vary('weekend_shape', 'same duties on three days', {'apply': (None, 'high')}, kind='weekend_shape', settings={
            'shape': 'identical_types', 'weekend_start': 4, 'weekend_days': 3})
        order = [types['Early round'][0], types['Afternoon clinic'][0], nights[0]]
        chain = 'shift_succession'
        self.each_strength('shift_order', 'apply', None, 'early, late, night', kind=chain, settings={'type_order': order})
        self.each_strength('duty_spacing', 'min', 11, 'rest')
        self.vary('duty_spacing', 'half an hour of rest', {'min': (0.5, must)})
        self.vary('duty_spacing', 'no early round after a night', {'apply': (None, must)}, kind='forbidden_transition', settings={
            'from_type_ids': nights[:1], 'to_type_ids': types['Early round'][:1]})
        self.vary('duty_spacing', 'keep the later duty, overtime only', {'apply': (None, must)}, kind='forbidden_transition', settings={
            'from_type_ids': types['Day on-call'][:1], 'to_type_ids': nights[:1], 'protected_side': 'later', 'overtime_only': True})
        for level in ('critical', 'high', 'medium', 'low'):
            self.vary('duty_spacing', f'avoid a night within three days ({level})', {'apply': (None, level)}, kind=chain, settings={
                'from_type_ids': nights[:1], 'to_type_ids': nights[:1], 'within_days': 3})
        self.vary('consecutive_duty_days', 'nights in a row', {'max': (3, must)}, kind='max_consecutive_duty_days', settings={
            'assignment_type_ids': nights}, plain_where=True)
        self.vary('rest_after_duty_run', 'rest after two nights', {'min': (24, must)}, kind='rest_after_duty_run', settings={
            'assignment_type_ids': nights, 'run_days': 2}, plain_where=True)
        self.each_strength('rest_after_series', 'apply', None, 'days off after nights', kind=chain, settings={
            'from_type_ids': nights, 'series_length': 3, 'rest_days': 3})
        self.each_strength('travel_between_places', 'min', 30, 'travel time', kind='travel_buffer', settings={
            'from_location_id': self.sites[0], 'to_location_id': self.sites[1]})
        self.vary('travel_between_places', 'between two rooms', {'min': (90, 'high')}, kind='travel_buffer', settings={
            'from_location_id': self.rooms[0], 'to_location_id': self.rooms[1]})
        for mode, level in (('together', 'day'), ('apart', 'day'), ('together', 'session'), ('apart', 'session')):
            at = 16 + 3 * step + (level == 'session') * 2
            self.vary('together_apart', f'{mode}, same {level}', {'apply': (None, 'medium')}, plain_who=True, kind='together_apart',
                      settings={'mode': mode, 'level': level, 'person_ids': person[at:at + 2 + step]})
        for level in ('critical', 'high', 'low'):
            self.vary('together_apart', f'apart ({level})', {'apply': (None, level)}, plain_who=True, kind='together_apart',
                      settings={'mode': 'apart', 'person_ids': person[24 + step:26 + step]})
        turns = 'duty_alternation'
        self.each_strength('duty_alternation', 'apply', None, 'take turns')
        self.vary('duty_alternation', 'lead turns by session from a date', {'apply': (None, 'medium')}, kind=turns, settings={
            'alternation_unit': 'session', 'sequence_starts_on': '2027-01-01', 'tolerance_percent': 12.5, 'tolerance_units': 1,
            'lead_only': True, 'priority_groups': [tree(where_is('tags', 'mentor')), seniors]})
        starter = tree(where_is('tags', 'new starter'))
        self.vary('companion_cover', 'someone with a new starter', {'min': (1, must)}, kind=cover, settings={'when_conditions': starter})
        self.each_strength('companion_cover', 'target', 2, 'two with a named person', kind=cover, settings={'when_person_ids': person[:2]})
        self.vary('companion_cover', 'one for each supervisor', {'min': (1, must)}, kind=cover, settings={
            'when_conditions': seniors, 'companion_count': 'supervisor'})

        # Preferences and fairness
        pick = 'allocation_preference'
        self.each_strength('allocation_order', 'session_priority', 10 + step, 'fill first', plain_who=True)
        self.vary('allocation_order', 'fill last (below zero)', {'session_priority': (-5, 'low')}, plain_who=True)
        self.vary('allocation_order', 'REFUSE strict weekly round', {'session_priority': (20, must)}, plain_who=True, kind=pick, settings={
            'strict_weekly_group': 1 + step, 'order_scope': 'department'})
        self.vary('allocation_order', 'REFUSE second trainee place', {'session_priority': (3, 'medium')}, plain_who=True, kind=pick, settings={
            'trainee_place': 2, 'count': 'distinct_trainees'})
        self.each_strength('preferences', 'priority', 4, 'prefers')
        self.vary('preferences', 'rather not (below zero)', {'priority': (-3, 'medium')})
        self.vary('preferences', 'as lead', {'lead_priority': (2, 'medium')})
        self.vary('preferences', 'with a named supervisor', {'priority': (2, 'medium')}, kind=pick, settings={
            'supervisor_ids': person[:2], 'balance_by': 'supervisor_group', 'balance_weight': 0.5})
        self.vary('preferences', 'with their mentor, balanced', {'priority': (1, 'low')}, kind=pick, settings={
            'supervisor_relationship': 'mentor', 'balance_by': 'duties', 'balance_window': 'rolling', 'balance_window_days': 14,
            'overtime_priority': 5})
        self.vary('preferences', 'physical and virtual share', {'priority': (1, 'medium')}, kind=pick, settings={
            'balance_by': 'service_mode', 'balance_target_mode': 'physical', 'balance_target_share': 0.7, 'balance_window': 'rota'})
        goal = 'balance_goal'

        def share(about, level='medium', amount=None, **settings):
            self.vary('fair_share', about, {'apply': (None, level)} if amount is None else {'target': (amount, level)}, kind=goal,
                      settings=settings)
        for level in ('critical', 'high', 'medium', 'low', 'off'):
            share(f'duties ({level})', level, metric='duties')
        share('nights over a quarter', metric='duties', period='quarter', assignment_type_ids=nights[:3], tolerance_percent=0, tolerance_units=2)
        share('hours this rota, pooled', metric='hours', period='rota', comparison='pooled')
        share('session units each month', metric='session_units', period='month', share_adjustment={'mode': 'percent', 'value': 80})
        share('weekends over 90 days', metric='weekends', period='rolling', period_days=90, weekend_start=5)
        share('offered overtime duties', metric='overtime_duties', period='quarter', share_by='offered')
        share('overtime hours each year', metric='overtime_hours', period='year', aim='max_min')
        share('lead turns, fewest first', metric='lead_turns', aim='least_used_lead', alternation_unit='day', sequence_starts_on='2027-01-01')
        share('supervision', metric='supervision', share_by='supervisable_sessions')
        share('each trainee with each senior', amount=1, metric='pair_exposure', aim='min_per_pair', partners=seniors, pairing='supervised')
        share('at most three of the same pair', amount=3, metric='pair_exposure', aim='target', distribution='pair_limit', partners=seniors,
              distribution_period='rota')
        share('a target each', amount=14, metric='duties', aim='target', period='month', person_amounts={person[4]: 8, person[5]: 0})
        share('half of duties at two clinics', metric='duties', distribution='share', target_share=0.4,
              within=tree(where_is('service_ids', *self.services[:2])))
        share('level from week to week', metric='duties', distribution='period_spread')
        share('workload of this rota', metric='workload', aim='workload_spread')
        share('since a date', metric='duties', period='since', starts_on='2026-06-01')
        share('custom dates, not fixed staff', metric='duties', period='custom', starts_on='2026-10-01', ends_on='2027-04-01',
              exclude_fixed_schedule=True, weight=2.5, optimize_greedy=True)

    # -- by hand ---------------------------------------------------------------------------------------------------
    def special(self):
        rank, person, must = self.rank, self.people, 'mandatory'
        week = {'measure': 'duties', 'period': {'kind': 'calendar_week'}}
        local = tree(where_is('service_ids', self.services[0]))
        resident, tagged = where_is('category_ids', rank['Resident']), where_is('tags', 'part-time')
        duty = lambda name: tree(where_is('assignment_type_ids', self.type[name][0]))
        add = self.add
        add('workload_limit', 'nested 1: everyone six', {'max': (6, must)}, where=local, **week)
        add('workload_limit', 'nested 2: residents four', {'max': (4, must)}, who=tree(resident), where=local, **week)
        add('workload_limit', 'nested 3: part-time residents three', {'max': (3, must)}, who=tree(resident, tagged), where=local, **week)
        add('workload_limit', 'nested 4: one person five', {'max': (5, must)}, who=tree(where_is('person_ids', person[4])), where=local, **week)
        add('workload_limit', 'nested 5: the same person two in one week', {'max': (2, must)}, who=tree(where_is('person_ids', person[4])),
            where=local, starts_on='2027-01-04', ends_on='2027-01-11', **week)
        add('workload_limit', 'nested 6: one person without a limit', {'max': (None, must)}, who=tree(where_is('person_ids', person[5])),
            where=local, **week)
        add('workload_limit', 'nested 7: strength from the broader line', {'max': (4, None)}, who=tree(where_is('person_ids', person[6])),
            where=local, **week)
        add('workload_limit', 'counted for each clinic', {'max': (4, 'medium')}, where=tree(
            where_is('service_ids', *self.services[:3], count='each')), **week)
        add('people_per_session', 'counted for each rank', {'max': (4, must)}, who=tree(where_is(
            'category_ids', rank['Consultant'], rank['Resident'], count='each')), where=duty('Joint theatre list'))
        add('people_per_session', 'counted for each skill and clinic', {'target': (1, 'low')}, who=tree(where_is(
            'capability_ids', self.skill['Supervisor'], self.skill['Ultrasound'], count='each')), where=tree(
            where_is('service_ids', *self.services[:3], count='each')))
        for n in range(2):
            add('duty_spacing', f'duplicate line {n + 1}', {'min': (12, must)}, who=tree(where_is('person_ids', person[8])))
        add('people_per_session', 'conflict: at least three', {'min': (3, must)}, where=duty('Planning hour'))
        add('people_per_session', 'conflict: at most two', {'max': (2, must)}, where=duty('Planning hour'))
        add('days_in_a_row', 'conflict: four for one tag', {'max': (4, 'high')}, who=tree(where_is('tags', 'locum')))
        add('days_in_a_row', 'conflict: seven for another tag', {'max': (7, 'high')}, who=tree(where_is('tags', 'mentor')))
        add('preferences', 'conflict: wants nights', {'priority': (5, 'high')}, who=tree(where_is('person_ids', person[3])), where=duty('Night on-call'))
        add('workload_limit', 'conflict: may not work nights', {'apply': (None, must)}, mode='no_duties',
            who=tree(where_is('person_ids', person[3])), where=duty('Night on-call'), starts_on='2027-01-01')
        add('workload_limit', 'ended last month', {'max': (3, must)}, starts_on='2026-10-01', ends_on='2026-12-01', **week)
        add('workload_limit', 'starts in March', {'max': (5, must)}, starts_on='2027-03-01', **week)
        add('duty_spacing', 'ended rest', {'min': (9, must)}, starts_on='2026-01-01', ends_on='2026-07-01')
        add('duty_spacing', 'future rest', {'min': (12, must)}, starts_on='2027-06-01')
        add('weekend_shape', 'ends today', {'apply': (None, 'low')}, starts_on='2026-11-01', ends_on='2026-12-23')
        add('preferences', LONG_NOTE[:500], {'priority': (1, 'low')}, who=tree(where_is('person_ids', *person[:30])),
            where=tree(where_is('service_ids', *self.services)))
        add('preferences', '<b>note</b> & "quotes" <script>alert(1)</script> — ملاحظة', {'priority': (2, 'low')},
            who=tree(where_is('person_ids', person[1])))
        add('preferences', 'x', {'priority': (0, 'low')}, who=tree(where_is('person_ids', person[0])))
        add('duty_spacing', 'reaches nobody: two ranks at once', {'min': (11, must)}, who=tree(
            where_is('category_ids', rank['Resident']), where_is('category_ids', rank['Consultant'])))
        add('people_per_session', 'reaches no session: wrong weekday', {'min': (2, must)}, where=duty('Weekend round'), weekdays=[1])
        # Refusals worth reading: each must explain itself.
        add('duty_spacing', 'REFUSE a safety rule as a preference', {'min': (11, 'medium')})
        add('people_per_session', 'REFUSE most below least', {'min': (4, must), 'max': (2, must)})
        add('people_per_session', 'REFUSE at least zero people', {'min': (0, must)})
        add('duty_spacing', 'REFUSE zero hours of rest', {'min': (0, must)})
        add('workload_limit', 'REFUSE half a duty', {'max': (2.5, must)}, **week)
        add('workload_limit', 'REFUSE a negative limit', {'max': (-1, must)}, **week)
        add('workload_limit', 'REFUSE a condition on a person in Where', {'max': (4, must)}, where=tree(tagged), **week)
        add('workload_limit', 'REFUSE a date range backwards', {'max': (4, must)}, starts_on='2027-02-01', ends_on='2027-01-01', **week)
        add('shift_order', 'REFUSE no order given', {'apply': (None, 'medium')})
        add('companion_cover', 'REFUSE nobody triggers it', {'min': (1, must)})
        add('team_leads', 'REFUSE a duty type that does not exist', {'min': (1, must)}, where=tree(
            where_is('assignment_type_ids', str(uuid.uuid5(uuid.NAMESPACE_URL, 'no such duty type')))))


def build_lines(seeder):
    lines = Lines(seeder)
    for step in range(seeder.shape['steps']):
        lines.variants(step)
    lines.special()
    return lines.out


def waiting_changes(seeder, entries):
    """Proposals that stay unapproved: a changed number, an added and a removed line, and a rule switched off."""
    def lines(entry):
        return [dict(line) for line in entries[entry]['rule']['definition']['rule']['lines']]

    changes = {}
    if entries['days_in_a_row']['rule']:
        rows = lines('days_in_a_row')
        rows[0] = {**rows[0], 'numbers': {'max': {'value': 5, 'level': 'mandatory'}}}
        changes['days_in_a_row'] = {'lines': rows}
    if entries['preferences']['rule']:
        added = {'id': str(uuid.uuid5(uuid.NAMESPACE_URL, f'rules-at-scale:{seeder.size}:waiting')), 'note': 'waiting line',
                 'numbers': {'priority': {'value': 7, 'level': 'high'}}, 'who': tree(where_is('person_ids', seeder.ids['people'][-2]))}
        changes['preferences'] = {'lines': [*lines('preferences')[1:], added]}
    if entries['duty_alternation']['rule']:
        changes['duty_alternation'] = {'lines': lines('duty_alternation'), 'on': False}
    if entries['duty_spacing']['rule']:
        rows = lines('duty_spacing')
        weaker = next(n for n, line in enumerate(rows) if (line['numbers'].get('min') or {}).get('value') == 11)
        rows[weaker] = {**rows[weaker], 'numbers': {'min': {'value': 8, 'level': 'mandatory'}}}
        changes['duty_spacing'] = {'lines': rows}
    return changes
