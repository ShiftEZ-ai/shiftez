"""Consistency of session place naming across staff Home agenda, Schedule views (agenda, grid, print), and ICS feeds."""
import json
import subprocess

from fastapi.testclient import TestClient
import pytest

from packages.contracts import schemas as s
from packages.domain.reports import calendar as static_calendar, calendar_feed, session_place


def _events(text: str) -> list[dict[str, str]]:
    unfolded = text.replace('\r\n ', '')
    return [
        dict(line.split(':', 1) for line in block.split('END:VEVENT', 1)[0].split('\r\n') if ':' in line)
        for block in unfolded.split('BEGIN:VEVENT\r\n')[1:]
    ]


def _run_node(client_modules, body: str, payload=None):
    script = (
        "globalThis.document={cookie:'',createElement:()=>({style:{},dataset:{},classList:{add(){},remove(){},toggle(){}},setAttribute(){},append(){},prepend(){},querySelector:()=>null,querySelectorAll:()=>[]}),"
        "createTextNode:t=>({nodeType:3,textContent:String(t)}),querySelector:()=>null,querySelectorAll:()=>[],addEventListener:()=>{},removeEventListener:()=>{}};"
        "globalThis.location={hash:''};"
        "globalThis.window={location:globalThis.location,matchMedia:()=>({matches:false,addEventListener:()=>{}}),addEventListener:()=>{},localStorage:{getItem:()=>null,setItem:()=>{},removeItem:()=>{}}};"
        "globalThis.matchMedia=globalThis.window.matchMedia;"
        "globalThis.localStorage=globalThis.window.localStorage;"
        "globalThis.ResizeObserver=class{observe(){}unobserve(){}disconnect(){}};"
        f"const si=await import({json.dumps((client_modules/'schedule_item.js').as_uri())});"
        f"const pw=await import({json.dumps((client_modules/'planner_week.js').as_uri())});"
        f"const hm=await import({json.dumps((client_modules/'home.js').as_uri())});"
        f"const input=JSON.parse(process.argv[1]);"
        f"const out=await (async()=>{{{body}}})();"
        "console.log(JSON.stringify(out));"
    )
    result = subprocess.run(
        ['node', '--input-type=module', '-e', script, json.dumps(payload)],
        capture_output=True, text=True, check=True, timeout=15,
    )
    return json.loads(result.stdout)


@pytest.mark.parametrize('services,location,expected', [
    (['General clinic'], 'Main clinic', 'General clinic · Main clinic'),
    (['Main clinic'], 'Main clinic', 'Main clinic'),
    (['Main clinic'], 'main clinic', 'Main clinic'),
    (['General clinic'], '', 'General clinic'),
    (['General clinic'], None, 'General clinic'),
    ([], 'Main clinic', 'Main clinic'),
    (['Clinic A', 'Clinic B'], 'Main clinic', 'Clinic A + Clinic B · Main clinic'),
    (['Clinic A', 'clinic a'], 'Main clinic', 'Clinic A · Main clinic'),
    (['General clinic'], 'General clinic · Room 2', 'General clinic · Room 2'),
    (['General clinic'], 'Room 2 · General clinic', 'General clinic · Room 2'),
    (['General clinic'], 'Location not recorded', 'General clinic'),
    (['Service not recorded'], 'Main clinic', 'Main clinic'),
    ([], '', ''),
])
def test_session_place_rules_match_between_python_and_web(client_modules, services, location, expected):
    assert session_place(services, location) == expected
    got = _run_node(
        client_modules,
        "return si.sessionPlace(input.services, input.location);",
        {'services': services, 'location': location},
    )
    assert got == expected


@pytest.mark.parametrize('services,location,expected', [
    (['Eye clinic'], 'Eye clinic rooms', 'Eye clinic rooms'),
    (['Eye clinic'], 'eye clinic', 'Eye clinic'),
    (['Eye clinic'], 'Eye clinics floor', 'Eye clinic · Eye clinics floor'),  # another word, not the clinic's name
    (['Eye clinic'], 'Main floor', 'Eye clinic · Main floor'),
    (['Eye clinic'], 'Eye clinic · Room 2', 'Eye clinic · Room 2'),
    (['Eye clinic', 'Skin clinic'], 'Eye clinic rooms', 'Skin clinic · Eye clinic rooms'),
    (['Eye clinic'], None, 'Eye clinic'),
    ([], 'Eye clinic rooms', 'Eye clinic rooms'),
])
def test_a_persons_own_duty_says_a_clinics_name_once(client_modules, services, location, expected):
    assert _run_node(client_modules, "return si.dutyPlaceWords(input.services, input.location);", {'services': services, 'location': location}) == expected


def test_agenda_default_properties_show_service_before_location_and_deduplicate_identical_place(client_modules):
    assert 'service' in s.VIEW_ITEM_SHOWN_BY_DEFAULT['agenda']
    assert 'location' in s.VIEW_ITEM_SHOWN_BY_DEFAULT['agenda']
    assert s.VIEW_ITEM_SHOWN_BY_DEFAULT['agenda'].index('service') < s.VIEW_ITEM_SHOWN_BY_DEFAULT['agenda'].index('location')

    body = """
    const ctx = {
      catalogues: {
        services: [{id: 'sv1', name: 'General clinic'}, {id: 'sv2', name: 'Main clinic'}],
        locations: [{id: 'loc1', name: 'Main clinic'}, {id: 'loc2', name: 'General clinic · Room 2'}],
        assignment_types: [{id: 't1', name: 'Morning clinic', short_code: 'MC'}],
      },
    };
    const base = {
      id: 's1', start: '2026-10-05T08:00:00+02:00', end: '2026-10-05T12:00:00+02:00',
      assignment_type_id: 't1', type_snapshot: {name: 'Morning clinic', short_code: 'MC'},
      participants: [],
    };
    const props = si.propertiesOf(null, 'agenda');
    const placeParts = (s) => si.itemParts(ctx, s, '', 'Etc/GMT-2', props, {only: new Set(['service', 'location'])});
    return {
      distinct: placeParts({...base, service_ids: ['sv1'], location_id: 'loc1'}).map(p => [p.key, p.text]),
      identical: placeParts({...base, service_ids: ['sv2'], location_id: 'loc1'}).map(p => [p.key, p.text]),
      prefixed: placeParts({...base, service_ids: ['sv1'], location_id: 'loc2'}).map(p => [p.key, p.text]),
      shiftPlaceDistinct: si.shiftPlace(ctx, {...base, service_ids: ['sv1'], location_id: 'loc1'}),
      shiftPlaceIdentical: si.shiftPlace(ctx, {...base, service_ids: ['sv2'], location_id: 'loc1'}),
      chipGroupedService: pw.personalChipWords({
        bands: false, phone: false, code: 'MC', time: '08:00–12:00',
        service: 'General clinic', location: 'Main clinic',
        groupBy: 'service', thenBy: null, rowTimeShown: true,
      }),
      chipGroupedLocation: pw.personalChipWords({
        bands: false, phone: false, code: 'MC', time: '08:00–12:00',
        service: 'General clinic', location: 'Main clinic',
        groupBy: 'location', thenBy: null, rowTimeShown: true,
      }),
      chipGroupedType: pw.personalChipWords({
        bands: false, phone: false, code: 'MC', time: '08:00–12:00',
        service: 'General clinic', location: 'Main clinic',
        groupBy: 'type', thenBy: null, rowTimeShown: true,
      }),
      chipIdenticalGroupedType: pw.personalChipWords({
        bands: false, phone: false, code: 'MC', time: '08:00–12:00',
        service: 'Main clinic', location: 'Main clinic',
        groupBy: 'type', thenBy: null, rowTimeShown: true,
      }),
      homeDistinct: hm.dutyPlace({services: [{name: 'General clinic'}], location_name: 'Main clinic', label: 'Morning clinic'}),
      homeIdentical: hm.dutyPlace({services: [{name: 'Main clinic'}], location_name: 'Main clinic', label: 'Morning clinic'}),
      homeServiceOnly: hm.dutyPlace({services: [{name: 'Clinic 13'}], label: 'Morning clinic'}),
      homeFallbackLabel: hm.dutyPlace({services: [], location_name: '', label: 'Morning clinic'}),
    };
    """
    got = _run_node(client_modules, body)
    assert got['distinct'] == [['service', 'General clinic'], ['location', 'Main clinic']]
    assert got['identical'] == [['service', 'Main clinic']]
    assert got['prefixed'] == [['service', 'General clinic'], ['location', 'Room 2']]
    assert got['shiftPlaceDistinct'] == 'General clinic · Main clinic'
    assert got['shiftPlaceIdentical'] == 'Main clinic'
    assert got['chipGroupedService'] == 'Main clinic'
    assert got['chipGroupedLocation'] == 'General clinic'
    assert got['chipGroupedType'] == 'General clinic · Main clinic'
    assert got['chipIdenticalGroupedType'] == 'Main clinic'
    assert got['homeDistinct'] == 'General clinic · Main clinic'
    assert got['homeIdentical'] == 'Main clinic'
    assert got['homeServiceOnly'] == 'Clinic 13'
    assert got['homeFallbackLabel'] == 'Morning clinic'


def test_calendar_feed_and_static_ics_name_place_consistently_and_preserve_privacy_levels(h):
    me = h.get('staff', '/api/me')['person_id']
    service = h.configure('services', {'name': 'General clinic', 'starts_on': '2020-01-01'})['record']
    location = h.configure('locations', {
        'name': 'Main clinic', 'location_type_id': h.seed['location_type'], 'starts_on': '2020-01-01',
    })['record']
    same_service = h.configure('services', {'name': 'Main clinic', 'starts_on': '2020-01-01'})['record']
    h.command('credentialer', 'eligibility.create', {'person_id': me, 'service_id': service['id'], 'starts_on': '2020-01-01'})
    h.command('credentialer', 'eligibility.create', {'person_id': me, 'service_id': same_service['id'], 'starts_on': '2020-01-01'})

    w = h.workspace('Place consistency rota')
    w = h.command('coordinator', 'shift.create', {
        'workspace_id': w['id'], 'assignment_type_id': h.seed['type'], 'location_id': location['id'],
        'service_ids': [service['id']],
        'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00',
        'participants': [{'person_id': me, 'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00'}],
    }, revision=w['revision'])['workspace']
    w = h.command('coordinator', 'shift.create', {
        'workspace_id': w['id'], 'assignment_type_id': h.seed['type'], 'location_id': location['id'],
        'service_ids': [same_service['id']],
        'start': '2026-10-05T08:00:00+02:00', 'end': '2026-10-05T12:00:00+02:00',
        'participants': [{'person_id': me, 'start': '2026-10-05T08:00:00+02:00', 'end': '2026-10-05T12:00:00+02:00'}],
    }, revision=w['revision'])['workspace']
    pub = h.publish(w)

    created = h.command('staff', 'calendar_feed.create', {})
    with TestClient(h.app, base_url=h.settings.public_origin) as client:
        # Generic privacy default must omit LOCATION and service/location names completely.
        generic_text = client.get(created['path']).text
        generic_events = _events(generic_text)
        assert len(generic_events) == 2
        assert all('LOCATION' not in ev and ev['SUMMARY'] == 'Duty' for ev in generic_events)
        assert 'General clinic' not in generic_text and 'Main clinic' not in generic_text

        # Event-only detail also omits LOCATION.
        rev = h.command('staff', 'calendar_feed.settings', {'detail': 'event'}, revision=created['revision'])['revision']
        event_only = _events(client.get(created['path']).text)
        assert all('LOCATION' not in ev for ev in event_only)

        # Event + date detail includes unified place naming (deduplicated when identical).
        h.command('staff', 'calendar_feed.settings', {'detail': 'event_date'}, revision=rev)
        detailed_text = client.get(created['path']).text
        detailed = sorted(_events(detailed_text), key=lambda ev: ev['DTSTART'])
        assert [ev['LOCATION'] for ev in detailed] == [
            'General clinic · Main clinic',
            'Main clinic',
        ]
        # Privacy: no personal names leak into the feed.
        snapshot = h.get('coordinator', '/api/publications/' + pub['publication_id'])['snapshot']
        assert snapshot['people'][me]['display_name'] not in detailed_text.replace('\r\n ', '')

    # Static personal ICS report matches the subscribed feed's LOCATION verbatim.
    static_resp = h.client('staff').get('/api/reports/' + pub['publication_id'] + '?format=ics')
    assert static_resp.status_code == 200
    static_events = sorted(_events(static_resp.text), key=lambda ev: ev['DTSTART'])
    assert [ev['LOCATION'] for ev in static_events] == [
        'General clinic · Main clinic',
        'Main clinic',
    ]

    # Legacy snapshots without a services map still degrade cleanly to location name.
    snapshot_without_services = {k: v for k, v in snapshot.items() if k != 'services'}
    legacy_feed = _events(calendar_feed([(snapshot_without_services, 1, '2026-10-03T06:00:00Z')], me, 'Rota', detail='event_date'))
    legacy_static = _events(static_calendar(snapshot_without_services, pub['publication_id'], 1, me))
    assert all(ev['LOCATION'] == 'Main clinic' for ev in legacy_feed)
    assert all(ev['LOCATION'] == 'Main clinic' for ev in legacy_static)
