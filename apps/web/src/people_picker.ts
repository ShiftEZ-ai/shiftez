import {abortSlot, latestSignal, request} from './api.js';
import {byLabel, distinct, el, readFailed, select, type Choice} from './dom.js';
import {skeleton} from './loading.js';
import {showDay} from './date_picker.js';
import {selectSearch} from './picker.js';
import type {PeoplePickerPage} from './generated.js';
import {transientRead} from './api.js';

type SharedPick = {id: string; name: string};
export type SavedNonmember = {id: string; name: string};
const LIST_CHANGED = 'The people list changed while loading.';

// Matches apps/api/services/search.py _DISPLAY_SPACES, picker_search_terms and picker_search_ready.
const DISPLAY_SPACES = /[\t\n\v\f\r \u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+/;

export function searchTerms(query: string): string[] {
  return [...new Set(query.normalize('NFC').split(DISPLAY_SPACES).filter(Boolean).map(word => word.toLowerCase().normalize('NFC')))];
}

export function meetsSearchMinimum(query: string): boolean {
  const tokens = new Set<string>();
  for (const term of searchTerms(query)) {
    for (const match of term.replace(/\p{M}/gu, '').matchAll(/[\p{L}\p{N}]+/gu)) tokens.add(match[0]);
  }
  let chars = 0;
  for (const token of tokens) chars += [...token].length;
  return chars >= 2;
}

function canonicalName(value: string): string {
  return value.normalize('NFC').split(DISPLAY_SPACES).filter(Boolean).join(' ').toLowerCase().normalize('NFC');
}

/** Other departments' matches for a search, plus this field's saved nonmember when it matches the query and is not
 *  already listed. The server keeps a saved reference in its own slot, so a same-name namesake, an ended membership,
 *  or sharing being off never blocks restoring it in an open session form. */
export function searchChoices(
  people: PeoplePickerPage['people'],
  saved?: string,
  savedNonmember?: SavedNonmember,
  query?: string,
): Choice[] {
  const result: Choice[] = people.map(({id, name, ambiguous}) => {
    const kept = id === saved;
    return {
      value: id, label: name, disabled: ambiguous !== false && !kept,
      hint: ambiguous === false ? 'Other department'
        : kept ? 'Other department · Saved on this session'
        : 'Other department · More than one person has this name',
    };
  });
  if (savedNonmember && savedNonmember.id === saved && !people.some(person => person.id === savedNonmember.id)) {
    const terms = query === undefined ? [] : searchTerms(query);
    if (query === undefined || (meetsSearchMinimum(query) && terms.every(term => canonicalName(savedNonmember.name).includes(term)))) {
      result.push({value: savedNonmember.id, label: savedNonmember.name, disabled: false, hint: 'Saved on this session'});
    }
  }
  return result;
}

/** `settled` runs after each people list for the current day finishes loading or fails, including a retry, so the form
 *  can check its draft again. */
export function peoplePickerScope(workspace?: string, localChoices?: (day?: string) => Choice[], shift?: string,
  settled?: () => void) {
  const fields = new Set<{draw: () => void; sharedPick: () => SharedPick | undefined}>();
  const status = el('div', {class: 'hint span-2'});
  let day: string | undefined, state: 'empty' | 'loading' | 'ready' | 'failed' = 'empty', failure: unknown;
  let choices: Choice[] = [], choiceById = new Map<string, Choice>(), optionsTemplate: DocumentFragment | null = null;
  let sharing = false, pending: AbortController | undefined, reading: Promise<void> | undefined;
  let retained = new Map<string, string>(), savedNames: Record<string, string> = {}, hasSavedNames = false;

  function buildTemplate() {
    if (typeof document === 'undefined' || typeof document.createDocumentFragment !== 'function') {
      optionsTemplate = null;
      return;
    }
    const frag = document.createDocumentFragment();
    const groups = new Map<string, HTMLOptGroupElement>();
    for (const c of distinct(choices)) {
      const placed = !!(c.group && c.groupOrder !== undefined);
      const option = document.createElement('option');
      option.value = c.value;
      option.textContent = c.label;
      if (c.disabled) option.disabled = true;
      if (c.hint) option.setAttribute('data-hint', c.hint);
      if (c.divider) option.setAttribute('data-divider', '');
      if (placed) {
        option.setAttribute('data-group', c.group!);
        option.setAttribute('data-group-order', String(c.groupOrder));
      }
      if (!c.group || placed) { frag.append(option); continue; }
      let g = groups.get(c.group);
      if (!g) { g = document.createElement('optgroup'); g.label = c.group; groups.set(c.group, g); frag.append(g); }
      g.append(option);
    }
    optionsTemplate = frag;
  }

  function draw() {
    status.replaceChildren(...state === 'loading' ? [skeleton('line', 'Loading people…')]
      : state === 'failed' ? [readFailed('the people list', failure, () => void load(day), 'the people list')] : []);
    status.hidden = !status.firstChild;
    // While a refused save says the same beside its button, this box steps back (app.css).
    if (state === 'failed') status.setAttribute('data-list-failed', '');
    else status.removeAttribute('data-list-failed');
    for (const field of fields) field.draw();
  }

  const url = (offset: number, q = '', paging?: {shift?: string}) => {
    const params = new URLSearchParams({offset: String(offset)});
    if (workspace && day) { params.set('workspace_id', workspace); params.set('day', day); }
    if (q) params.set('q', q);
    else {
      // Older servers ignore the hint. After a dropped or timed-out read, retry with smaller pages.
      if (!transientRead(failure)) params.set('local_batch', 'true');
    }
    if (paging) {
      params.set('consistent', 'true');
      if (paging.shift) params.set('shift_id', paging.shift);
    }
    return '/api/people-picker?' + params;
  };

  function load(on?: string): Promise<void> {
    if (day === on && (state === 'loading' || state === 'ready')) return reading ?? Promise.resolve();
    const mine: Promise<void> = read(on).finally(() => { if (reading === mine) reading = undefined; });
    return reading = mine;
  }
  async function read(on?: string) {
    if (day !== on) failure = undefined;
    day = on;
    pending?.abort();
    if (workspace && !day) { state = 'empty'; draw(); settled?.(); return; }
    const load = new AbortController();
    pending = load;
    state = 'loading';
    draw();
    try {
      const local = new Map((localChoices?.(on) || []).map(choice => [choice.value, choice]));
      const loaded = new Map<string, Choice>();
      let boundary: PeoplePickerPage['people'][number] | undefined;
      let saved: PeoplePickerPage['saved_people'];
      let firstPage: Pick<PeoplePickerPage, 'snapshot' | 'sharing'> | undefined;
      const readPage = async (offset: number, q = '') => {
        // Older servers only need the shift on page one. Never combine tagged and untagged answers.
        const paging = {shift: !firstPage || firstPage.snapshot ? shift : undefined};
        const result = await request<PeoplePickerPage>(url(offset, q, paging), {signal: load.signal});
        const {snapshot, sharing} = result;
        if (firstPage) {
          if (snapshot !== firstPage.snapshot || sharing !== firstPage.sharing) throw new Error(LIST_CHANGED);
        } else {
          if (snapshot !== undefined && (!snapshot || typeof snapshot !== 'string' || (shift && !result.saved_people)))
            throw new Error(LIST_CHANGED);
          firstPage = {snapshot, sharing};
          saved = result.saved_people;
        }
        return result;
      };
      let page: PeoplePickerPage;
      do {
        // Re-read one row to catch a shifted offset, including on older servers. A single-row page must still advance.
        const overlap = boundary ? 1 : 0;
        page = await readPage(loaded.size - overlap);
        if (load.signal.aborted) return;
        const first = page.people[0];
        const moved = boundary && (first?.id !== boundary.id || first.name !== boundary.name);
        const stalled = page.people.length <= overlap && (page.has_more || loaded.size > 0);
        if (moved || stalled) throw new Error(LIST_CHANGED);
        for (let i = overlap; i < page.people.length; i++) {
          const {id, name} = page.people[i];
          if (loaded.has(id)) throw new Error(LIST_CHANGED);
          loaded.set(id, {...local.get(id), value: id, label: name});
        }
        boundary = page.people.length > 1 ? page.people.at(-1) : undefined;
      } while (page.has_more);

      // Reuse the scoped name search for existing picks, without adding an ID lookup.
      const selected = new Map<string, string>();
      if (page.sharing) {
        for (const field of fields) {
          const pick = field.sharedPick();
          if (pick && !loaded.has(pick.id)) selected.set(pick.id, pick.name);
        }
      }
      const fresh = new Map<string, string>();
      await Promise.all([...selected].map(async ([id, name]) => {
        if (!meetsSearchMinimum(name)) return;
        let offset = 0;
        while (!load.signal.aborted) {
          const result = await readPage(offset, name);
          const match = result.people.find(person => person.id === id);
          if (match) {
            if (match.ambiguous === false) fresh.set(id, match.name);
            return;
          }
          if (!result.has_more) return;
          if (!result.people.length) throw new Error(LIST_CHANGED);
          offset += result.people.length;
        }
      }));
      if (load.signal.aborted) return;
      savedNames = saved ?? {};
      hasSavedNames = !!saved;
      choices = [...loaded.values()].sort(byLabel);
      choiceById = loaded;
      buildTemplate();
      retained = fresh;
      sharing = page.sharing;
      failure = undefined;
      state = 'ready';
    } catch (e) {
      if (load.signal.aborted) return;
      load.abort(); // Stop any sibling searches for retained names.
      state = 'failed';
      failure = e;
    }
    draw();
    settled?.();
  }

  function picker(label: string, {value = '', saved, savedActive = () => true, required = true, emptyLabel}: {
    value?: string; saved?: Choice; savedActive?: () => boolean; required?: boolean; emptyLabel?: string;
  } = {}) {
    const field = select(label, saved ? [saved] : [], value, required, emptyLabel);
    let current = value, cleared = '', controlled = false, refusedDay = '';
    let sharedPick: SharedPick | undefined;
    const warning = el('small', {class: 'hint', id: field.input.id + '-membership', 'aria-live': 'polite'});
    field.wrap.append(warning);
    field.input.setAttribute('aria-describedby', warning.id);
    const savedNameOf = (): string | undefined => {
      if (!saved || !savedActive()) return undefined;
      if (hasSavedNames) return savedNames[saved.value];
      return saved.label && saved.label !== 'Unavailable record' ? saved.label : undefined;
    };
    const activeSavedNonmember = (): SavedNonmember | undefined => {
      if (!saved || choiceById.has(saved.value)) return undefined;
      const name = savedNameOf();
      return name ? {id: saved.value, name} : undefined;
    };
    const isSavedCurrent = () => Boolean(saved && savedActive() && current === saved.value);
    const savedNonmemberShown = () => state === 'ready' && Boolean(day && current && isSavedCurrent() && !choiceById.has(current));
    const refusal = () => `${savedNameOf() || 'The selected person'} can’t stay as ${label.toLowerCase()} on ${showDay(day!)}: not a current department member that day. Choose another, clear the field or change the day.`;
    const explain = () => {
      warning.textContent = cleared || (!savedNonmemberShown() ? ''
        : refusedDay === day ? refusal() : `Not a current department member on ${showDay(day!)}.`);
      warning.hidden = !warning.textContent;
    };
    const searchSlot = 'people-picker:' + field.input.id;
    const closePicker = selectSearch(field.input, () => {
      if (controlled || state !== 'ready') return undefined;
      const kept = activeSavedNonmember();
      if (!sharing && !kept) return undefined;
      return async query => {
        if (!meetsSearchMinimum(query)) { abortSlot(searchSlot); return {choices: [], more: false}; }
        if (!sharing) return {choices: searchChoices([], kept?.id, kept, query), more: false};
        const {people, has_more} = await request<PeoplePickerPage>(url(0, query), {signal: latestSignal(searchSlot)});
        return {choices: searchChoices(people, kept?.id, kept, query), more: has_more};
      };
    });
    const drawField = (restoring = false) => {
      if (controlled) return;
      closePicker();
      field.input.disabled = state !== 'ready';
      if (state === 'ready') {
        const before = field.input.value;
        const nameBefore = field.input.selectedOptions[0]?.label;
        const selected = current;
        if (optionsTemplate) {
          const frag = optionsTemplate.cloneNode(true) as DocumentFragment;
          const hasBlank = choiceById.has('');
          if (!required && !hasBlank) frag.prepend(el('option', {value: ''}, emptyLabel ?? 'Not specified'));
          if (!current && required) {
            let only: string | null = null;
            for (const c of choices) {
              if (c.disabled) continue;
              if (only !== null) { only = null; break; }
              only = c.value;
            }
            if (only !== null) current = only;
          }
          const remoteName = retained.get(current);
          const keptName = isSavedCurrent() ? savedNameOf() : remoteName;
          const hasCurrent = Boolean(current && choiceById.has(current));
          if (keptName && current && !hasCurrent) {
            const option = new Option(keptName, current);
            option.dataset.searchOnly = '';
            frag.append(option);
          }
          if (current && !hasCurrent && !keptName) {
            current = '';
            sharedPick = undefined;
          }
          if (required && !current && !hasBlank)
            frag.prepend(el('option', {value: '', disabled: true, hidden: true, selected: true}, 'Choose…'));
          if (sharedPick) sharedPick.name = remoteName || choiceById.get(current)?.label || sharedPick.name;
          field.input.replaceChildren(frag);
        } else {
          const next = select(label, choices, current, required, emptyLabel).input;
          const remoteName = retained.get(current);
          const keptName = isSavedCurrent() ? savedNameOf() : remoteName;
          const hasCurrent = Boolean(current && choiceById.has(current));
          if (keptName && current && !hasCurrent) {
            const option = new Option(keptName, current);
            option.dataset.searchOnly = '';
            next.add(option);
          }
          if (current && !hasCurrent && !keptName) {
            current = '';
            sharedPick = undefined;
          }
          if (required && !current && !choiceById.has(''))
            next.prepend(el('option', {value: '', disabled: true, hidden: true}, 'Choose…'));
          if (sharedPick) sharedPick.name = remoteName || choiceById.get(current)?.label || sharedPick.name;
          field.input.replaceChildren(...Array.from(next.children));
        }
        field.input.value = current;
        const renamed = !restoring && current && nameBefore !== field.input.selectedOptions[0]?.label;
        if ((before !== current || renamed) && field.input.isConnected)
          field.input.dispatchEvent(new Event('change', {bubbles: true}));
        if (selected && !current && day)
          cleared = `${nameBefore || 'The selected person'} is unavailable on ${showDay(day)}. The selection was cleared.`;
      }
      explain();
    };
    // The search picker emits input before change. A supervisor recheck can mask the option during input.
    for (const event of ['input', 'change']) field.input.addEventListener(event, () => {
      if (controlled) return;
      current = field.input.value;
      const option = field.input.selectedOptions[0];
      if (option?.dataset.searchOnly !== undefined && !isSavedCurrent()) {
        sharedPick = {id: current, name: option.label};
        // Valid for this dated list only. Loading another day replaces retained after checking sharing again.
        retained.set(current, option.label);
      }
      else if (sharedPick?.id !== current) sharedPick = undefined;
      cleared = '';
      explain();
    });
    const tracked = {
      draw: drawField,
      sharedPick: () => sharedPick || (!controlled && !isSavedCurrent() && current && !choiceById.has(current) && field.input.selectedOptions[0]
        ? {id: current, name: field.input.selectedOptions[0].label} : undefined),
    };
    fields.add(tracked);
    drawField();
    // The supervisor decision replaces both the local list and remote search on a supervised duty.
    const control = (on: boolean) => {
      if (on === controlled) return;
      closePicker();
      controlled = on;
      if (on) { warning.hidden = true; warning.textContent = ''; }
      else {
        current = field.input.value;
        if (sharedPick?.id !== current) sharedPick = undefined;
        cleared = '';
        drawField(true); // Revealing a masked option is not a rename.
      }
    };
    /** While the saved person shown is not a member on this day: says at the field that the server refused to keep them. */
    const ended = () => controlled || !savedNonmemberShown() ? undefined : () => {
      refusedDay = day!;
      explain();
      return refusal();
    };
    return {...field, control, closePicker, ended, dispose: () => { abortSlot(searchSlot); closePicker(); fields.delete(tracked); }};
  }

  const ready = (on?: string) => state === 'ready' && on === day;

  function requireReady(on?: string) {
    if (!ready(on)) throw new Error(state === 'failed' ? 'Retry the people list before saving.' : 'Load the people list before saving.');
  }

  draw();
  return {picker, load, status, ready, requireReady,
    // For a save that comes sooner than the list (needed_read.ts).
    pending: () => reading, failed: () => state === 'failed' ? failure ?? new Error() : undefined, again: () => load(day)};
}
