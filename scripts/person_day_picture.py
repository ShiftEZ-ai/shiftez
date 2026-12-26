"""Draw the #4671 owner-case panel at the requested phone widths.

Run manually with ``python -m pytest scripts/person_day_picture.py -m browser -q``.
The output folder defaults to ``/tmp/person-day-pictures`` and can be changed with
``PERSON_DAY_PICTURES``. This helper is intentionally outside ``tests/`` so it is
not part of the regular test collection.
"""
import os
from datetime import timedelta
from pathlib import Path

import pytest
from playwright.sync_api import expect

pytest_plugins = ['tests.conftest', 'tests.test_browser']
pytestmark = pytest.mark.browser

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.time import now
from tests.test_browser_rules_workbench import at, cap, line, opened, person, v2_rule
from tests.test_browser_rule_catalogue import flag

OUT = Path(os.getenv('PERSON_DAY_PICTURES', '/tmp/person-day-pictures'))
WEEK = {'measure': 'duties', 'period': {'kind': 'calendar_week'}}
MONTH = {'measure': 'scheduled_hours', 'period': {'kind': 'calendar_month'}}


def test_person_day_picture(browser, live_server, h):
    """Render the synthetic 15-line case in light and dark without asserting pixels here."""
    flag(h, legacy=False)
    person_id = h.seed['people'][0]
    first, second = h.seed['services'][:2]
    with transaction(h.app.state.engine, write=True) as db:
        for cls, ident, field, value in ((m.Service, first, 'name', 'North clinic'),
                                         (m.Service, second, 'name', 'South clinic'),
                                         (m.Person, person_id, 'display_name', 'Alex Sample'),
                                         (m.Category, h.seed['category'], 'name', 'Senior')):
            setattr(db.get(cls, ident), field, value)
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1

    mandatory = lambda value: {'value': value, 'level': 'mandatory'}
    v2_rule(h, 'days_in_a_row', [line({'max': mandatory(6)}),
                                 line({'max': mandatory(5)}, who=at('category_ids', h.seed['category']))])
    v2_rule(h, 'workload_limit', [cap(5), cap(4, who=at('category_ids', h.seed['category'])), cap(3, who=person(person_id)),
                                  cap(1, weekdays=[5, 6]), cap(2, where=at('service_ids', first)),
                                  cap(2, where=at('service_ids', second)), cap(6, who=person(person_id), where=at('service_ids', first)),
                                  line({'max': mandatory(160)}, **MONTH),
                                  line({'max': mandatory(140)}, who=at('category_ids', h.seed['category']), **MONTH),
                                  line({'max': mandatory(120)}, who=person(person_id), **MONTH),
                                  line({'max': mandatory(100)}, weekdays=[5, 6], **MONTH)])
    v2_rule(h, 'duty_spacing', [line({'min': mandatory(11)}), line({'min': mandatory(12)}, who=person(person_id))])

    daily = h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'day'}, exception=True)
    today = now().date()
    asked = h.command('coordinator', 'exception.create', {'policy_id': daily['id'], 'person_id': person_id,
        'starts_on': str(today - timedelta(days=1)), 'ends_on': str(today + timedelta(days=3)), 'reason': 'Synthetic picture'})['record']
    h.command('approver', 'exception.approve', {'reason': 'Synthetic picture'}, asked['id'], asked['revision'])

    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        side = page.get_by_role('complementary', name='Beside the rule')
        side.locator('select').first.evaluate('(s, id) => { s.value = id; s.dispatchEvent(new Event("change", {bubbles: true})); }', person_id)
        expect(side.locator('.pd-topic').first).to_be_visible()
        OUT.mkdir(parents=True, exist_ok=True)
        for theme in ('light', 'dark'):
            page.emulate_media(color_scheme=theme)
            for width in (312, 390):
                page.evaluate('w => document.querySelector(".wr").style.setProperty("--wr-side", w + "px")', width)
                page.wait_for_timeout(250)
                side.screenshot(path=str(OUT / f'person-day-{theme}-{width}.png'))
        assert errors == []
    finally:
        context.close()
