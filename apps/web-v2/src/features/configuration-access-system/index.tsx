import type { ReactNode } from 'react'
import { ConfigurationHome, CollectionCatalogue, SettingsSection } from './configuration'
import { AccessPeople, AccessRoutes, AccessHistory, AccessSupport } from './access'
import { SystemImports, SystemOperations, SystemDelivery, SystemAudit, SystemFeedback, ConsoleOrganisations } from './system'
import { FALLBACK_DESCRIPTORS, descriptorForPath, useConfigDescriptors, type ConfigDescriptor } from './descriptors'
import { type Session } from '../../core/auth/session'
import { CollectionPage } from '../../ui/shared/CollectionPage'

export * from './descriptors'
export * from './api'
export * from './configuration'
export * from './access'
export * from './system'
export type Lane2Props = { path?: string; session?: Session }
const access: Record<string, (props: { session?: Session }) => ReactNode> = { '/access/people': AccessPeople, '/access/routes': AccessRoutes, '/access/history': AccessHistory, '/access/support': AccessSupport }
const system: Record<string, (props: { session?: Session }) => ReactNode> = { '/system/imports': SystemImports, '/system/operations': SystemOperations, '/system/delivery': SystemDelivery, '/system/audit': SystemAudit, '/system/feedback': SystemFeedback, '/console/organisations': ConsoleOrganisations }
function landing(path: string) { if (path === '/access') return <CollectionPage title="Access & approvals"><p className="text-muted">Choose an access area from the navigation.</p></CollectionPage>; if (path === '/system') return <CollectionPage title="System"><p className="text-muted">Choose a system area from the navigation.</p></CollectionPage>; if (path === '/console') return <CollectionPage title="Platform console"><p className="text-muted">Choose an organisation to manage.</p></CollectionPage>; return null }
export function Lane2Route({ path = '/configuration', session }: Lane2Props) {
  const Access = access[path]; if (Access) return <Access session={session} />
  const System = system[path]; if (System) return <System session={session} />
  const home = landing(path); if (home) return home
  const descriptors = useConfigDescriptors(session?.orgId, session?.deptId)
  if (path === '/configuration' || path === '/configuration/setup') return <ConfigurationHome session={session} />
  const descriptor: ConfigDescriptor = descriptors.data?.[descriptorForPath(path)?.kind ?? ''] ?? descriptorForPath(path) ?? FALLBACK_DESCRIPTORS.setup
  return descriptor.settings ? <SettingsSection descriptor={descriptor} session={session} /> : <CollectionCatalogue descriptor={descriptor} session={session} />
}
export function ConfigurationAccessSystem({ path, session }: Lane2Props) { return <Lane2Route path={path ?? (typeof window === 'undefined' ? '/configuration' : window.location.hash.replace(/^#/, '') || window.location.pathname)} session={session} /> }
export default ConfigurationAccessSystem
