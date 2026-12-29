"""Home's Calendar file on a 390-pixel phone, one sign-in per role in ROLE_NAMES (plus a staff sign-in linked to no one):
the real Home shows it only to linked publication readers, and its Download saves that person's calendar file."""
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect
from packages.contracts.schemas import ROLE_NAMES
from tests.governance_support import identity

from .test_browser import browser, live_server, sign_in  # noqa: F401
from .test_browser_home import PHONE, no_horizontal_scroll, populated

pytestmark = pytest.mark.browser

# Who reads published rotas: staff, team publication readers, and an administrator through inherited roles.
SHOWN = {'admin', 'approver', 'auditor', 'coordinator', 'staff'}


def test_phone_home_calendar_file_per_role(browser, live_server, h, tmp_path):
    populated(h)
    person = h.seed['people'][0]  # the published rota's duties today, tomorrow and in three days
    readers = {role: 'home_file_' + role for role in ROLE_NAMES}
    for role, username in readers.items():
        identity(h, username, [role], person)
    readers['unlinked staff'] = 'home_file_unlinked'
    identity(h, 'home_file_unlinked', ['staff'])
    seen = {}
    for label, username in readers.items():
        context, page = sign_in(browser, live_server, username, PHONE, route='configuration' if label == 'billing' else 'home')
        try:
            trigger = page.get_by_role('button', name='Download my calendar file')
            if label not in SHOWN:
                # A programme lead is linked and gets Coming up (its links drawn), only without the file.
                if label == 'programme_lead':
                    expect(page.get_by_role('button', name='All my duties')).to_be_visible()
                expect(trigger).to_have_count(0)
                seen[label] = False
                continue
            expect(trigger).to_be_visible()
            no_horizontal_scroll(page)
            trigger.click()
            dialog = page.get_by_role('dialog', name='Calendar file')
            download = dialog.get_by_role('button', name=re.compile(r'^Download Home published rota, '))
            expect(download).to_be_visible()
            no_horizontal_scroll(page)
            with page.expect_download() as saved:
                download.click()
            assert saved.value.suggested_filename == 'personal-rota.ics'
            target = tmp_path / f'{username}.ics'
            saved.value.save_as(target)
            text = Path(target).read_text(encoding='utf-8')
            assert text.startswith('BEGIN:VCALENDAR') and 'BEGIN:VEVENT' in text, label
            seen[label] = True
        finally:
            context.close()
    assert seen == {label: label in SHOWN for label in readers}
