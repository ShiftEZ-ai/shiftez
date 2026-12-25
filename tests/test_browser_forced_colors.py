"""Forced colours (Windows high contrast) rendering checks in both light and dark schemes.

Verifies live app controls and deterministic stylesheet probes under
`page.emulate_media(forced_colors='active', color_scheme=scheme)` for:
- switch toggles (on, off, disabled off, disabled on, and menu switch marks);
- primary, hover, disabled, busy and armed button labels and borders;
- status dots, marks and badges (non-colour cues when author backgrounds are removed);
- collapsed navigation headings in the icon rail and collapsed group headers;
- current page and step markers (dashed outline) separated from solid focus outlines.
"""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_rule_catalogue import flag

pytestmark = pytest.mark.browser

SYSTEM_PALETTE_JS = """() => {
  const probe = document.createElement('div');
  probe.style.position = 'fixed';
  probe.style.visibility = 'hidden';
  probe.style.forcedColorAdjust = 'none';
  document.body.append(probe);
  const read = (prop, value) => { probe.style[prop] = value; return getComputedStyle(probe)[prop]; };
  const palette = {
    canvas: read('backgroundColor', 'Canvas'),
    canvasText: read('color', 'CanvasText'),
    buttonFace: read('backgroundColor', 'ButtonFace'),
    buttonText: read('color', 'ButtonText'),
    highlight: read('backgroundColor', 'Highlight'),
    highlightText: read('color', 'HighlightText'),
    grayText: read('color', 'GrayText'),
  };
  probe.remove();
  return palette;
}"""


def _parse_rgb(colour: str) -> tuple[int, int, int, float]:
    inner = colour[colour.index('(') + 1:colour.rindex(')')]
    parts = [p.strip() for p in inner.replace('/', ',').split(',') if p.strip()]
    r, g, b = int(float(parts[0])), int(float(parts[1])), int(float(parts[2]))
    a = float(parts[3]) if len(parts) > 3 else 1.0
    return r, g, b, a


def _contrast_ratio(fg: str, bg: str) -> float:
    def lum(c: str) -> float:
        r, g, b, _ = _parse_rgb(c)
        channels = [v / 255.0 for v in (r, g, b)]
        lin = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in channels]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]
    lo, hi = sorted((lum(fg), lum(bg)))
    return (hi + 0.05) / (lo + 0.05)


@pytest.mark.parametrize('scheme', ['light', 'dark'])
def test_forced_colors_switches_and_primary_buttons(browser, live_server, h, scheme):
    flag(h, legacy=False)
    context, page = sign_in(browser, live_server, 'admin', color_scheme=scheme)
    try:
        page.emulate_media(forced_colors='active', color_scheme=scheme)
        assert page.evaluate("s => matchMedia('(forced-colors: active)').matches && matchMedia(`(prefers-color-scheme: ${s})`).matches", scheme) is True
        navigate(page, 'rules')
        palette = page.evaluate(SYSTEM_PALETTE_JS)

        # A rule's own switch keeps a visible forced-colour border, non-zero box and system knob.
        navigate(page, 'rules/workload_limit')
        live_switch = page.locator('#main input.switch[role="switch"]').first
        expect(live_switch).to_be_visible()
        live_info = live_switch.evaluate("""el => {
          const r = el.getBoundingClientRect();
          const st = getComputedStyle(el);
          const knob = getComputedStyle(el, '::after');
          return {
            w: r.width, h: r.height,
            fca: st.forcedColorAdjust,
            borderStyle: st.borderTopStyle, borderWidth: parseFloat(st.borderTopWidth),
            bg: st.backgroundColor, borderColor: st.borderTopColor,
            knobBg: knob.backgroundColor, knobTransform: knob.transform,
          };
        }""")
        assert live_info['w'] >= 30 and live_info['h'] >= 18, live_info
        assert live_info['fca'] == 'none', live_info
        assert live_info['borderStyle'] == 'solid' and live_info['borderWidth'] >= 1, live_info

        # Deterministic probe across all four switch states, menu switch marks, and primary/disabled/busy/armed buttons.
        probe = page.evaluate("""() => {
          const box = document.createElement('div');
          box.id = 'fc-controls-probe';
          const mkSwitch = (checked, disabled) => {
            const i = document.createElement('input');
            i.type = 'checkbox'; i.className = 'switch'; i.setAttribute('role', 'switch');
            i.checked = checked; i.disabled = disabled;
            box.append(i);
            return i;
          };
          const swOff = mkSwitch(false, false);
          const swOn = mkSwitch(true, false);
          const swDisOff = mkSwitch(false, true);
          const swDisOn = mkSwitch(true, true);

          const menu = document.createElement('div');
          menu.className = 'menu-list';
          const mkMenuSwitch = (checked, disabled) => {
            const b = document.createElement('button');
            b.type = 'button'; b.className = 'menu-item'; b.setAttribute('role', 'menuitemcheckbox');
            b.setAttribute('aria-checked', String(checked));
            if (disabled) b.disabled = true;
            const mark = document.createElement('span');
            mark.className = 'switch-mark';
            b.append('Wrap', mark);
            menu.append(b);
            return mark;
          };
          const mOff = mkMenuSwitch(false, false);
          const mOn = mkMenuSwitch(true, false);
          const mDisOff = mkMenuSwitch(false, true);
          const mDisOn = mkMenuSwitch(true, true);
          box.append(menu);

          const mkBtn = (cls, attrs = {}) => {
            const b = document.createElement('button');
            b.type = 'button'; b.className = cls; b.textContent = 'Save change';
            for (const [k, v] of Object.entries(attrs)) {
              if (k === 'disabled') b.disabled = v; else b.setAttribute(k, v);
            }
            box.append(b);
            return b;
          };
          const btnPrimary = mkBtn('button primary');
          const btnDisabled = mkBtn('button primary', {disabled: true});
          const btnAriaDisabled = mkBtn('button primary', {'aria-disabled': 'true'});
          const btnBusy = mkBtn('button primary', {disabled: true, 'aria-busy': 'true'});
          const btnArmed = mkBtn('button danger armed');

          document.querySelector('#main').prepend(box);
          const readSw = el => {
            const r = el.getBoundingClientRect(), st = getComputedStyle(el), k = getComputedStyle(el, '::after');
            return {
              w: r.width, h: r.height, fca: st.forcedColorAdjust,
              borderStyle: st.borderTopStyle, borderWidth: parseFloat(st.borderTopWidth),
              borderColor: st.borderTopColor, bg: st.backgroundColor,
              knobBg: k.backgroundColor, knobTransform: k.transform, knobLeft: parseFloat(k.left),
            };
          };
          const readBtn = el => {
            const r = el.getBoundingClientRect(), st = getComputedStyle(el);
            return {
              w: r.width, h: r.height, fca: st.forcedColorAdjust,
              borderStyle: st.borderTopStyle, borderWidth: parseFloat(st.borderTopWidth),
              borderColor: st.borderTopColor, bg: st.backgroundColor, color: st.color,
            };
          };
          return {
            swOff: readSw(swOff), swOn: readSw(swOn), swDisOff: readSw(swDisOff), swDisOn: readSw(swDisOn),
            mOff: readSw(mOff), mOn: readSw(mOn), mDisOff: readSw(mDisOff), mDisOn: readSw(mDisOn),
            btnPrimary: readBtn(btnPrimary), btnDisabled: readBtn(btnDisabled),
            btnAriaDisabled: readBtn(btnAriaDisabled), btnBusy: readBtn(btnBusy), btnArmed: readBtn(btnArmed),
          };
        }""")

        # All four switch states have non-zero geometry, solid borders and mutually distinct styling.
        for key in ('swOff', 'swOn', 'swDisOff', 'swDisOn'):
            s = probe[key]
            assert s['w'] >= 30 and s['h'] >= 18, (key, s)
            assert s['fca'] == 'none' and s['borderStyle'] == 'solid' and s['borderWidth'] >= 1, (key, s)

        assert probe['swOff']['bg'] == palette['canvas']
        assert probe['swOff']['borderColor'] == palette['buttonText']
        assert probe['swOff']['knobBg'] == palette['buttonText']
        assert probe['swOn']['bg'] == palette['highlight']
        assert probe['swOn']['knobBg'] == palette['highlightText']
        assert probe['swOn']['bg'] != probe['swOff']['bg']
        assert probe['swOn']['knobTransform'] != probe['swOff']['knobTransform']

        assert probe['swDisOff']['borderColor'] == palette['grayText']
        assert probe['swDisOff']['bg'] == palette['canvas']
        assert probe['swDisOff']['knobBg'] == palette['grayText']
        assert probe['swDisOn']['borderColor'] == palette['grayText']
        assert probe['swDisOn']['bg'] == palette['grayText']
        assert probe['swDisOn']['knobBg'] == palette['canvas']
        assert probe['swDisOn']['bg'] != probe['swDisOff']['bg']
        assert probe['swDisOn']['bg'] != probe['swOn']['bg']
        assert probe['swDisOn']['knobTransform'] != probe['swDisOff']['knobTransform']

        # Menu switch marks (.switch-mark) stay distinct across off, on and disabled states.
        for key in ('mOff', 'mOn', 'mDisOff', 'mDisOn'):
            m = probe[key]
            assert m['w'] >= 24 and m['h'] >= 14 and m['fca'] == 'none', (key, m)
            assert m['borderStyle'] == 'solid' and m['borderWidth'] >= 1, (key, m)
        assert probe['mOn']['bg'] == palette['highlight'] and probe['mOff']['bg'] == palette['canvas']
        assert probe['mOn']['knobLeft'] > probe['mOff']['knobLeft']
        assert probe['mDisOn']['bg'] == palette['grayText'] and probe['mDisOff']['bg'] == palette['canvas']

        # Primary, busy and armed buttons keep readable system-colour labels and visible borders.
        for key in ('btnPrimary', 'btnBusy', 'btnArmed'):
            b = probe[key]
            assert b['w'] > 0 and b['h'] > 0 and b['fca'] == 'none', (key, b)
            assert b['borderStyle'] == 'solid' and b['borderWidth'] >= 1, (key, b)
            assert b['bg'] == palette['highlight'] and b['color'] == palette['highlightText'], (key, b)
            assert _contrast_ratio(b['color'], b['bg']) >= 4.5, (key, b)

        # Disabled and aria-disabled primary buttons switch cleanly to ButtonFace / GrayText.
        for key in ('btnDisabled', 'btnAriaDisabled'):
            b = probe[key]
            assert b['fca'] == 'none' and b['borderStyle'] == 'solid' and b['borderWidth'] >= 1, (key, b)
            assert b['color'] == palette['grayText'] and b['borderColor'] == palette['grayText'], (key, b)
            assert b['bg'] == palette['buttonFace'] and b['color'] != b['bg'], (key, b)

        # Hovering an enabled primary button swaps to ButtonFace / ButtonText with a Highlight border.
        primary_btn = page.locator('#fc-controls-probe .button.primary').first
        primary_btn.scroll_into_view_if_needed()
        primary_btn.hover()
        expect(primary_btn).to_have_css('background-color', palette['buttonFace'])
        expect(primary_btn).to_have_css('color', palette['buttonText'])
        expect(primary_btn).to_have_css('border-top-color', palette['highlight'])
        hovered = primary_btn.evaluate("""el => {
          const st = getComputedStyle(el);
          return {bg: st.backgroundColor, color: st.color, borderColor: st.borderTopColor};
        }""")
        assert hovered['bg'] == palette['buttonFace'] and hovered['color'] == palette['buttonText'], hovered
        assert hovered['borderColor'] == palette['highlight'], hovered
        assert _contrast_ratio(hovered['color'], hovered['bg']) >= 4.5, hovered
    finally:
        context.close()


@pytest.mark.parametrize('scheme', ['light', 'dark'])
def test_forced_colors_dots_collapsed_headings_and_current_vs_focus(browser, live_server, scheme):
    context, page = sign_in(browser, live_server, 'admin', color_scheme=scheme)
    try:
        page.emulate_media(forced_colors='active', color_scheme=scheme)
        assert page.evaluate("s => matchMedia('(forced-colors: active)').matches && matchMedia(`(prefers-color-scheme: ${s})`).matches", scheme) is True
        navigate(page, 'configuration/setup')
        palette = page.evaluate(SYSTEM_PALETTE_JS)

        # 1. Collapsed sidebar navigation headings remain readable (CanvasText, opacity 1) with a real bottom border.
        rail_headings = page.evaluate("""() => {
          const shell = document.querySelector('.shell');
          const sidebar = document.querySelector('.sidebar');
          shell.dataset.nav = 'rail';
          sidebar.classList.remove('peek');
          return [...document.querySelectorAll('.sidebar .nav-group-label')].map(el => {
            const r = el.getBoundingClientRect(), st = getComputedStyle(el);
            return {
              text: el.textContent.trim(),
              w: r.width, h: r.height,
              opacity: parseFloat(st.opacity),
              color: st.color,
              borderBottomStyle: st.borderBottomStyle,
              borderBottomWidth: parseFloat(st.borderBottomWidth),
              borderBottomColor: st.borderBottomColor,
            };
          });
        }""")
        assert rail_headings, 'expected .nav-group-label elements in sidebar'
        for h in rail_headings:
            assert h['text'] and h['w'] > 0 and h['h'] >= 18, h
            assert h['opacity'] == 1.0, h
            assert _parse_rgb(h['color'])[3] == 1.0 and h['color'] == palette['canvasText'], h
            assert _contrast_ratio(h['color'], palette['canvas']) >= 4.5, h
            assert h['borderBottomStyle'] == 'solid' and h['borderBottomWidth'] >= 1, h
            assert h['borderBottomColor'] == palette['canvasText'], h

        # 2. Live current-page markers (sidebar nav + configuration nav) use a dashed outline separate from solid focus.
        nav_states = page.evaluate("""() => {
          const read = el => {
            const r = el.getBoundingClientRect(), st = getComputedStyle(el);
            return {
              w: r.width, h: r.height,
              outlineStyle: st.outlineStyle, outlineWidth: parseFloat(st.outlineWidth),
              outlineOffset: parseFloat(st.outlineOffset), outlineColor: st.outlineColor,
              borderStyle: st.borderTopStyle, borderWidth: parseFloat(st.borderTopWidth),
            };
          };
          const main = document.querySelector('#main');
          main.focus({preventScroll: true});
          const navCurrent = document.querySelector('.nav button[aria-current="page"]');
          const navOther = document.querySelector('.nav button:not([aria-current="page"])');
          // Its area holds the other sections folded until it is opened.
          document.querySelector('.config-nav .config-area[aria-expanded="false"]').click();
          const cfgCurrent = document.querySelector('.config-nav .button[aria-current="page"]');
          const cfgOther = [...document.querySelectorAll('.config-nav .button:not([aria-current="page"])')].find(b => b.getClientRects().length);

          const navCurrentUnfocused = read(navCurrent);
          const navOtherUnfocused = read(navOther);
          const cfgCurrentUnfocused = read(cfgCurrent);
          const cfgOtherUnfocused = read(cfgOther);

          cfgOther.focus({focusVisible: true});
          const cfgOtherFocused = read(cfgOther);
          cfgCurrent.focus({focusVisible: true});
          const cfgCurrentFocused = read(cfgCurrent);

          return {
            navCurrentUnfocused, navOtherUnfocused,
            cfgCurrentUnfocused, cfgOtherUnfocused,
            cfgOtherFocused, cfgCurrentFocused,
          };
        }""")

        for key in ('navCurrentUnfocused', 'cfgCurrentUnfocused'):
            cur = nav_states[key]
            assert cur['w'] > 0 and cur['h'] > 0, (key, cur)
            assert cur['outlineStyle'] == 'dashed' and cur['outlineWidth'] >= 2, (key, cur)
            assert cur['outlineColor'] == palette['highlight'], (key, cur)

        for key in ('navOtherUnfocused', 'cfgOtherUnfocused'):
            assert nav_states[key]['outlineStyle'] == 'none', (key, nav_states[key])

        other_foc = nav_states['cfgOtherFocused']
        assert other_foc['outlineStyle'] == 'solid' and other_foc['outlineWidth'] >= 2, other_foc
        assert other_foc['outlineOffset'] >= 2 and other_foc['outlineColor'] == palette['highlight'], other_foc
        assert other_foc['outlineStyle'] != nav_states['cfgCurrentUnfocused']['outlineStyle']
        assert other_foc['outlineOffset'] != nav_states['cfgCurrentUnfocused']['outlineOffset']

        cur_foc = nav_states['cfgCurrentFocused']
        assert cur_foc['outlineStyle'] == 'solid' and cur_foc['outlineWidth'] >= 2 and cur_foc['outlineOffset'] >= 2, cur_foc
        assert cur_foc['borderStyle'] == 'dashed' and cur_foc['borderWidth'] >= 1, cur_foc

        # 3. Deterministic probe for status dots, collapsed group header, and current step markers.
        probe = page.evaluate("""() => {
          const box = document.createElement('div');
          box.id = 'fc-cues-probe';
          box.innerHTML = `
            <span class="status-dot" id="dot-on">Active</span>
            <span class="status-dot off" id="dot-off">Inactive</span>
            <div class="ops-tile ok"><div class="ov-stat-label"><span class="ops-dot" id="ops-ok"></span><span>Healthy</span></div></div>
            <div class="ops-tile warn"><div class="ov-stat-label"><span class="ops-dot" id="ops-warn"></span><span>Attention</span></div></div>
            <div class="ops-tile err"><div class="ov-stat-label"><span class="ops-dot" id="ops-err"></span><span>Down</span></div></div>
            <span class="badge ok" id="badge-ok">In force</span>
            <button type="button" class="group-toggle" aria-expanded="false" id="grp-closed">
              <strong>Collapsed section</strong><span class="gt-count" id="grp-count">3 hidden</span>
            </button>
            <ol class="step-rail">
              <li><button type="button" class="step-link current" aria-current="step" id="step-cur">
                <span class="step-num" id="step-num">1</span><span>Current step</span>
              </button></li>
              <li><button type="button" class="step-link" aria-current="false" id="step-next">
                <span class="step-num">2</span><span>Next step</span>
              </button></li>
            </ol>
            <ol class="setup-steps">
              <li class="setup-step current" id="setup-cur"><div class="setup-body"><strong>Current guide step</strong></div></li>
            </ol>
          `;
          document.querySelector('#main').prepend(box);

          const pseudo = (sel, p) => {
            const el = box.querySelector(sel), st = getComputedStyle(el, p), r = el.getBoundingClientRect();
            return {
              hostW: r.width, hostH: r.height,
              w: parseFloat(st.width), h: parseFloat(st.height),
              fca: st.forcedColorAdjust, bg: st.backgroundColor,
              borderStyle: st.borderTopStyle, borderWidth: parseFloat(st.borderTopWidth), borderColor: st.borderTopColor,
            };
          };
          const elem = sel => {
            const el = box.querySelector(sel), st = getComputedStyle(el), r = el.getBoundingClientRect();
            return {
              w: r.width, h: r.height, opacity: parseFloat(st.opacity),
              fca: st.forcedColorAdjust, bg: st.backgroundColor, color: st.color,
              borderStyle: st.borderTopStyle, borderWidth: parseFloat(st.borderTopWidth), borderColor: st.borderTopColor,
              borderBottomStyle: st.borderBottomStyle, borderBottomWidth: parseFloat(st.borderBottomWidth),
              outlineStyle: st.outlineStyle, outlineWidth: parseFloat(st.outlineWidth),
              outlineOffset: parseFloat(st.outlineOffset), outlineColor: st.outlineColor,
            };
          };
          const stepCur = box.querySelector('#step-cur');
          const stepNext = box.querySelector('#step-next');
          const stepCurUnfocused = elem('#step-cur');
          stepNext.focus({focusVisible: true});
          const stepNextFocused = elem('#step-next');
          stepCur.focus({focusVisible: true});
          const stepCurFocused = elem('#step-cur');

          return {
            dotOn: pseudo('#dot-on', '::before'),
            dotOff: pseudo('#dot-off', '::before'),
            opsOk: elem('#ops-ok'),
            opsWarn: elem('#ops-warn'),
            opsErr: elem('#ops-err'),
            badgeOk: elem('#badge-ok'),
            grpClosed: elem('#grp-closed'),
            grpCount: elem('#grp-count'),
            stepNum: elem('#step-num'),
            stepCurUnfocused,
            stepNextFocused,
            stepCurFocused,
            setupCur: elem('#setup-cur'),
          };
        }""")

        # Status dots keep non-zero sizes, explicit borders and non-colour active/off/warn/err distinctions.
        assert probe['dotOn']['w'] >= 6 and probe['dotOn']['h'] >= 6, probe['dotOn']
        assert probe['dotOn']['borderStyle'] == 'solid' and probe['dotOn']['borderWidth'] >= 1, probe['dotOn']
        assert probe['dotOn']['bg'] == palette['canvasText'], probe['dotOn']
        assert probe['dotOff']['w'] >= 6 and probe['dotOff']['h'] >= 6, probe['dotOff']
        assert probe['dotOff']['borderStyle'] == 'solid' and probe['dotOff']['borderWidth'] >= 1, probe['dotOff']
        assert probe['dotOff']['bg'] == palette['canvas'] and probe['dotOff']['borderColor'] == palette['grayText'], probe['dotOff']
        assert probe['dotOn']['bg'] != probe['dotOff']['bg']

        assert probe['opsOk']['w'] >= 6 and probe['opsOk']['h'] >= 6 and probe['opsOk']['bg'] == palette['canvasText'] and probe['opsOk']['borderWidth'] >= 1, probe['opsOk']
        assert probe['opsWarn']['w'] >= 6 and probe['opsWarn']['h'] >= 6 and probe['opsWarn']['bg'] == palette['canvas'] and probe['opsWarn']['borderColor'] == palette['highlight'] and probe['opsWarn']['borderWidth'] >= 2, probe['opsWarn']
        assert probe['opsErr']['w'] >= 6 and probe['opsErr']['h'] >= 6 and probe['opsErr']['bg'] == palette['highlight'] and probe['opsErr']['borderColor'] == palette['canvasText'] and probe['opsErr']['borderWidth'] >= 1, probe['opsErr']
        assert probe['badgeOk']['borderStyle'] == 'solid' and probe['badgeOk']['borderWidth'] >= 1, probe['badgeOk']

        # Collapsed group header stays readable with visible border and bounded count chip.
        assert probe['grpClosed']['w'] > 0 and probe['grpClosed']['h'] > 0 and probe['grpClosed']['opacity'] == 1.0, probe['grpClosed']
        assert probe['grpClosed']['color'] == palette['buttonText'], probe['grpClosed']
        assert probe['grpClosed']['borderBottomStyle'] == 'solid' and probe['grpClosed']['borderBottomWidth'] >= 1, probe['grpClosed']
        assert probe['grpCount']['borderStyle'] == 'solid' and probe['grpCount']['borderWidth'] >= 1, probe['grpCount']

        # Step markers use dashed outline unfocused, distinct solid offset focus outline, and readable step number badge.
        assert probe['stepNum']['bg'] == palette['highlight'] and probe['stepNum']['color'] == palette['highlightText'], probe['stepNum']
        assert probe['stepCurUnfocused']['outlineStyle'] == 'dashed' and probe['stepCurUnfocused']['outlineWidth'] >= 2, probe['stepCurUnfocused']
        assert probe['stepNextFocused']['outlineStyle'] == 'solid' and probe['stepNextFocused']['outlineWidth'] >= 2 and probe['stepNextFocused']['outlineOffset'] >= 2, probe['stepNextFocused']
        assert probe['stepCurFocused']['outlineStyle'] == 'solid' and probe['stepCurFocused']['outlineOffset'] >= 2, probe['stepCurFocused']
        assert probe['stepCurFocused']['borderStyle'] == 'dashed' and probe['stepCurFocused']['borderWidth'] >= 1, probe['stepCurFocused']
        assert probe['setupCur']['outlineStyle'] == 'dashed' and probe['setupCur']['outlineWidth'] >= 2 and probe['setupCur']['borderStyle'] == 'dashed', probe['setupCur']
    finally:
        context.close()
