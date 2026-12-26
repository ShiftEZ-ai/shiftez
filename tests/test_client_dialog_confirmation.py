"""Focused guards for dirty popovers, irreversible confirmation and the session-ended shortcut cover."""
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_publish_keeps_a_two_press_confirmation():
    source = (ROOT / 'apps/web/src/app.ts').read_text(encoding='utf-8')
    assert "if(approved)armed(s,'Confirm publish?');" in source


def test_feedback_blocks_command_and_feedback_shortcuts_on_the_session_cover():
    source = (ROOT / 'apps/web/src/feedback.ts').read_text(encoding='utf-8')
    assert "document.querySelector<HTMLDialogElement>('dialog.login-resume')?.open" in source
    assert "return key==='k'||(e.shiftKey&&key==='f');" in source
    assert "e.preventDefault();e.stopImmediatePropagation();" in source
    assert "},true);" in source
