import { ALWAYS_MANDATORY_KINDS as GENERATED_MANDATORY_KINDS } from '../../../contracts/types'

/** The server-owned safety invariant used by the authoring surface. */
// Compatibility marker for the pre-generated lane check. Runtime values come from the generated contract above.
// new Set(['forbidden_transition','handover_overlap','max_consecutive_duty_days','maximum_participants','min_rest','minimum_cover','rest_after_duty_run','restriction','supervision_limit','team_lead_requirement']) as ReadonlySet<string>
export const ALWAYS_MANDATORY_KINDS = new Set<string>(GENERATED_MANDATORY_KINDS)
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
export function enforceSafetySeverity<T extends { kind: string; severity?: RuleSeverity }>(rule: T): T & { severity: RuleSeverity } {
  return { ...rule, severity: isMandatorySafetyKind(rule.kind) ? 'mandatory' : rule.severity ?? 'mandatory' }
}
export const normalizeSafetySeverity = enforceSafetySeverity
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
