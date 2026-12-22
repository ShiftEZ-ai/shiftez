// Contrast and touch targets of the page as drawn now (tests/route_screens.py). Layout is overflow_guard.js and
// sticky_guard.js; names come from the browser's own accessibility tree (test_browser_a11y.unnamed_controls).
// Returns [{kind, where, detail}]: kind is
//   contrast   visible text below 4.5:1 on what is behind it, or below 3:1 when large (WCAG 1.4.3)
//   target     a control that takes the pointer over less than `target` px, with no clear space around it instead
//              (WCAG 2.5.8 at 24; DESIGN.md, Touch targets, at 44 on a phone)
({target, geometry}) => {
  const found = [], seen = new Set();
  const where = el => {
    const parts = [];
    for (let n = el; n && n !== document.body && parts.length < 4; n = n.parentElement) {
      const cls = [...n.classList].filter(c => !/^(duty-|is-|has-)/.test(c)).slice(0, 2).join('.');
      parts.unshift(n.tagName.toLowerCase() + (n.id && !/\d/.test(n.id) ? '#' + n.id : '') + (cls ? '.' + cls : ''));
    }
    return parts.join(' > ');
  };
  const report = (kind, el, detail) => {
    const place = where(el), key = kind + place;
    if (seen.has(key)) return;
    seen.add(key);
    found.push({kind, where: place, detail});
  };
  const words = el => (el.getAttribute('aria-label') || el.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 40);
  const drawn = el => el.checkVisibility({opacityProperty: true, visibilityProperty: true});

  // The browser itself turns any CSS colour, color-mix() included, into red, green, blue and alpha.
  const paint = document.createElement('canvas').getContext('2d', {willReadFrequently: true});
  const colours = new Map();
  const rgba = css => {
    if (!colours.has(css)) {
      paint.clearRect(0, 0, 1, 1); paint.fillStyle = css; paint.fillRect(0, 0, 1, 1);
      const [r, g, b, a] = paint.getImageData(0, 0, 1, 1).data;
      colours.set(css, [r, g, b, a / 255]);
    }
    return colours.get(css);
  };
  const over = ([r, g, b, a], below) => [r, g, b].map((v, i) => v * a + below[i] * (1 - a));
  const luminance = rgb => { const [r, g, b] = rgb.map(v => { v /= 255; return v <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4; });
                             return .2126 * r + .7152 * g + .0722 * b; };
  const ratio = (a, b) => { const [x, y] = [luminance(a), luminance(b)].sort((p, q) => p - q); return (y + .05) / (x + .05); };
  // What a node is drawn on: every background up to the first opaque one. null over a picture or a gradient.
  const behind = el => {
    const layers = [];
    for (let n = el; n; n = n.parentElement) {
      const cs = getComputedStyle(n);
      if (cs.backgroundImage !== 'none') return null;
      const colour = rgba(cs.backgroundColor);
      if (colour[3]) layers.push(colour);
      if (colour[3] === 1) break;
    }
    return layers.reverse().reduce((below, layer) => over(layer, below), rgba(getComputedStyle(document.body).backgroundColor).slice(0, 3));
  };
  const texts = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let node; (node = texts.nextNode());) {
    const el = node.parentElement;
    // An inactive control and decoration hidden from assistive technology are exempt (WCAG 1.4.3).
    if (!node.data.trim() || !drawn(el) || el.closest(':disabled,[aria-disabled=true],[aria-hidden=true],[inert],option,noscript')) continue;
    const box = el.getBoundingClientRect(), cs = getComputedStyle(el);
    if (box.width <= 1 || box.height <= 1 || cs.clip !== 'auto' || /inset\(50%|circle\(0/.test(cs.clipPath)) continue;
    const below = behind(el);
    if (!below) continue;
    const size = parseFloat(cs.fontSize), large = size >= 24 || (size >= 18.66 && Number(cs.fontWeight) >= 700);
    const got = ratio(over(rgba(cs.color), below), below), need = large ? 3 : 4.5;
    if (got < need - .005) report('contrast', el, `${got.toFixed(2)}:1, needs ${need}:1 "${node.data.trim().slice(0, 40)}"`);
  }
  if (!geometry) return found;

  const CONTROLS = 'a[href],button,input:not([type=hidden]),select,textarea,summary,[role=button],[role=tab],[role=switch],[role=checkbox],[role=menuitem]';
  const reach = target / 2 - 1.5;  // a point just inside each edge of the target: boxes sit on fractions of a pixel
  for (const el of document.querySelectorAll(CONTROLS)) {
    if (!drawn(el) || el.matches(':disabled,[aria-disabled=true]') || el.closest('[inert]')) continue;
    // A link or a button inside a sentence is as tall as its line (WCAG 2.5.8, Inline).
    if (getComputedStyle(el).display.startsWith('inline') && el.parentElement &&
        [...el.parentElement.childNodes].some(n => n.nodeType === 3 && n.data.trim())) continue;
    // A box's or switch's label is part of its target: the two are measured together.
    const label = el.closest('label') || (/^(checkbox|radio)$/.test(el.type) && el.labels?.[0]) || null;
    const whole = label && /^(checkbox|radio)$/.test(el.type) ? label : el;
    whole.scrollIntoView({block: 'center', inline: 'center'});
    const box = whole.getBoundingClientRect();
    if (box.width <= 1 || box.height <= 1) continue;
    const x = box.left + box.width / 2, y = box.top + box.height / 2;
    const mine = hit => !!hit && (hit === el || el.contains(hit) || !!label && label.contains(hit));
    if (!mine(document.elementFromPoint(x, y))) continue;  // covered or scrolled under something: not what is tapped now
    const short = [[-reach, 0], [reach, 0], [0, -reach], [0, reach]].filter(([dx, dy]) => {
      const px = x + dx, py = y + dy;
      if (px < 0 || py < 0 || px >= innerWidth || py >= innerHeight) return false;
      const hit = document.elementFromPoint(px, py);
      // At 24 px clear space counts too (Spacing); the phone's 44 px must take the tap itself.
      return !mine(hit) && (target > 24 || !!hit?.closest(CONTROLS));
    });
    if (short.length) report('target', el, `${Math.round(box.width)}x${Math.round(box.height)}, needs ${target} "${words(whole)}"`);
  }
  scrollTo(0, 0);
  return found;
}
