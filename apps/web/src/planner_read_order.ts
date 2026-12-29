/** Which of the planner's reads goes first. While an open session editor checks its supervisors, the heavy rule reads
 *  (rule-map, rules-explained) wait: the editor cannot be saved before that answer. An editor that checks nobody holds
 *  nothing, and a check that is answered, fails, is stopped or is closed lets them go. */
type Editor = {workspace: string; check: object | null};
const editors = new Map<HTMLFormElement, Editor>();
const listeners = new Set<(workspace: string) => void>();

const changed = (workspace: string) => { for (const listener of [...listeners]) listener(workspace); };

/** Only a form named here holds the rule reads (Move uses the same supervisor check and does not). Returns its close. */
export function beginPlannerSessionEditor(form: HTMLFormElement, workspace: string) {
  editors.set(form, {workspace, check: null});
  return () => { if (editors.delete(form)) changed(workspace); };
}

/** `check` is the form's newest supervisor check: it takes the place of an earlier one, whose late end then says nothing. */
export function holdPlannerRules(form: HTMLFormElement, check: object) {
  const editor = editors.get(form);
  if (editor) editor.check = check;
}

export function settlePlannerRules(form: HTMLFormElement, check: object) {
  const editor = editors.get(form);
  if (!editor || editor.check !== check) return;
  editor.check = null;
  changed(editor.workspace);
}

export function plannerRulesAllowed(workspace: string) {
  for (const [form, editor] of editors) if (editor.check && editor.workspace === workspace && form.isConnected) return false;
  return true;
}

/** Told whenever an editor of this rota stops holding the rule reads; another one may still hold them. */
export function onPlannerReadOrderChange(listener: (workspace: string) => void) { listeners.add(listener); }

export function clearPlannerReadOrder() { editors.clear(); }
