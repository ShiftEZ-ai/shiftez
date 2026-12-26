/** Write selectors so that the browser tries them only on elements that can match. The look stays exactly the same.
 *  scripts/bundle_web.mjs does this to every style sheet before it minifies them.
 *
 *  Blink files a rule under the id, class, attribute or tag of the selector's last compound. `:is(.a,.b)` with nothing
 *  beside it names none, so the browser tries it on every element of the page, at every restyle. `:is(.a),:is(.b)`
 *  matches the same elements and is looked up. The sources keep the short form. An argument less specific than the
 *  list's highest keeps the list's specificity: `:is(.a,b)` becomes `:is(.a),:where(b):is(.a,b)`. Where the last
 *  compound names nothing at all (`:is(.a,.b)>*`), an ancestor's list is split instead: the browser skips such a
 *  selector at once when no ancestor has the name. */

/** Where the string or the comment that starts at `i` ends, else the next character. */
function past(text, i) {
  if (text.startsWith('/*', i)) return text.indexOf('*/', i + 2) + 2;
  if (text[i] === '\\') return i + 2;
  if (text[i] !== '"' && text[i] !== "'") return i + 1;
  let j = i + 1;
  while (text[j] !== text[i]) j += text[j] === '\\' ? 2 : 1;
  return j + 1;
}
/** `text` split at each comma outside brackets. */
function list(text) {
  const parts = []; let depth = 0, start = 0;
  for (let i = 0; i < text.length; i = past(text, i)) {
    if ('(['.includes(text[i])) depth++;
    else if (')]'.includes(text[i])) depth--;
    else if (text[i] === ',' && !depth) { parts.push(text.slice(start, i).trim()); start = i + 1; }
  }
  return [...parts, text.slice(start).trim()];
}
const TOKEN = /::?[\w-]+|[.#](?:[\w-]|\\.|[^\0-\x7f])+|\[(?:"[^"]*"|'[^']*'|[^\]"'])*\]|\*|[\w-]+|\s*[>+~]\s*|\s+/y;
/** The selector's compounds, each a list of simple selectors: {name, text, at, args}. */
function compounds(selector) {
  const out = [[]];
  for (let i = 0; i < selector.length;) {
    TOKEN.lastIndex = i;
    const name = TOKEN.exec(selector)?.[0];
    if (!name) throw new Error(`css_lookup.mjs cannot read the selector ${selector}`);
    let end = i + name.length;
    if (/^[\s>+~]/.test(name)) { out.push([]); i = end; continue; }
    let args = null;
    if (name[0] === ':' && selector[end] === '(') {
      let depth = 0, j = end;
      do { depth += selector[j] === '(' ? 1 : selector[j] === ')' ? -1 : 0; j = past(selector, j); } while (depth);
      args = selector.slice(end + 1, j - 1); end = j;
    }
    out.at(-1).push({name, text: selector.slice(i, end), at: i, args});
    i = end;
  }
  return out;
}
const higher = (a, b) => (a[0] - b[0] || a[1] - b[1] || a[2] - b[2]) > 0 ? a : b;
const highest = args => list(args).map(specificity).reduce(higher);
function specificity(selector) {
  const sum = [0, 0, 0], add = s => s.forEach((n, i) => { sum[i] += n; });
  for (const {name, args} of compounds(selector).flat()) {
    if (name === ':where' || name === '*') continue;
    if (name === ':is' || name === ':not' || name === ':has') add(highest(args));
    else if (name[0] === '#') add([1, 0, 0]);
    else if (name.startsWith('::') || !'.[:'.includes(name[0])) add([0, 0, 1]);
    else { add([0, 1, 0]); if (/^:nth-(last-)?child$/.test(name) && args.includes(' of ')) add(highest(args.split(' of ')[1])); }
  }
  return sum;
}
const isList = s => (s.name === ':is' || s.name === ':where') && list(s.args).length > 1;
const last = selector => compounds(selector).at(-1);
/** How well the browser can look a compound up: 3 by id or class, 2 by attribute (its name only), 1 by tag, 0 not at all. */
const lookup = compound => Math.max(0, ...compound.map(s => '.#'.includes(s.name[0]) ? 3 : s.name[0] === '[' ? 2 : /^[\w-]/.test(s.name) ? 1
  : (s.name === ':is' || s.name === ':where') && !isList(s) ? lookup(last(s.args)) : 0));

/** One selector per argument of the list, among these compounds, that is looked up best; null if they have no such list. */
function split(selector, parts) {
  const worst = s => Math.min(...list(s.args).map(a => lookup(last(a))));
  // An argument keeps the whole list beside it unless it is as specific: one that names nothing (`:is(.a,*)`) would then
  // never be looked up, however often it is split. Such a list stays.
  const whole = (s, a) => s.name === ':is' && String(specificity(a)) !== String(highest(s.args));
  const chosen = parts.flat().filter(s => isList(s) && list(s.args).every(a => lookup(last(a)) || !whole(s, a)))
    .sort((a, b) => worst(b) - worst(a))[0];
  if (!chosen) return null;
  const {name, text, at, args} = chosen;
  return list(args).map(a => selector.slice(0, at)
    + (whole(chosen, a) ? `:where(${a})${text}` : `${name}(${a})`) + selector.slice(at + text.length));
}
/** `selector` as selectors that the browser can look up. Together they match the same elements, as specifically. */
export function lookedUp(selector) {
  const parts = compounds(selector), subject = parts.pop();
  if (lookup(subject)) return [selector];
  const better = split(selector, [subject]) ?? (parts.some(lookup) ? null : split(selector, parts));
  return better ? better.flatMap(lookedUp) : [selector];
}
/** The style sheet with `change` made to each selector of its style rules; all other text stays. */
export function rewrite(css, change = lookedUp) {
  const open = []; let out = '', start = 0;
  for (let i = 0; i < css.length; i = past(css, i)) {
    if (css[i] === '}') open.pop();
    if (css[i] === '{') {
      const head = css.slice(start, i), bare = head.replace(/\/\*[^]*?\*\//g, ' ').trim();
      if (bare && !bare.startsWith('@') && open.every(h => /^@(?!(-\w+-)?keyframes)/.test(h))) {
        const before = list(bare), after = before.flatMap(s => change(s));
        if (after.length > before.length) { out += after.join(','); start = i; }
      }
      open.push(bare);
    }
    if ('{};'.includes(css[i])) { out += css.slice(start, i + 1); start = i + 1; }
  }
  return out + css.slice(start);
}
