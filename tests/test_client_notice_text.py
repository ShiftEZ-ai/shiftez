"""A notice's text on Home (home.ts noticeText): what someone wrote, as text, with its web addresses as links."""
import json

import pytest

from .test_client_empty_state_actions import run


@pytest.mark.parametrize('text,links', [
    ('See https://example.invalid/a?b=1&c=2.', {'https://example.invalid/a?b=1&c=2': 'https://example.invalid/a?b=1&c=2'}),
    ('Two: http://one.invalid/x, https://two.invalid/y!', {'http://one.invalid/x': 'http://one.invalid/x', 'https://two.invalid/y': 'https://two.invalid/y'}),
    ('In brackets (https://example.invalid/plan) and https://example.invalid/a_(b)', {'https://example.invalid/plan': 'https://example.invalid/plan', 'https://example.invalid/a_(b)': 'https://example.invalid/a_(b)'}),
    ('javascript:alert(1) data:text/html,x ftp://files.invalid/x //example.invalid www.example.invalid', {}),
    ('https://bank.invalid@evil.invalid/ and https://user:pass@example.invalid/', {}),
    ('https:// alone, and <a href="https://example.invalid/q" onclick="x()">click</a>', {'https://example.invalid/q': 'https://example.invalid/q'}),
    ('- one\n- two', {}),
])
def test_only_web_addresses_become_links_and_every_word_stays(client_modules, text, links):
    got = run(client_modules, f"""
const home = await mod('home.js');
const parts = home.noticeText({json.dumps(text)});
console.log(JSON.stringify([parts.map(p => typeof p === 'string' ? p : p.textContent).join(''),
  Object.fromEntries(parts.filter(p => typeof p !== 'string').map(p => [p.textContent, p.getAttribute('href')])),
  parts.filter(p => typeof p !== 'string').every(p => p.tagName.toLowerCase() === 'a' && p.getAttribute('rel') === 'noopener noreferrer')]));
process.exit(0);""")
    assert got == [text, links, True]
