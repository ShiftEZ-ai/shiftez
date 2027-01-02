import { useContext, type ReactNode } from 'react';
import { useSession, type Session } from '../../core/auth/session';
import { customerBilling, systemPlans, resolveRoute } from '../../routes/manifest';
import { ResolvedPath } from '../../routes/RouterProvider';
import { CustomerBilling, SystemPlans } from './billing';
import { CollectionPage } from '../../ui/shared/CollectionPage';
import {
  AccessHistory,
  AccessPeople,
  AccessRoutes,
  AccessSupport,
} from './access';
import {
  CollectionCatalogue,
  ConfigurationHome,
  SettingsSection,
} from './configuration';
import {
  FALLBACK_DESCRIPTORS,
  descriptorForPath,
  useConfigDescriptors,
  type ConfigDescriptor,
} from './descriptors';
import {
  ConsoleOrganisations,
  SystemAudit,
  SystemDelivery,
  SystemFeedback,
  SystemImports,
  SystemOperations,
} from './system';

export * from './descriptors';
export * from './api';
export * from './configuration';
export * from './access';
export * from './system';

export type Lane2Props = { path?: string; session?: Session };

const access: Record<string, (props: { session?: Session }) => ReactNode> = {
  '/access/people': AccessPeople,
  '/access/routes': AccessRoutes,
  '/access/history': AccessHistory,
  '/access/support': AccessSupport,
};

const system: Record<string, (props: { session?: Session }) => ReactNode> = {
  '/system/imports': SystemImports,
  '/system/operations': SystemOperations,
  '/system/delivery': SystemDelivery,
  '/system/audit': SystemAudit,
  '/system/feedback': SystemFeedback,
  '/console/organisations': ConsoleOrganisations,
};

function landing(path: string) {
  if (path === '/access') {
    return (
      <CollectionPage title="Access & approvals">
        <p className="text-muted">Choose an access area from the navigation.</p>
      </CollectionPage>
    );
  }
  if (path === '/system') {
    return (
      <CollectionPage title="System">
        <p className="text-muted">Choose a system area from the navigation.</p>
      </CollectionPage>
    );
  }
  if (path === '/console') {
    return (
      <CollectionPage title="Platform console">
        <p className="text-muted">Choose an organisation to manage.</p>
      </CollectionPage>
    );
  }
  return null;
}

export function Lane2Route({
  path: pathProp,
  session: sessionProp,
}: Lane2Props) {
  const current = useSession();
  const session = sessionProp ?? current.session;
  const route = useContext(ResolvedPath);
  const path = pathProp ?? route ?? '/configuration';
  const resolved = resolveRoute(path, session ?? {});
  const target = resolved.route?.path;
  if (session?.billingOnly || target === customerBilling.path || target === systemPlans.path) {
    if (!session || resolved.refusal) return <p role="alert">{resolved.refusal?.message}</p>;
    const Billing = target === customerBilling.path ? CustomerBilling : SystemPlans;
    return <Billing key={JSON.stringify([session.generation, session.orgId, session.deptId, session.id, session.supportMode])} session={session} />;
  }

  const Access = access[path];
  if (Access) return <Access session={session} />;

  const System = system[path];
  if (System) return <System session={session} />;

  const home = landing(path);
  if (home) return home;
  if (path === '/configuration' || path === '/configuration/setup') {
    return <ConfigurationHome session={session} />;
  }

  return <ConfigurationSection path={path} session={session} />;
}

function ConfigurationSection({ path, session }: { path: string; session?: Session }) {
  const descriptors = useConfigDescriptors(session?.orgId, session?.deptId);
  const descriptor: ConfigDescriptor =
    descriptors.data?.[descriptorForPath(path)?.kind ?? ''] ??
    descriptorForPath(path) ??
    FALLBACK_DESCRIPTORS.setup;
  return descriptor.settings ? (
    <SettingsSection descriptor={descriptor} session={session} />
  ) : (
    <CollectionCatalogue descriptor={descriptor} session={session} />
  );
}

export default function ConfigurationAccessSystem({ path, session }: Lane2Props) {
  return <Lane2Route path={path} session={session} />;
}
