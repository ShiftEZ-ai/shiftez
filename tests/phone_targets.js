// Touch targets on a phone (tests/route_screens.py): each control takes the tap over 44 x 44 px (DESIGN.md, Touch
// targets), whatever its drawn size. The 24 px of WCAG 2.5.8 is axe-core's target-size.
// Returns [{kind: 'target', where, detail}].
() => {
  const found = [], seen = new Set();
  const where = el => {
    const parts = [];
    for (let n = el; n && n !== document.body && parts.length < 4; n = n.parentElement) {
      const cls = [...n.classList].filter(c => !/^(duty-|is-|has-)/.test(c)).slice(0, 2).join('.');
      parts.unshift(n.tagName.toLowerCase() + (n.id && !/\d/.test(n.id) ? '#' + n.id : '') + (cls ? '.' + cls : ''));
    }
    return parts.join(' > ');
  };
  const words = el => (el.getAttribute('aria-label') || el.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 40);
  // Just inside each edge, and between whole pixels: a control of 41 or 43 px must not pass or fail by where it happens to sit.
  const REACH = 21.4;
  for (const el of document.querySelectorAll('a[href],button,input:not([type=hidden]),select,textarea,summary,'
      + '[role=button],[role=tab],[role=switch],[role=checkbox],[role=menuitem]')) {
    if (!el.checkVisibility({opacityProperty: true, visibilityProperty: true}) || el.matches(':disabled,[aria-disabled=true]')
        || el.closest('[inert]')) continue;
    // A link or a button inside a sentence is as tall as its line (WCAG 2.5.8, Inline).
    if (getComputedStyle(el).display.startsWith('inline') && el.parentElement &&
        [...el.parentElement.childNodes].some(n => n.nodeType === 3 && n.data.trim())) continue;
    // A tick box's label is part of its target: the two are measured together.
    const label = el.closest('label') || el.labels?.[0], whole = label && /^(checkbox|radio)$/.test(el.type) ? label : el;
    whole.scrollIntoView({block: 'center', inline: 'center'});
    const box = whole.getBoundingClientRect(), x = box.left + box.width / 2, y = box.top + box.height / 2;
    if (box.width <= 1 || box.height <= 1) continue;
    // A card's own button lies behind its words, and a tap on the words is a press of it (table_view.ts, opener): the card
    // is the target, except for the controls it holds.
    const card = el.matches('.dt-card.dt-open > .dt-card-open') ? el.parentElement : null;
    const onWords = hit => { const inner = hit.closest('button,a,input,select,label,summary,details,.dt-edit,.dt-editor'); return card.contains(hit) && !card.contains(inner); };
    const mine = (px, py) => { const hit = document.elementFromPoint(px, py); return !!hit && (el.contains(hit) || !!label?.contains(hit) || !!card && onWords(hit)); };
    if (!mine(x, y)) continue;  // covered, or scrolled under something: not what a tap reaches now
    const short = [[-REACH, 0], [REACH, 0], [0, -REACH], [0, REACH]].some(([dx, dy]) => {
      const px = x + dx, py = y + dy;
      return px >= 0 && py >= 0 && px < innerWidth && py < innerHeight && !mine(px, py);
    });
    const place = where(el);
    if (!short || seen.has(place)) continue;
    seen.add(place);
    found.push({kind: 'target', where: place, detail: `${Math.round(box.width)}x${Math.round(box.height)}, needs 44 "${words(whole)}"`});
  }
  scrollTo(0, 0);
  return found;
}
