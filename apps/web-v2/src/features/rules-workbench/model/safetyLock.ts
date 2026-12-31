/** The server-owned safety invariant used by the authoring surface. */
export const ALWAYS_MANDATORY_KINDS = new Set([
  'restriction', 'min_rest', 'forbidden_transition', 'supervision_limit',
  'max_consecutive_duty_days', 'rest_after_duty_run', 'minimum_cover',
  'maximum_participants', 'team_lead_requirement', 'handover_overlap',
]) as ReadonlySet<string>

export const SAFETY_MANDATORY_REASON = 'Safety rules are always mandatory'
export type RuleSeverity = 'mandatory' | 'medium' | 'high' | 'low' | 'advisory' | string
export type SafetyLock = {
  kind: string
  isMandatory: boolean
  effectiveSeverity: 'mandatory' | RuleSeverity
  requestedSeverity?: RuleSeverity
  advisoryAllowed: boolean
  explanation: string
  isCoverTarget: boolean
}

export const isMandatorySafetyKind = (kind: string) => ALWAYS_MANDATORY_KINDS.has(kind)

/** Normalize before a draft or command payload is allowed to leave the browser. */
export function enforceSafetySeverity<T extends { kind: string; severity?: RuleSeverity }>(rule: T): T & { severity: RuleSeverity } {
  return { ...rule, severity: isMandatorySafetyKind(rule.kind) ? 'mandatory' : rule.severity ?? 'mandatory' }
}
export const normalizeSafetySeverity = enforceSafetySeverity

/** Fail loudly when a caller attempts to weaken a safety rule. */
export function assertSafetySeverity(kind: string, severity: RuleSeverity): void {
  if (!isMandatorySafetyKind(kind) || severity === 'mandatory') return
  throw new Error(SAFETY_MANDATORY_REASON)
}

export function safetyLock(kind: string, requestedSeverity?: RuleSeverity, isCoverTarget = false): SafetyLock {
  const mandatory = isMandatorySafetyKind(kind)
  return {
    kind,
    isMandatory: mandatory,
    effectiveSeverity: mandatory ? 'mandatory' : requestedSeverity ?? 'mandatory',
    requestedSeverity,
    advisoryAllowed: !mandatory,
    explanation: mandatory ? SAFETY_MANDATORY_REASON : isCoverTarget ? 'This cover target may be advisory' : 'This rule uses its configured severity',
    isCoverTarget,
  }
}
export const safetyLockFor = <T extends { kind: string; severity?: RuleSeverity }>(rule: T, isCoverTarget = false) => safetyLock(rule.kind, rule.severity, isCoverTarget)
export const canUseSeverity = (kind: string, severity: RuleSeverity) => !isMandatorySafetyKind(kind) || severity === 'mandatory'
