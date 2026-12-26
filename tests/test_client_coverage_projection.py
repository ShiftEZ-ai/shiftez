"""The schedule's shared coverage wording keeps staffing, usual-team absence and advisory evidence distinct."""
import json

from .test_client_autoschedule_live import node


def project(client_modules, rows, findings=(), *, current=True):
    payload = json.dumps({'rows': rows, 'findings': findings, 'current': current})
    return node(client_modules, 'planner_logic.js', (
        f"const x={payload};"
        "const p=m.coverageProjection(x.rows,x.findings,x.current);"
        "console.log(JSON.stringify({labels:p.labels,headcount:p.headcount,qualification:p.qualification,"
        "advisory:p.advisory,known:p.known,text:m.coverageText(p)}));"
    ))


def test_covered_usual_absence_is_covered_with_a_separate_neutral_fact(client_modules):
    out = node(client_modules, 'planner_logic.js', (
        "const s={id:'sh1',participants:[{person_id:'staying'}],"
        "double_booking_conflicts:[{person_id:'p',code:'UNAVAILABLE'}],"
        "usual_assignee_unavailability:[{person_id:'p',fully_unavailable:true},"
        "{person_id:'q',fully_unavailable:false}]};"
        "console.log(JSON.stringify({words:m.usualAbsenceWords(s),"
        "absent:[...m.absentFrom(s,'draft',[])],"
        "projection:m.coverageText("
        "m.coverageProjection([{status:'covered',required:2,available_eligible:2}],[],true))}));"
    ))
    assert out == {'words': '1 usual team member away · 1 usual team member away for part of this session',
                   'absent': [],
                   'projection': 'Covered'}


def test_clashes_of_keeps_time_overlap_and_other_clashes_for_unassigned_usual_assignee(client_modules):
    out = node(client_modules, 'double_booking.js', (
        f"const pl=await import({json.dumps((client_modules / 'planner_logic.js').as_uri())});"
        "const s={id:'sh1',participants:[{person_id:'staying'}],"
        "double_booking_conflicts:["
        "{person_id:'usual',code:'TIME_OVERLAP',shift_id:'sh1',other_shift_id:'sh2'},"
        "{person_id:'usual',code:'CUSTOM_CONFLICT',shift_id:'sh1'},"
        "{person_id:'usual',code:'UNAVAILABLE',shift_id:'sh1'},"
        "{person_id:'usual',code:'EXTERNAL_ROTATION',shift_id:'sh1'},"
        "{person_id:'staying',code:'UNAVAILABLE',shift_id:'sh1'}"
        "]};"
        "console.log(JSON.stringify({"
        "overlaps:m.clashesOf(s).map(c=>[c.person_id,c.code]),"
        "all:m.clashesOf(s,undefined,true).map(c=>[c.person_id,c.code]),"
        "unavailable:[...pl.unavailableOnDuty(s)],"
        "absent:[...pl.absentFrom(s,'draft',[])]"
        "}));"
    ))
    assert out == {
        'overlaps': [['usual', 'TIME_OVERLAP']],
        'all': [['usual', 'TIME_OVERLAP'], ['usual', 'CUSTOM_CONFLICT'], ['staying', 'UNAVAILABLE']],
        'unavailable': ['staying'],
        'absent': ['staying'],
    }


def test_peak_intervals_keep_headcount_and_qualification_deficits_separate(client_modules):
    out = project(client_modules, [
        {'status': 'gap', 'required': 3, 'available_eligible': 1, 'places_open': 2},
        {'status': 'gap', 'required': 3, 'available_eligible': 2, 'places_open': 2},
    ], [{'code': 'CAPABILITY_GAP', 'severity': 'error', 'detail': {'required': 1, 'available': 0}}])
    assert out['labels'] == ['Mandatory headcount gap', 'Mandatory qualification gap']
    assert out['headcount'] == 2 and out['qualification'] == 1


def test_derived_qualification_finding_inside_headcount_gap_surfaces_both_labels(client_modules):
    out = project(client_modules, [
        {'status': 'gap', 'required': 2, 'available_eligible': 1, 'places_open': 1},
    ], [{
        'code': 'COVERAGE_GAP', 'severity': 'error',
        'detail': {
            'required': 2, 'available': 1,
            'derived_findings': [{'code': 'CAPABILITY_GAP', 'severity': 'error', 'detail': {'required': 1, 'available': 0}}],
        },
    }])
    assert out['labels'] == ['Mandatory headcount gap', 'Mandatory qualification gap']
    assert out['headcount'] == 1 and out['qualification'] == 1


def test_advisory_extra_cover_never_becomes_a_mandatory_gap(client_modules):
    out = project(client_modules, [{'status': 'covered', 'required': 1, 'available_eligible': 1}], [
        {'code': 'OPEN_EXTRA_COVER', 'severity': 'warning', 'detail': {'required': 1, 'available': 0}},
    ])
    assert out['labels'] == ['Advisory gap'] and out['advisory'] is True


def test_staged_cancellation_keeps_known_coverage_until_publish(client_modules):
    out = project(client_modules, [
        {'status': 'cancelled', 'required': 1, 'available_eligible': 1, 'places_open': 0},
    ])
    assert out['labels'] == ['Covered'] and out['known'] is True


def test_scoped_finding_applies_only_to_authorized_affected_sessions(client_modules):
    finding = {
        'code': 'SCOPED_COVERAGE_GAP', 'severity': 'warning', 'shift_id': 'anchor',
        'detail': {'affected_shift_ids': ['anchor', 'peer'], 'required': 2, 'available': 1},
    }
    out = node(client_modules, 'planner_logic.js', (
        f"const f={json.dumps(finding)};console.log(JSON.stringify({{peer:m.findingAppliesTo(f,'peer'),other:m.findingAppliesTo(f,'other')}}));"
    ))
    assert out == {'peer': True, 'other': False}
    assert project(client_modules, [], [finding])['labels'] == ['Advisory gap']
    stale_advisory = project(client_modules, [], [finding], current=False)
    assert stale_advisory['labels'] == ['Advisory gap']
    unknown = project(client_modules, [{'status': 'covered', 'required': 1, 'available_eligible': 1}], current=False)
    assert unknown['labels'] == ['Unknown'] and unknown['known'] is False
    missing = project(client_modules, [])
    assert missing['labels'] == ['Unknown'] and missing['known'] is False
