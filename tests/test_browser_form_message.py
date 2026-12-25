"""The shared form (dom.ts formInto) in a real browser: a press on Save counts once, also right after typing and also when a
message appeared while the person was still in the field."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in  # noqa: F401

pytestmark = pytest.mark.browser
OPEN = """async () => {const dom = await window.importBundle('dom.js'); window.saved = [];
  dom.formDialog('Synthetic form', '', form => {
    const note = dom.area('Synthetic note', ''); form.append(note.wrap);
    return async () => {window.saved.push(note.input.value);
      if (window.answer) await window.answer;
      if (window.refuse) throw new Error('Synthetic refusal. '.repeat(12));};
  }, 'Save');}"""


def open_form(page):
    page.evaluate(OPEN)
    dialog = page.get_by_role('dialog', name='Synthetic form', exact=True)
    return dialog, dialog.get_by_label('Synthetic note', exact=True), dialog.get_by_role('button', name='Save', exact=True)


def test_save_right_after_typing_saves_once(browser, live_server):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        dialog, note, save = open_form(page)
        note.press_sequentially('Typed')
        save.click()
        expect(dialog).to_have_count(0)
        assert page.evaluate('window.saved') == ['Typed']
    finally:
        context.close()


def test_the_first_press_after_a_message_that_came_while_typing_counts(browser, live_server):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        dialog, note, save = open_form(page)
        page.evaluate("() => {window.refuse = true; window.answer = new Promise(done => window.send = done);}")
        note.press_sequentially('First')
        save.click()
        note.press_sequentially(' and second')  # while the save is on its way
        page.evaluate("() => {window.send(); window.answer = null;}")
        message = dialog.get_by_role('alert')
        expect(message).to_be_visible()
        expect(save).to_be_enabled()
        page.evaluate('() => {window.refuse = false;}')
        save.click()
        expect(dialog).to_have_count(0)
        assert page.evaluate('window.saved') == ['First', 'First and second']
    finally:
        context.close()


def test_typing_on_after_a_message_clears_it(browser, live_server):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        dialog, note, save = open_form(page)
        page.evaluate('() => {window.refuse = true;}')
        note.fill('First')
        save.click()
        expect(dialog.get_by_role('alert')).to_be_visible()
        note.press_sequentially(' more')
        expect(dialog.get_by_role('alert')).to_have_count(0)
    finally:
        context.close()
