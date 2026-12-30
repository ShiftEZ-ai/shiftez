import { PeoplePage } from './people'
import { ProgrammesPage } from './programmes'
import { FairnessPage, WorkloadPage, ExportsPage } from './insights'
import { BulkPage } from './bulk'

export * from './types'
export * from './api'
export * from './people'
export * from './programmes'
export * from './insights'
export * from './bulk'

export default function PeopleProgrammesInsights() {
  const path = typeof window === 'undefined' ? '/people' : window.location.pathname
  if (path === '/programmes' || path.startsWith('/programmes/')) return <ProgrammesPage />
  if (path === '/insights/fairness') return <FairnessPage />
  if (path === '/insights/workload') return <WorkloadPage />
  if (path === '/insights/exports') return <ExportsPage />
  if (path === '/bulk') return <BulkPage />
  return <PeoplePage />
}
