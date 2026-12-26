"""Focused guards for dirty popovers and irreversible confirmation."""
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_publish_keeps_a_two_press_confirmation():
    source = (ROOT / 'apps/web/src/app.ts').read_text(encoding='utf-8')
    assert "if(approved)armed(s,'Confirm publish?');" in source
