/** Coordinates the planner's expensive client reads around a session editor.
 *
 * A session editor may need supervisor options before it is usable. Rule-map and
 * explained-rules reads yield during that short window, while an explicit Rules
 * navigation is allowed through immediately.
 */
type Editor = {workspace: string; form: HTMLFormElement; pending: boolean};
const editors = new Map<HTMLFormElement, Editor>();
const explicit = new Set<string>();
const listeners = new Set<(workspace: string) => void>();

const changed = (workspace: string) => {
  for (const listener of [...listeners]) listener(workspace);
  if (typeof window !== 'undefined') window.dispatchEvent(new CustomEvent('planner-read-order-changed', {detail: {workspace}}));
};

export function beginPlannerSessionEditor(form: HTMLFormElement, workspace: string, pending = false) {
  editors.set(form, {workspace, form, pending});
  changed(workspace);
  return {
    supervisorStarted: () => setPlannerSupervisorPending(form, true),
    supervisorSettled: () => setPlannerSupervisorPending(form, false),
    close: () => closePlannerSessionEditor(form),
  };
}

export function setPlannerSupervisorPending(form: HTMLFormElement, pending: boolean) {
  const editor = editors.get(form);
  if (!editor || editor.pending === pending) return;
  editor.pending = pending;
  changed(editor.workspace);
}

export function closePlannerSessionEditor(form: HTMLFormElement) {
  const editor = editors.get(form);
  if (!editor) return;
  editors.delete(form);
  changed(editor.workspace);
}

export function allowPlannerRules(workspace: string) {
  explicit.add(workspace);
  changed(workspace);
}

export function releasePlannerRules(workspace: string) {
  if (!explicit.delete(workspace)) return;
  changed(workspace);
}

export function plannerRulesAllowed(workspace: string) {
  if (explicit.has(workspace)) return true;
  for (const editor of editors.values()) {
    if (editor.workspace === workspace && editor.form.isConnected && editor.pending) return false;
  }
  return true;
}

export function onPlannerReadOrderChange(listener: (workspace: string) => void) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function clearPlannerReadOrder() {
  editors.clear();
  explicit.clear();
  listeners.clear();
}
