"""Direct quota authoring through the regular rule proposal and replacement workflow."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, open_rule, sign_in
from .test_leave_types import selected
from .test_paired_quotas import entries
from .test_rule_templates import activate

pytestmark = pytest.mark.browser


def proposal(page, dialog, action):
    with page.expect_response(lambda response: response.url.endswith('/api/commands')
            and response.request.method == 'POST'
            and response.request.post_data_json.get('kind') == 'policy.create') as proposed:
        dialog.get_by_role('button', name=action, exact=True).click()
    assert proposed.value.ok, proposed.value.text()
    expect(dialog).to_have_count(0)
    record = proposed.value.json()['record']
    assert record['status'] == 'proposed'
    return record


def test_pair_create_replace_and_clear(browser, live_server, h):
    dates, other = [h.configure('date_sets', {'name': name, 'entries': entries()})['record']
                    for name in ('Spring breaks', 'Autumn breaks')]
    leave, alternate = selected(h), selected(h, 'STUDY')
    shown = h.configure('leave_types', {'name': 'Available', 'short_code': 'AVAIL', 'counts_as_unavailable': False})['record']
    context, page = sign_in(browser, live_server, 'coordinator', route='rules')
    try:
        page.get_by_role('button', name='Add rule', exact=True).click()
        dialog = page.get_by_role('dialog')
        dialog.get_by_role('radio', name='Quota or commitment', exact=True).check()
        dialog.get_by_label('Rule title', exact=True).fill('Paired duties')
        dialog.get_by_label('Policy owner', exact=True).fill('Test owner')
        dialog.get_by_label('Source or departmental decision', exact=True).fill('Synthetic decision')
        dialog.get_by_label('Effective from', exact=True).fill('2026-09-01')
        period = dialog.locator('.quota-period')
        period.get_by_label('From', exact=True).fill('2026-10-01')
        period.get_by_label('Until (included)', exact=True).fill('2026-10-31')
        limits = dialog.locator('.quota-limits')
        limits.get_by_label('Minimum', exact=True).fill('3')
        maximum = limits.get_by_label('Maximum', exact=True)
        maximum.fill('3')
        toggle = dialog.get_by_role('checkbox', name='Pair two windows')
        date_set = dialog.get_by_label('Paired date set', exact=True)
        request = dialog.get_by_label('Approved request type', exact=True)
        expect(toggle).not_to_be_checked()
        expect(date_set).to_be_hidden()
        toggle.check()
        expect(request.locator(f'option[value="{shown["id"]}"]')).to_have_count(0)
        date_set.select_option(dates['id'])
        request.select_option(leave['id'])
        for label, bad, good in [('Counts', 'scheduled_hours', 'duties'), ('Repeat', 'calendar_week', 'once'),
                                 ('Workload mode', 'exact', ''), ('Classification', 'advisory', 'mandatory'),
                                 ('Adjust bounds for partial periods', 'both', '')]:
            control = dialog.get_by_label(label, exact=True)
            control.select_option(bad)
            assert not toggle.evaluate('(el) => el.validity.valid'), label
            expect(date_set).to_have_value(dates['id'])
            control.select_option(good)
        target = limits.get_by_label('Target', exact=True)
        target.fill('3')
        assert not toggle.evaluate('(el) => el.validity.valid')
        target.fill('')
        exceptions = dialog.get_by_label('Exceptions allowed with approval', exact=True)
        exceptions.check()
        assert not toggle.evaluate('(el) => el.validity.valid')
        exceptions.uncheck()
        assert toggle.evaluate('(el) => el.validity.valid')
        created = proposal(page, dialog, 'Propose rule')
        first = created['definition']['rule']
        assert first['paired_windows'] == {'date_set_id': dates['id'], 'leave_type_id': leave['id']}
        assert first['comparison'] == 'range' and first['amount'] == first['maximum_amount'] == 3
        assert (first['starts_on'], first['ends_on']) == ('2026-10-01', '2026-11-01')
        assert created['starts_on'] == '2026-09-01' and not created['ends_on']
        for clear in (False, True):
            active = activate(h, created)
            page.reload()
            row = page.locator('.rule-item').filter(has_text='Paired duties')
            expect(row).to_contain_text(f"3 duties in the working window of {dates['name']} · an approved {leave['name']} request covers the other")
            sheet = open_rule(page, 'Paired duties')
            sheet.get_by_role('button', name='Edit', exact=True).first.click()
            expect(toggle).to_be_checked()
            expect(date_set).to_have_value(dates['id'])
            expect(request).to_have_value(leave['id'])
            maximum.fill('4')
            assert not toggle.evaluate('(el) => el.validity.valid')
            maximum.fill('3')
            if clear:
                toggle.uncheck()
                expect(date_set).to_be_disabled()
            else:
                dates, leave = other, alternate
                date_set.select_option(dates['id'])
                request.select_option(leave['id'])
            created = proposal(page, dialog, 'Propose change')
            assert created['definition']['replaces_id'] == active['id']
            assert created['starts_on'] == '2026-09-01' and not created['ends_on']
            expected = {k: v for k, v in first.items() if k != 'paired_windows'}
            if not clear:
                expected['paired_windows'] = {'date_set_id': dates['id'], 'leave_type_id': leave['id']}
            assert created['definition']['rule'] == expected
    finally:
        context.close()


def test_unavailable_pair_never_defaults_to_another_choice(browser, live_server):
    context, page = sign_in(browser, live_server, 'coordinator', route='rules')
    try:
        # A stale saved reference must not silently switch to the sole remaining option.
        result = page.evaluate("""async () => {
            const {pairedWindows} = await window.importBundle('forms.js');
            const {setLeaveTypes} = await window.importBundle('findings.js');
            const selected = {date_set_id:'old',leave_type_id:'old'};
            const quota = {metric:'duties',comparison:'range',amount:1,maximum_amount:1};
            return [false,true].map(available => {
                const rows = [{id:'old',name:'Archived',active:false,counts_as_unavailable:true}];
                if(available)rows.push({id:'new',name:'Alternative',active:true,counts_as_unavailable:true});
                setLeaveTypes(rows);
                const pair = pairedWindows({catalogues:{date_sets:rows}},selected);
                pair.sync(quota,'mandatory',false);
                const fields = [...pair.wrap.querySelectorAll('select')];
                const result = fields.map(f=>[f.value,f.validity.valueMissing,[...f.options].map(o=>o.value)]);
                const toggle = pair.wrap.querySelector('input');
                toggle.checked = false;
                pair.sync(quota,'mandatory',false);
                return [result,fields.every(f=>f.disabled),pair.read()===undefined];
            });
        }""")
        for (fields, disabled, cleared), choices in zip(result, [[''], ['', 'new']], strict=True):
            assert fields == [['', True, choices], ['', True, choices]]
            assert disabled and cleared
    finally:
        context.close()
