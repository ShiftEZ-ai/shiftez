export type RequestKind =
  | 'leave'
  | 'wish'
  | 'overtime'
  | 'swap'
  | 'availability'
  | 'fact'

export type RequestStatus =
  | 'waiting'
  | 'approved'
  | 'declined'
  | 'withdrawn'
  | 'reply'
  | 'accepted'
  | 'open'
  | 'expired'

export type ScheduleDuty = {
  id?: string
  day?: string
  start?: string
  end?: string
  type?: string
  rota_name?: string
}

export type ScheduleImpact = {
  count?: number
  published_count?: number
  draft_count?: number
  duties?: ScheduleDuty[]
}

export type RequestRecord = {
  id: string
  revision?: number
  source?: string
  type?: string
  kind?: string
  stage?: RequestStatus | string
  effective_status?: string
  person_id?: string
  person_name?: string
  requester_name?: string
  detail?: string
  reason?: string
  starts_on?: string
  ends_on?: string
  start?: string
  end?: string
  created_at?: string
  impact_count?: number
  schedule_impact?: ScheduleImpact
  impact?: ScheduleDuty[]
  can_decide?: boolean
  can_withdraw?: boolean
  self_approval_allowed?: boolean
  duty_id?: string
  duty_name?: string
  recipient_name?: string
  recipient_person_id?: string
  message?: string
  [key: string]: unknown
}

export type RequestList = {
  items?: RequestRecord[]
  total?: number
  counts?: { to_decide?: number }
  has_more?: boolean
}

export type RequestDetail = RequestList & {
  item?: RequestRecord
  history?: Array<{
    action?: string
    at?: string
    actor?: string
    reason?: string
  }>
  fact?: Record<string, unknown> | null
}

export type SessionLike = {
  orgId?: string
  deptId?: string
  capabilities?: readonly string[]
  personId?: string
  billingOnly?: boolean
}

export type SwapOption = {
  id?: string
  assignment_id?: string
  publication_id?: string
  display_name?: string
  name?: string
  label?: string
  eligible?: boolean
  message?: string
  start?: string
  end?: string
  type?: string
  location?: string
  expires_at?: string
}

export type SwapOptions = {
  assignments?: SwapOption[]
  recipients?: SwapOption[]
  no_eligible_recipients_reason?: string | null
}

export type LeaveBalance = {
  leave_type_id?: string
  name?: string
  remaining?: number
  available?: number
  unit?: string
}

export const REQUEST_TABS: readonly { value: RequestKind; label: string }[] = [
  { value: 'leave', label: 'Leave' },
  { value: 'wish', label: 'Wishes' },
  { value: 'overtime', label: 'Overtime' },
  { value: 'swap', label: 'Swaps & counteroffers' },
  { value: 'availability', label: 'Availability patterns' },
  { value: 'fact', label: 'Person-fact approvals' },
]

export const STATUS_FILTERS: readonly { value: string; label: string }[] = [
  { value: '', label: 'All statuses' },
  { value: 'waiting', label: 'Pending' },
  { value: 'approved', label: 'Approved' },
  { value: 'declined', label: 'Declined' },
  { value: 'withdrawn', label: 'Withdrawn' },
]
