"""The views a schedule asks for by what is in it: one source for the app and the exported page (ready_views.ts)."""
import json

import pytest

from .test_client_autoschedule_live import node


@pytest.mark.parametrize('services, families', [
    (['Walk-in Eye Clinic', 'Virtual Eye Clinic', 'Ward'], {'Eye Clinic': ['Walk-in Eye Clinic', 'Virtual Eye Clinic']}),
    (['Eye Clinic', 'Eye Clinic – weekend', 'Ward'], {'Eye Clinic': ['Eye Clinic', 'Eye Clinic – weekend']}),
    # One word in common is not a name, and every service there is needs no view of its own.
    (['North Clinic', 'South Clinic', 'Ward'], {}), (['North Eye Clinic', 'South Eye Clinic'], {}), ([], {}),
    # The widest alone: a part of another is not said again.
    (['Eye Clinic North 1', 'Eye Clinic North 2', 'Eye Clinic South', 'Ward'], {'Eye Clinic': ['Eye Clinic North 1', 'Eye Clinic North 2', 'Eye Clinic South']})])
def test_services_that_share_a_name_are_one_department(client_modules, services, families):
    found = node(client_modules, 'ready_views.js', f'console.log(JSON.stringify(m.serviceFamilies({json.dumps(services)})));')
    assert {x['name']: x['services'] for x in found} == families


def test_the_app_and_the_page_have_the_same_ready_views(client_modules):
    """The app narrows by the services' records, as today's filter saves them; without a sign for overtime it has no such view."""
    services = [{'id': f'00000000-0000-4000-8000-00000000000{i}', 'name': name} for i, name in enumerate(('Walk-in Eye Clinic', 'Virtual Eye Clinic', 'Ward'))]
    ready, app, none = node(client_modules, 'wb_view.js', f"""const r=await import({json.dumps((client_modules / 'ready_views.js').as_uri())}),services={json.dumps(services)};
      console.log(JSON.stringify([r.readyViews(services.map(s=>s.name),'OT'),m.scheduleBuiltIns(true,services,'OT'),m.scheduleBuiltIns(true,services,'').map(b=>b.name)]));""")
    assert [v['name'] for v in ready] == ['Eye Clinic', 'OT People', 'OT Grid']
    mine = {b['id']: b['view'] for b in app}
    assert all(v['id'] in mine for v in ready)
    assert mine[ready[0]['id']]['filter']['conditions'] == [{'field': 'service_ids', 'op': 'any', 'values': [s['id'] for s in services[:2]]}]
    assert mine['overtime-people']['status'] == mine['overtime-grid']['status'] == ['overtime'] and mine['overtime-people']['rows'] == 'person'
    assert 'Eye Clinic' in none and not [n for n in none if 'OT' in n]
