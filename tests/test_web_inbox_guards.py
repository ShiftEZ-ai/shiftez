"""maintenance and maintenance guards (fast, no browser).

maintenance: the bell said 525 unread while the inbox menu said 100 (it counted the rows of its one page). The bell, its name
and tooltip, the menu's header and the inbox page's counts all read the server's unread total through one function,
`unreadCount` (inbox_alerts.ts).

maintenance: while a Configuration section loaded, the whole page kept on screen was inert, its section nav too, so pointer
clicks on Names & codes did nothing. Only the section left (its pane) may be inert."""
import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / 'apps/web/src'
APP = (SRC / 'app.ts').read_text(encoding='utf-8')
INBOX = (SRC / 'inbox_page.ts').read_text(encoding='utf-8')


def body(name, source=APP):
    """The source of one top-level function in a module, up to the next top-level declaration."""
    start = re.search(rf'^(?:export )?(?:async )?function {name}\(', source, re.M)
    assert start, name
    end = re.compile(r'^(?:export )?(?:async function|function|const|let|/\*\*)', re.M).search(source, start.end())
    return source[start.start():end.start() if end else None]


def test_bell_and_inbox_header_read_one_count():
    alerts = (SRC / 'inbox_alerts.ts').read_text(encoding='utf-8')
    assert re.search(r"export const unreadCount=\(n:number\)=>\(\{text:n>99\?'99\+'", alerts)
    bell, menu, page = body('showUnread'), body('notificationsMenu'), body('inboxPage', INBOX)
    assert 'navBadges.inbox=unreadCount(' in bell
    assert 'showUnread(' in body('inboxPulse')
    # The menu's header and the bell read the same value: the server's unread_total, through unreadCount.
    assert 'unread_total' in menu and 'showUnread(left)' in menu and 'unreadCount(left).label' in menu
    assert 'unread_total' in page
    # The bell's badge before the first pulse reads the server's total too, never a page of rows.
    assert "next.inbox=unreadCount(" in APP
    # No second way of saying it: no count of unread rows, no copied 99+ cap or "N unread" words for the inbox.
    assert not re.search(r'filter\(\w+=>!noteRead\(\w+\)\)(?:\.length)?', APP)
    assert not re.search(r"navBadges\.inbox=\{", APP)
    assert not re.search(r"`\$\{(?:unread|left|n)(?:\.length)?\} unread`", APP)


def test_rule_notice_text_and_address_come_from_one_function():
    # The contract: link.policy_id and link.policy_name (RULES-CONFIG, maintenance); no other place to read them from.
    assert "const ruleNoticeOf=(n:Row)=>ruleNotice(n.link?.policy_id,id=>find('policies',id),n.link?.policy_name);" in APP
    assert "n.kind==='rule'?ruleNoticeOf(n).text" in APP          # the item's title
    assert "navigate(ruleNoticeOf(n).hash)" in body('openNoteTarget')  # where it leads


def test_bell_shows_the_capped_number():
    assert "el('span',{class:'count','aria-hidden':'true'},n.text)" in body('applyNavBadges')


def test_configuration_nav_is_never_inert_while_a_section_loads():
    render = body('drawPage')
    assert 'body.inert=waited' not in render
    assert 'staleShown(body).inert=waited' in render
    # What staleShown picks is never the menu: seen on the page, beside a section and beside the first load's grey preview
    # (test_browser_settings_search.py, test_a_slow_section_leaves_the_menu_as_it_is_and_marks_the_pressed_one).


def test_person_label_switch_sits_with_the_names_default():
    names = body('namesPage')
    # The switch is in the top panel for an admin, not in a section after the people list.
    assert "namesHead,designSwitch?el('div',{class:'switch-group'},designSwitch.wrap):'',namesPart" in names
    # Saved from the bar with the rest of the page, never on its own; turning it on or off keeps its required reason.
    assert "...(designing!==designed?{person_labels_enabled:designing}:{})" in names
    assert "settingDiff(edits()),designing===designed)" in names


def test_inbox_unread_view_uses_server_side_unread_filtering():
    page = body('inboxPage', INBOX)
    assert "const inboxUnreadOnly=" in APP
    assert "unread:'true'" in APP
    assert "onFilter:reload,onSearch:reload" in page
    assert "options:['Unread','Read']" in page
