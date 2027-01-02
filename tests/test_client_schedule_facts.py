"""What Month, Day by the hour, Coverage, List and two drafts say about a session (apps/web/src/schedule_facts.ts):
the most urgent trouble first, people on duty against places needed through a day, and what two drafts differ in."""
from .test_client_impact_and_drag import run_with_listeners

MODULE = 'schedule_facts.js'


def session(key, people=(), **over):
    return {'id': key, 'assignment_type_id': 'early', 'location_id': 'room', 'service_ids': ['clinic'],
            'start': '2027-03-01T08:00:00Z', 'end': '2027-03-01T12:00:00Z',
            'participants': [{'id': f'{key}-{p}', 'person_id': p} for p in people], **over}


def workspace(shifts, findings=(), coverage=()):
    return {'workspace': {'id': 'rota', 'status': 'draft',
                          'validation': {'findings': list(findings), 'coverage': list(coverage)}}, 'shifts': shifts}


def gap(key, needed, filled):
    return {'shift_id': key, 'status': 'gap' if filled < needed else 'covered', 'required': needed, 'places_needed': needed,
            'places_filled': filled, 'places_open': needed - filled, 'scheduled': filled, 'available_eligible': filled}


def facts(client_modules, data, expression):
    return run_with_listeners(client_modules, MODULE,
                              f"(()=>{{const f=m.scheduleFacts(input,'UTC'),s=input.shifts;return {expression};}})()", data)


def test_someone_away_is_said_before_the_open_place_they_leave(client_modules):
    data = workspace([session('a', ['p1'])], [{'code': 'UNAVAILABLE', 'message': 'On leave', 'severity': 'error',
                                              'shift_id': 'a', 'person_id': 'p1'}], [gap('a', 1, 0)])
    assert facts(client_modules, data, '[f.of(s[0]).trouble,f.of(s[0]).state,f.of(s[0]).open]') == [
        {'kind': 'away', 'person': 'p1'}, 'fix', 1]


def test_a_missing_lead_an_open_place_advice_and_a_staffed_session(client_modules):
    data = workspace([session('lead', ['p1']), session('open'), session('advice', ['p2']), session('fine', ['p3']),
                      session('closed', cancelled=True)],
                     [{'code': 'LEAD_GAP', 'message': 'No lead', 'severity': 'error', 'shift_id': 'lead'},
                      {'code': 'REST', 'message': 'Short rest', 'severity': 'warning', 'shift_id': 'advice'}],
                     [gap('lead', 1, 1), gap('open', 2, 0), gap('advice', 1, 1), gap('fine', 1, 1)])
    assert facts(client_modules, data, 's.map(x=>[f.of(x).state,f.of(x).trouble&&m.troubleWords(f.of(x).trouble,p=>p)])') == [
        ['fix', 'No team lead'], ['open', '2 open'], ['improve', None], ['ok', None], ['closed', None]]
    # A closed session needs nobody and is not counted.
    assert facts(client_modules, data, '[f.tally(s).have,f.tally(s).need,f.tally(s).open,f.toFix(s)]') == [3, 5, 2, 1]


def test_nothing_is_called_staffed_before_a_check(client_modules):
    data = {'workspace': {'id': 'rota', 'status': 'draft', 'validation': None}, 'shifts': [session('a', ['p1'])]}
    assert facts(client_modules, data, '[f.of(s[0]).state,f.of(s[0]).known]') == ['unchecked', False]


def test_a_session_changed_since_its_check_waits_with_nothing_of_the_old_result(client_modules):
    """No finding and no place of the old check. Open places come back only where the server counted them after the change."""
    away = [{'code': 'UNAVAILABLE', 'message': 'On leave', 'severity': 'error', 'shift_id': x, 'person_id': 'p1'} for x in ('still', 'replaced')]
    data = workspace([session('still', ['p1']), session('replaced', ['p2']), session('open', []), session('advice', ['p3'])],
                     [*away, {'code': 'REST', 'message': 'Short rest', 'severity': 'warning', 'shift_id': 'advice'}],
                     [gap('still', 1, 1), gap('replaced', 1, 1), gap('open', 1, 0), gap('advice', 1, 1)])
    data['workspace']['validation'] |= {'scope': 'command_changes', 'stale_shift_ids': [s['id'] for s in data['shifts']]}
    said = facts(client_modules, data, 's.map(x=>[f.of(x).state,f.of(x).trouble&&f.of(x).trouble.kind,f.of(x).old])')
    assert said == [['unchecked', None, True]] * 4
    assert facts(client_modules, data, '[f.tally(s).old,f.tally(s).need,f.tally(s).open]') == [4, 0, 0]
    data['workspace']['validation']['counted_shift_ids'] = [s['id'] for s in data['shifts']]
    said = facts(client_modules, data, 's.map(x=>[f.of(x).state,f.of(x).open])')
    assert said == [['unchecked', 0], ['unchecked', 0], ['open', 1], ['unchecked', 0]]
    # Reported since, or double-booked as the save itself found: known now, whatever the old check said.
    data['shifts'][0]['absence_reports'] = [{'person_id': 'p1'}]
    data['shifts'][1]['double_booking_conflicts'] = [{'code': 'TIME_OVERLAP', 'person_id': 'p2'}]
    said = facts(client_modules, data, 's.map(x=>[f.of(x).state,f.of(x).trouble&&f.of(x).trouble.kind])')
    assert said[:2] == [['fix', 'away'], ['fix', 'clash']]


def test_paper_from_an_old_check_counts_no_places_and_keeps_what_is_open(client_modules):
    data = {**workspace([session('a', ['p1', 'p2'])], coverage=[gap('a', 2, 1)]), 'old_check': True}
    said = facts(client_modules, data, "[f.of(s[0]).need,f.of(s[0]).have,f.of(s[0]).open,f.tally(s).need,f.tally(s).have,f.tally(s).open]")
    assert said == [0, 2, 1, 0, 2, 1]


def test_people_on_duty_through_the_day(client_modules):
    items = [{'from': 480, 'to': 720, 'have': 3, 'need': 1, 'open': 0}, {'from': 540, 'to': 780, 'have': 0, 'need': 2, 'open': 2}]
    # Extra people on one session never hide a shortfall on another at the same time.
    assert run_with_listeners(client_modules, MODULE, 'm.onDuty(input,360,840).map(x=>[x.from,x.to,x.have,x.need,x.short])', items) == [
        [360, 480, 0, 0, 0], [480, 540, 3, 1, 0], [540, 720, 3, 3, 2], [720, 780, 0, 2, 2], [780, 840, 0, 0, 0]]


def differ(client_modules, mine, other):
    return run_with_listeners(client_modules, MODULE, 'Object.fromEntries(m.draftDifferences(input[0],input[1]))', [mine, other])


def test_two_drafts_differ_only_where_people_or_sessions_do(client_modules):
    mine = [session('a1', ['p1', 'p2']), session('b1', ['p3'], assignment_type_id='late'), session('c1', ['p4'], assignment_type_id='night')]
    other = [session('a2', ['p2', 'p5']), session('b2', ['p3'], assignment_type_id='late'), session('d2', ['p6'], assignment_type_id='extra')]
    changed = {'joins': ['p5'], 'leaves': ['p1']}
    # A copied draft has ids of its own: the pair is found by duty, place and time, and both sides carry the difference.
    assert differ(client_modules, mine, other) == {
        'a1': changed, 'a2': changed, 'c1': {'joins': [], 'leaves': ['p4'], 'only': 'this'},
        'd2': {'joins': ['p6'], 'leaves': [], 'only': 'other'}}


def test_the_same_session_at_another_time_is_moved_not_two(client_modules):
    moved = session('a', ['p1'], start='2027-03-01T09:00:00Z')
    assert differ(client_modules, [session('a', ['p1'])], [moved]) == {'a': {'joins': [], 'leaves': [], 'moved': True}}


def test_equal_twin_sessions_pair_one_to_one(client_modules):
    assert differ(client_modules, [session('a', ['p1']), session('b', ['p1'])], [session('x', ['p1']), session('y', ['p1'])]) == {}


def test_open_comparison_rechecks_each_pairing_input(client_modules):
    mine = session('mine', ['a', 'b'], service_ids=['x', 'y'])
    copy = session('copy', ['a', 'b'], service_ids=['y', 'x'])
    got = run_with_listeners(client_modules, MODULE, """(()=>{
      const [a,b]=input,pair=m.draftPairing(),out=[];
      const read=()=>out.push(Object.fromEntries(pair([a],[b])));
      read();
      b.service_ids[1]='z';read();
      b.service_ids[1]='x';b.participants.splice(0,1);read();
      b.participants.unshift({person_id:'c'});read();
      b.id=a.id;b.end='2027-03-01T13:00:00Z';read();
      b.end=a.end;b.capacity_absence={closed_session:true};read();
      b.capacity_absence.closed_session=false;read();
      b.assignment_type_id='late';read();
      b.assignment_type_id=a.assignment_type_id;b.location_id='other';read();
      b.location_id=a.location_id;b.start='2027-03-01T09:00:00+01:00';read();
      return out;
    })()""", [mine, copy])
    lost = {'joins': [], 'leaves': ['a']}
    changed = {'joins': ['c'], 'leaves': ['a']}
    moved = {'mine': {**changed, 'moved': True}}
    assert got == [
        {},
        {'mine': {'joins': [], 'leaves': ['a', 'b'], 'only': 'this'},
         'copy': {'joins': ['a', 'b'], 'leaves': [], 'only': 'other'}},
        {'mine': lost, 'copy': lost},
        {'mine': changed, 'copy': changed},
        moved,
        {'mine': {'joins': [], 'leaves': ['a', 'b'], 'moved': True}},
        {'mine': changed}, moved, moved, {'mine': changed},
    ]
