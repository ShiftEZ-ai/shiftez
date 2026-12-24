// Layout guard (tests/test_browser_overflow.py): what overflows, overlaps or clips on the page as drawn now.
// Returns [{kind, where, detail}]: kind is
//   page-scroll   the page scrolls sideways
//   overflow      an element's content is wider than its box and spills out (not a scroll container, not an ellipsis)
//   clipped       content wider than an overflow:hidden box that does not end in an ellipsis (text cut mid-letter)
//   no-tooltip    text cut with an ellipsis whose full wording is in no title, accessible name or shared hover tip
//   overlap       two sibling boxes (text, badges, buttons) cover each other
//   focus-ring    a control's focus ring (as drawn when focused from the keyboard) is cut by an ancestor that clips
//   sticky-cut    a sticky-left element (a name column, a group label) left of its scroller's or the viewport's left edge:
//                 it no longer sticks (maintenance: a phone's timeline group labels cut to "…stration")
//   broken-word   a table heading breaks inside a word ("Whe/re"): the free text gives way, then the table scrolls
// `allow` is a list of CSS selectors: an element matching one (or inside one) is not reported.
// `focus`: also focus every visible control (the page must be in keyboard modality: press a key first).
// Boxes are measured where they come to rest: focus opens the rail and a wider window closes the phone's menu, both over
// 0.18 s, and part-way the menu cuts the ring of a link it is still making room for. So transitions of a size or place
// are brought to their end, and the page's own handlers of that end have run. Animations (a spinner) go on.
// `due`: whether the page still has something to fit to its room; waited for (a while: what is never fitted is measured).
async ({allow, focus, due = () => false}) => {
  const frame = () => new Promise(r => requestAnimationFrame(r));
  const atRest = async (of = () => true) => {
    for (let round = 0; round < 10; round++) {
      const moving = document.getAnimations().filter(a => a instanceof CSSTransition && a.playState !== 'finished' &&
        !/color|shadow|opacity|fill|stroke|filter|outline/.test(a.transitionProperty) && of(a.effect.target));
      if (!moving.length) return;
      const left = new Set(moving);
      const ended = e => { for (const a of left) if (a.effect.target === e.target && a.transitionProperty === e.propertyName) left.delete(a); };
      for (const type of ['transitionend', 'transitioncancel']) document.addEventListener(type, ended);  // after the page's own
      for (const a of moving) a.finish();
      for (let n = 0; n < 300 && [...left].some(a => a.playState !== 'idle' && a.effect.target.isConnected); n++) await frame();
      for (const type of ['transitionend', 'transitioncancel']) document.removeEventListener(type, ended);
    }
    throw new Error('The layout never came to rest');
  };
  await atRest();
  for (let n = 0; n < 300 && due(); n++) { await frame(); await atRest(); }
  const found = [], seen = new Set();
  const allowed = el => allow.some(s => el.closest(s));
  const where = el => {
    const parts = [];
    for (let n = el; n && n !== document.body && parts.length < 4; n = n.parentElement) {
      const cls = [...n.classList].filter(c => !/^(duty-|is-|has-)/.test(c)).slice(0, 2).join('.');
      const id = n.id && !/\d/.test(n.id) ? '#' + n.id : '';
      parts.unshift(n.tagName.toLowerCase() + id + (cls ? '.' + cls : ''));
    }
    return parts.join(' > ');
  };
  const text = el => (el.innerText || el.getAttribute('aria-label') || '').trim().replace(/\s+/g, ' ').slice(0, 60);
  const report = (kind, el, detail) => {
    const key = kind + where(el) + detail;
    if (seen.has(key) || allowed(el)) return;
    seen.add(key);
    let message = (detail + ' ' + JSON.stringify(text(el))).trim();
    const grid = (kind === 'overflow' || kind === 'clipped') && el.closest('.wk-grid');
    if (grid) {
      const scroll = grid.closest('.wk-scroller'), view = grid.closest('.wk');
      message += ' | Week grid state ' + JSON.stringify({
        grid: {clientWidth: grid.clientWidth, scrollWidth: grid.scrollWidth, columns: getComputedStyle(grid).gridTemplateColumns},
        scroller: scroll && {clientWidth: scroll.clientWidth, scrollWidth: scroll.scrollWidth, scrollLeft: scroll.scrollLeft},
        route: location.hash.slice(1).split(/[/?]/, 1)[0],
        loadedView: grid.closest('#main')?.getAttribute('data-loaded-view') ?? null,
        busy: !!grid.closest('[aria-busy="true"]'),
        animations: view?.getAnimations().map(a => ({name: a.animationName, state: a.playState})) ?? [],
      });
    }
    found.push({kind, where: where(el), detail: message});
  };
  const scroller = cs => /auto|scroll/.test(cs.overflowX);
  const clips = cs => cs.overflowX !== 'visible' || cs.overflowY !== 'visible' || /paint|strict|content/.test(cs.contain);
  const doc = document.documentElement;
  if (doc.scrollWidth > doc.clientWidth + 1) found.push({kind: 'page-scroll', where: 'html', detail: `${doc.scrollWidth} > ${doc.clientWidth}`});

  const styles = new Map(), rects = new Map();
  const rectOf = el => { let r = rects.get(el); if (!r) { r = el.getBoundingClientRect(); rects.set(el, r); } return r; };
  for (const el of document.body.querySelectorAll('*')) {
    if (el instanceof SVGElement && !(el instanceof SVGSVGElement)) continue;
    const cs = getComputedStyle(el);
    if (!el.checkVisibility({opacityProperty: true, visibilityProperty: true})) continue;
    if (cs.clip !== 'auto' || /inset\(50%|circle\(0/.test(cs.clipPath)) continue;
    const r = el.getBoundingClientRect();
    if (r.width > 1 && r.height > 1) { styles.set(el, cs); rects.set(el, r); }
  }
  // What pushes the page sideways: the innermost boxes that reach past the right edge.
  if (doc.scrollWidth > doc.clientWidth + 1) {
    const past = el => styles.has(el) && rectOf(el).right > doc.clientWidth + 1 && !el.closest('.sidebar');
    for (const el of styles.keys()) if (past(el) && ![...el.children].some(past)) report('page-scroll', el, `right edge ${Math.round(rectOf(el).right)}`);
  }
  const spills = el => {
    const cs = styles.get(el);
    return cs && !/^(inline|table|table-row|table-row-group|table-header-group|table-footer-group)$/.test(cs.display) && el.clientWidth && el.scrollWidth > el.clientWidth + 1 && !scroller(cs);
  };

  for (const [el, cs] of styles) {
    // (a) content wider than the box: report the innermost box that spills (its children fit inside it).
    if (spills(el)) {
      if (cs.overflowX === 'visible') {
        if (![...el.children].some(spills)) {
          // Name what sticks out: the descendant reaching furthest past the box's right edge.
          let far = null, edge = rectOf(el).right;
          for (const d of el.querySelectorAll('*')) { if (styles.has(d)) { const r = rectOf(d); if (r.right > edge + 1) { edge = r.right; far = d; } } }
          report('overflow', el, `${el.scrollWidth} > ${el.clientWidth}${far ? ' (' + where(far).split(' > ').pop() + ')' : ''}`);
        }
      } else if (cs.textOverflow !== 'ellipsis' && !/rgba\(\d+, \d+, \d+, 0\)|transparent/.test(cs.color) && el.innerText.trim()) {
        report('clipped', el, `${el.scrollWidth} > ${el.clientWidth}`);
      }
    }
    // Cut with an ellipsis: the full wording must be reachable (a title on it or an ancestor, or an accessible name),
    // or the shared hover tip shows it (dom.ts hoverContent: a compact tip data-ctip, and maintenance's cut-text classes CUT_TEXT).
    if (cs.textOverflow === 'ellipsis' && cs.overflowX !== 'visible' && el.scrollWidth > el.clientWidth + 1
        && !el.closest('[title],[aria-label],[data-tip],[data-ctip]') && !el.matches('.truncate,.clamp-2')) report('no-tooltip', el, '');
  }

  // (b) sibling boxes that cover each other (in-flow siblings only: a positioned badge on an icon is deliberate)
  const parents = new Set([...styles.keys()].map(el => el.parentElement).filter(Boolean));
  for (const parent of parents) {
    const kids = [...parent.children].filter(c => {
      const cs = styles.get(c);
      // An inline run that wraps onto several lines has a bounding box spanning them all: not comparable.
      return cs && !/absolute|fixed|sticky/.test(cs.position) && cs.float === 'none' && !(cs.display === 'inline' && c.getClientRects().length > 1);
    });
    if (kids.length < 2 || kids.length > 400) continue;
    const boxes = kids.map(c => [c, rectOf(c)]).sort((a, b) => a[1].left - b[1].left);
    for (let i = 0; i < boxes.length; i++) {
      const [a, ra] = boxes[i];
      for (let j = i + 1; j < boxes.length && boxes[j][1].left < ra.right - 1; j++) {
        const [b, rb] = boxes[j];
        const x = Math.min(ra.right, rb.right) - Math.max(ra.left, rb.left);
        const y = Math.min(ra.bottom, rb.bottom) - Math.max(ra.top, rb.top);
        // A box tucked 1-2px under its neighbour (joined buttons, avatars) is not an overlap.
        if (x > 2 && y > 2) report('overlap', a, `covers ${where(b).split(' > ').pop()} ${JSON.stringify(text(b))} by ${Math.round(x)}x${Math.round(y)}px`);
      }
    }
  }

  // (e) sticky-left elements that no longer stick: one stretched as wide as its containing block cannot move, so it
  // scrolls away with the content (maintenance). Its left edge must stay at or right of its scroller's and the viewport's.
  for (const [el, cs] of styles) {
    if (cs.position !== 'sticky' || cs.left === 'auto') continue;
    let edge = 0;
    for (let a = el.parentElement; a && a !== document.body; a = a.parentElement) {
      const acs = styles.get(a);
      if (acs && scroller(acs)) { edge = Math.max(edge, rectOf(a).left + a.clientLeft); break; }
    }
    const left = rectOf(el).left;
    if (left < edge - .5) report('sticky-cut', el, `left ${Math.round(left)} < ${Math.round(edge)}`);
  }

  // (f) headings that break inside a word: a word's letters lie on more than one line (vertical headings: column). A line
  // may end at a space or after a hyphen or slash.
  for (const [el, cs] of styles) {
    if (!el.matches('th,[role=columnheader]')) continue;
    const words = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    for (let n = words.nextNode(); n; n = words.nextNode()) {
      if (!styles.has(n.parentElement)) continue;
      const upright = getComputedStyle(n.parentElement).writingMode.startsWith('vertical');
      for (const {0: word, index} of n.data.matchAll(/[^\s\u00ad\u200b\-–—/]+/g)) {
        const range = document.createRange();
        range.setStart(n, index); range.setEnd(n, index + word.length);
        const lines = [...range.getClientRects()].filter(r => r.width && r.height).map(r => upright ? r.left : r.top);
        if (Math.max(...lines) - Math.min(...lines) > 4) report('broken-word', el, `${JSON.stringify(word)} on ${new Set(lines.map(Math.round)).size} lines`);
      }
    }
  }

  // (d) focus rings cut by a clipping ancestor: each visible control is focused and its ring measured (outline +
  // offset, or a box-shadow spread), checked only for controls fully inside the clipping box (one scrolled partly out
  // of view is clipped on purpose).
  if (focus) {
    const before = document.activeElement;
    const ringOf = cs => {
      let ring = cs.outlineStyle !== 'none' ? parseFloat(cs.outlineWidth) + parseFloat(cs.outlineOffset) : 0;
      for (const shadow of cs.boxShadow === 'none' ? [] : cs.boxShadow.split(/,(?![^(]*\))/)) {
        if (shadow.includes('inset')) continue;
        const [x = 0, y = 0, , spread = 0] = (shadow.match(/-?[\d.]+px/g) || []).map(parseFloat);
        if (!x && !y) ring = Math.max(ring, spread);  // a ring is 0 0 0 Npx; an offset drop shadow is depth, not a ring
      }
      return ring;
    };
    const controls = [...styles.keys()].filter(el => el.matches('a[href],button,input:not([type=hidden]),select,textarea,summary,[tabindex]:not([tabindex="-1"])') && !el.disabled);
    for (const el of controls) {
      const r0 = rectOf(el);
      if (r0.bottom < 0 || r0.top > innerHeight || r0.right < 0 || r0.left > innerWidth) continue;
      el.focus({preventScroll: true});
      if (document.activeElement !== el || !el.matches(':focus-visible')) continue;
      await atRest(moving => moving.contains(el));
      const ring = ringOf(getComputedStyle(el));
      if (ring <= .5) continue;
      const r = el.getBoundingClientRect();
      for (let a = el.parentElement; a && a !== document.body; a = a.parentElement) {
        const acs = styles.get(a);
        if (!acs || !clips(acs)) continue;
        const ar = a.getBoundingClientRect();
        const box = {left: ar.left + a.clientLeft, top: ar.top + a.clientTop};
        box.right = box.left + a.clientWidth; box.bottom = box.top + a.clientHeight;
        if (r.left < box.left - .5 || r.right > box.right + .5 || r.top < box.top - .5 || r.bottom > box.bottom + .5) break;
        // A side the container can still scroll towards is not a cut: scrolling brings the ring into view.
        const more = {left: a.scrollLeft > 0, top: a.scrollTop > 0,
                      right: a.scrollLeft + a.clientWidth < a.scrollWidth - 1, bottom: a.scrollTop + a.clientHeight < a.scrollHeight - 1};
        const cut = ['left', 'top'].filter(s => r[s] - ring < box[s] - .5).concat(['right', 'bottom'].filter(s => r[s] + ring > box[s] + .5))
          .filter(s => !(more[s] && /auto|scroll/.test(/left|right/.test(s) ? acs.overflowX : acs.overflowY)));
        if (cut.length) { report('focus-ring', el, `${ring}px ring cut on ${cut.join('/')} by ${where(a).split(' > ').pop()}`); break; }
      }
    }
    if (before && before !== document.body && before.focus) before.focus({preventScroll: true}); else document.activeElement?.blur?.();
  }
  return found;
}
