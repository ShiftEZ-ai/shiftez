export type ApiRow = Record<string, unknown>
export type Scope = { orgId?: string; deptId?: string; capabilities?: readonly string[]; phone?: boolean }
export type AuthConfig = {
  password_login?: boolean
  institutional_login?: boolean
  mode?: 'password_only' | 'institutional_only' | 'both'
  environment?: string
  deployment?: string
}
export type HomeData = ApiRow & {
  attention?: ApiRow[]
  today?: ApiRow[]
  rota?: ApiRow[]
  coming_up?: ApiRow[]
  requests?: ApiRow[]
  away?: ApiRow[]
  events?: ApiRow[]
  notices?: ApiRow[]
  expiring?: ApiRow[]
  decided?: ApiRow[]
  setup?: ApiRow[]
}
export type Notification = ApiRow & { id?: string; title?: string; name?: string; message?: string; read_at?: string | null; created_at?: string; target?: string; destination?: string }
export type NotificationList = { notifications?: Notification[]; rows?: Notification[]; unread_total?: number; total?: number }
export type Feedback = ApiRow & { id?: string; kind?: string; message?: string; status?: string; created_at?: string }
export type FeedbackList = { rows?: Feedback[]; feedback?: Feedback[]; total?: number }
export type Release = ApiRow & { version?: string; title?: string; summary?: string; published_at?: string; items?: ApiRow[] }
export type ReleaseList = { releases?: Release[]; version?: string; can_manage?: boolean }
export type FeatureRollout = ApiRow & { flag_key?: string; name?: string; description?: string; stage?: 'off' | 'gradual' | 'everyone'; percent?: number; organisation_ids?: string[] }
export type FeatureRolloutList = { rollouts?: FeatureRollout[]; organisations?: ApiRow[] }
