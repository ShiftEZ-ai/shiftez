import { useEffect, useState } from 'react'
import { routePath } from '../../routes/manifest'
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

function currentRoutePath() {
  return typeof window === 'undefined' ? '/people' : routePath()
}

export default function PeopleProgrammesInsights() {
  const [path, setPath] = useState(currentRoutePath)

  useEffect(() => {
    const updatePath = () => setPath(routePath())
    window.addEventListener('hashchange', updatePath)
    window.addEventListener('popstate', updatePath)
    updatePath()
    return () => {
      window.removeEventListener('hashchange', updatePath)
      window.removeEventListener('popstate', updatePath)
    }
  }, [])

  if (path === '/programmes' || path.startsWith('/programmes/')) {
    return <ProgrammesPage />
  }
  if (path === '/insights' || path === '/insights/fairness') {
    return <FairnessPage />
  }
  if (path === '/insights/workload') {
    return <WorkloadPage />
  }
  if (path === '/insights/exports') {
    return <ExportsPage />
  }
  if (path === '/bulk' || path === '/system/bulk') {
    return <BulkPage />
  }
  return <PeoplePage />
}
