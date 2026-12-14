"""New request kind choices and submit labels from the compiled client in Node.

Verifies that coordinators (including admin+coordinator accounts) see
"Record leave or absence" for direct leave recording — distinct from request
kinds sent for approval — while regular staff still see "Leave" with
"Send request".
"""
import json
import subprocess

from .test_client_staff_states import SHIM


def run_choices(client_modules):
    script = (
        SHIM
        + f"const d = await import({json.dumps((client_modules / 'dom.js').as_uri())});\n"
        + f"const r = await import({json.dumps((client_modules / 'requests.js').as_uri())});\n"
        + """
        const make = (roles, person_id = null, staff_swap_access = false) => ({
          me: { roles, person_id, staff_swap_access },
          permits: (...ks) => ks.some(k => d.hasAccess(roles, k)),
        });
        const page = { wishes: { budget_points: 10, used: 0, period: 'month', start: '2026-10-01' } };
        const read = (roles, person_id, swap, overtime) => {
          const ctx = make(roles, person_id, swap);
          const coordinator = ctx.permits(d.CAPABILITY.COORDINATOR);
          return r.creatableRequestKinds(ctx, page, overtime).map(([kind, label, glyph]) => ({
            kind,
            label,
            glyph,
            submit: r.requestSubmitLabel(kind, coordinator),
          }));
        };
        console.log(JSON.stringify({
          coordinator: read(['coordinator'], 'p1', false, true),
          adminCoordinator: read(['admin', 'coordinator'], 'p1', false, true),
          coordinatorStaff: read(['coordinator', 'staff'], 'p1', true, true),
          staff: read(['staff'], 'p1', true, true),
          programmeLeadStaff: read(['programme_lead', 'staff'], 'p1', false, false),
          adminOnly: read(['admin'], null, false, true),
          approverOnly: read(['approver'], null, false, true),
          unlinkedStaff: read(['staff'], null, false, false),
        }));
        """
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def test_coordinator_leave_choice_says_record_while_staff_keeps_request_wording(client_modules):
    got = run_choices(client_modules)

    # Coordinators (and multi-role admin/staff coordinators) record leave directly without approval.
    for role_key in ('coordinator', 'adminCoordinator', 'coordinatorStaff'):
        choices = got[role_key]
        assert choices[0] == {
            'kind': 'record',
            'label': 'Record leave or absence',
            'glyph': 'leave',
            'submit': 'Record leave',
        }, (role_key, choices)
        assert all(c['kind'] != 'leave' for c in choices)
        assert all(c['label'] != 'Leave or absence' for c in choices)
        other = next(c for c in choices if c['kind'] == 'other')
        assert other == {'kind': 'other', 'label': 'Other request', 'glyph': 'inbox', 'submit': 'Send request'}
        wish = next(c for c in choices if c['kind'] == 'wish')
        assert wish == {'kind': 'wish', 'label': 'Wish', 'glyph': 'star', 'submit': 'Add wish'}

    # Regular staff (including programme_lead + staff) submit a leave request for approval.
    for role_key in ('staff', 'programmeLeadStaff'):
        choices = got[role_key]
        assert choices[0] == {
            'kind': 'leave',
            'label': 'Leave',
            'glyph': 'leave',
            'submit': 'Send request',
        }, (role_key, choices)
        assert all(c['kind'] != 'record' for c in choices)
        assert all(not c['label'].startswith('Record') for c in choices)
        weekly = next(c for c in choices if c['kind'] == 'weekly')
        assert weekly['submit'] == 'Send for approval'

    # Roles that cannot create requests get no choices.
    assert got['adminOnly'] == []
    assert got['approverOnly'] == []
    assert got['unlinkedStaff'] == []
