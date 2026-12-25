// The texts a person sees on the page before touching anything, for scripts/screen_words.py.
// A text is what one block says. A dialog or a side panel is measured alone: the page behind it has its own row.
() => {
  const seen = selector => [...document.querySelectorAll(selector)].filter(node => node.checkVisibility()).at(-1);
  const dialog = seen('dialog[open]'), panel = seen('.person-panel, .request-panel');
  const root = dialog || panel || document.body;
  const DATA = 'tbody, [role=row], [role=gridcell], [role=option], .legend, .view-legend';
  const boxes = new Map();
  // The part of the page an element's own content may show in: null once something clips it away.
  const room = node => {
    if (!node || node === document.documentElement) return [0, 0, innerWidth, Infinity];
    if (boxes.has(node)) return boxes.get(node);
    const style = getComputedStyle(node), box = node.getBoundingClientRect();
    let area = style.position === 'fixed' ? [0, 0, innerWidth, innerHeight] : room(node.parentElement);
    if (area && (style.opacity === '0' || style.clipPath !== 'none' && box.width <= 2 || style.clip !== 'auto')) area = null;
    if (area && (style.overflowX !== 'visible' || style.overflowY !== 'visible') && node !== document.body)
      area = [Math.max(area[0], box.left), Math.max(area[1], box.top), Math.min(area[2], box.right), Math.min(area[3], box.bottom)];
    if (area && (area[2] - area[0] <= 2 || area[3] - area[1] <= 2)) area = null;
    boxes.set(node, area);
    return area;
  };
  const shown = (node, box) => {
    const area = room(node), x = box.left + Math.min(box.width / 2, 20), y = box.top + box.height / 2;
    return area && box.width > 0 && x >= area[0] && x <= area[2] && y >= area[1] && y <= area[3];
  };
  const block = node => { while (node !== root && /^(inline|contents)$/.test(getComputedStyle(node).display)) node = node.parentElement; return node; };
  const texts = new Map(), add = (node, words) => texts.set(node, `${texts.get(node) || ''} ${words}`);
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT), range = document.createRange();
  for (let text; text = walker.nextNode();) {
    const parent = text.parentElement;
    if (!text.data.trim() || parent.closest('script, style, noscript, select, textarea') || !parent.checkVisibility({visibilityProperty: true})) continue;
    range.selectNodeContents(text);
    if ([...range.getClientRects()].some(box => shown(parent, box))) add(block(parent), text.data);
  }
  for (const field of root.querySelectorAll('select, input, textarea')) {
    const words = field.matches('select') ? field.selectedOptions[0]?.text : field.value ? '' : field.placeholder;
    if (words && field.checkVisibility({visibilityProperty: true}) && shown(field, field.getBoundingClientRect())) add(field, words);
  }
  const kind = dialog ? 'dialog' : panel ? 'panel' : seen('#main table, #main [role=grid]') ? 'list'
    : seen('#main form, .login-form form') ? 'form' : 'page';
  return {kind, texts: [...texts].map(([node, words]) => ({words: words.replace(/\s+/g, ' ').trim(), data: !!node.closest(DATA)}))};
}
