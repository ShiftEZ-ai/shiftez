"""Browser helpers for rules: retired older rules on the Rules page, and a rule's row in a rules panel."""
import re
from playwright.sync_api import expect


def retired_rules(page):
    """⋯ › Retired older rules: retired and declined rules without a page of their own; each name opens its details."""
    page.get_by_role('button', name=re.compile('^More rule actions')).click()
    page.get_by_role('menuitem', name='Retired older rules', exact=True).click()
    panel = page.get_by_role('region', name='Retired older rules', exact=True)
    expect(panel).to_be_visible()
    return panel


def rule_row(scope, name):
    """A rule's row in a rules panel, by its rule's name. The row says a sentence, not the name (CONTRACT §10), so the
    name is read from `data-rk-name`; a met, unchanged rule sits under the "N more are met" toggle, which is opened."""
    row = scope.locator('.rk-row[data-rk-name="%s"]' % name.replace('\\', '\\\\').replace('"', '\\"'))
    fold = scope.locator('.rk-fold[aria-expanded="false"]')
    expect(row.or_(fold).first).to_be_visible()
    if not row.count():
        fold.first.click()
    return row


def rule_action(row, label):
    """Choose one of an opened rule row's actions under ⋯ (Why panel v2: Fix is the row's one button; Open rule, Show on
    the schedule, Adjust or Make stricter for this rota, an exception and Make department default are in the menu)."""
    head = row.locator('.rk-row-head')
    if head.get_attribute('aria-expanded') != 'true':
        head.click()
    row.locator('.rk-more').click()
    row.page.get_by_role('menu', name='More actions').get_by_role('menuitem', name=re.compile('^' + re.escape(label))).click()


def rules_by_family(h, page, role='coordinator'):
    """Group the Rules list by Family on this device before it opens: Question (A–F) is the default (Why panel v2).
    The setting is kept per account, so `role` is the one signed in."""
    me = h.get(role, '/api/me')
    key = f"rota.rules.tree.{me['identity_id']}.{me['department']['id']}"
    page.evaluate("([k, v]) => localStorage.setItem(k, JSON.stringify(v))", [key, {'group': 'family', 'question_default': True}])
